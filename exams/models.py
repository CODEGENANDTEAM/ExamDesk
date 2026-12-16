from __future__ import annotations

import secrets
from datetime import timedelta

from django.conf import settings
from django.db import models
from django.utils import timezone

from academics.models import ClassGroup, Department, Option, Question, Student, Subject, Topic
from accounts.models import College

# No 0/O, 1/I/L, 2/Z, 5/S, 8/B: easy to read off a projector.
CODE_ALPHABET = "ACDEFGHJKMNPQRTUVWXY34679"
CODE_LENGTH = 6
ALLOWED_QUESTION_COUNTS = (10, 15, 25, 35, 50)


def generate_exam_code() -> str:
    while True:
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
        if not Exam.objects.filter(code=code).exists():
            return code


class Exam(models.Model):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        PUBLISHED = "published", "Published"
        CLOSED = "closed", "Closed"

    college = models.ForeignKey(College, on_delete=models.CASCADE, related_name="exams")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    title = models.CharField(max_length=200)
    subject = models.ForeignKey(Subject, null=True, blank=True, on_delete=models.SET_NULL, related_name="exams")
    classes = models.ManyToManyField(ClassGroup, related_name="exams")
    topics = models.ManyToManyField(Topic, blank=True, related_name="exams", help_text="Empty draws from the whole bank.")
    num_questions = models.PositiveIntegerField(default=25)
    marks_per_question = models.PositiveSmallIntegerField(default=1)
    duration_minutes = models.PositiveIntegerField(default=30)
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.DRAFT)
    code = models.CharField(max_length=CODE_LENGTH, unique=True, null=True, blank=True)
    results_published = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-starts_at"]

    def __str__(self) -> str:
        return self.title

    @property
    def total_marks(self) -> int:
        return self.num_questions * self.marks_per_question

    @property
    def department(self):
        return self.subject.department if self.subject_id else None

    def question_pool(self):
        qs = Question.objects.filter(college=self.college, is_active=True)
        if self.subject_id:
            qs = qs.filter(subject_id=self.subject_id)
        topic_ids = list(self.topics.values_list("id", flat=True))
        if topic_ids:
            qs = qs.filter(topics__id__in=topic_ids)
        return qs.distinct()

    def eligible_students(self):
        return Student.objects.filter(
            college=self.college, is_active=True, class_group__in=self.classes.all()
        ).select_related("class_group")

    @property
    def is_open(self) -> bool:
        now = timezone.now()
        return self.status == self.Status.PUBLISHED and self.starts_at <= now < self.ends_at

    @property
    def has_ended(self) -> bool:
        return self.status == self.Status.CLOSED or timezone.now() >= self.ends_at


class Attempt(models.Model):
    class Status(models.TextChoices):
        IN_PROGRESS = "in_progress", "In progress"
        LOCKED = "locked", "Locked"
        SUBMITTED = "submitted", "Submitted"

    class SubmitReason(models.TextChoices):
        STUDENT = "student", "Submitted by student"
        TIME_UP = "time_up", "Time up"
        VIOLATIONS = "violations", "Violation limit"
        FACULTY = "faculty", "Force-submitted by faculty"
        EXAM_CLOSED = "exam_closed", "Exam closed"
        FINAL_WARNING = "final_warning", "Violation after recovery (final)"

    exam = models.ForeignKey(Exam, on_delete=models.CASCADE, related_name="attempts")
    student = models.ForeignKey(Student, on_delete=models.CASCADE, related_name="attempts")
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.IN_PROGRESS)
    seed = models.BigIntegerField()
    started_at = models.DateTimeField(default=timezone.now)
    deadline = models.DateTimeField()
    extra_seconds = models.PositiveIntegerField(default=0)
    submitted_at = models.DateTimeField(null=True, blank=True)
    submit_reason = models.CharField(max_length=16, choices=SubmitReason.choices, blank=True)
    score = models.PositiveIntegerField(null=True, blank=True)
    total = models.PositiveIntegerField(default=0)
    violation_count = models.PositiveIntegerField(default=0)
    # The browser session currently allowed to drive this attempt (sha256 hex).
    session_token_hash = models.CharField(max_length=64)
    page_loads = models.PositiveIntegerField(default=0)
    signin_ip = models.GenericIPAddressField(null=True, blank=True)
    pc_host = models.CharField(max_length=255, blank=True)
    pc_device_id = models.CharField(max_length=64, blank=True)
    device_verified = models.BooleanField(default=False)
    last_attested_at = models.DateTimeField(null=True, blank=True)
    # Last request from the browser holding the seat (liveness on the monitor).
    last_seen_at = models.DateTimeField(null=True, blank=True)
    # Pre-exam warning: when the student ticked "I have read and understood".
    warning_ack_at = models.DateTimeField(null=True, blank=True)
    warning_ack_late = models.BooleanField(default=False)  # acknowledged after their clock started
    # Recovery (one per attempt): reopened with a faculty-issued code; any later violation is final.
    recovered = models.BooleanField(default=False)
    recovered_at = models.DateTimeField(null=True, blank=True)
    recovered_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    final_warning_ack_at = models.DateTimeField(null=True, blank=True)
    # Time between an auto-submit and its recovery: added back to the clock.
    paused_seconds = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["exam", "student"], name="one_attempt_per_student_exam")]
        ordering = ["student__roll_no"]

    def __str__(self) -> str:
        return f"{self.exam} / {self.student.roll_no}"

    def compute_deadline(self):
        own = self.started_at + timedelta(minutes=self.exam.duration_minutes, seconds=self.paused_seconds)
        base = min(own, self.exam.ends_at)
        return base + timedelta(seconds=self.extra_seconds)

    def seconds_left(self, now=None) -> int:
        if self.status == self.Status.SUBMITTED:
            return 0
        now = now or timezone.now()
        return max(0, int((self.deadline - now).total_seconds()))

    @property
    def is_final(self) -> bool:
        return self.status == self.Status.SUBMITTED

    @property
    def marks(self) -> int | None:
        return None if self.score is None else self.score * self.exam.marks_per_question

    @property
    def total_marks(self) -> int:
        return self.total * self.exam.marks_per_question

    STUDENT_SUBMIT_TEXT = {
        "student": "You submitted it on time.",
        "time_up": "It was submitted automatically when your time was up.",
        "violations": "It was submitted automatically after violations were recorded.",
        "faculty": "It was submitted by your invigilator.",
        "exam_closed": "It was submitted when the exam was closed.",
        "final_warning": "It was submitted automatically: a violation was recorded after your exam was recovered (final warning).",
    }

    @property
    def acknowledged(self) -> bool:
        """The student acknowledged the current warning (the final warning after a recovery)."""
        if self.warning_ack_at is None:
            return False
        return not self.recovered or self.final_warning_ack_at is not None

    @property
    def submitted_how(self) -> str:
        """How the attempt ended, worded for the student."""
        return self.STUDENT_SUBMIT_TEXT.get(self.submit_reason, "")


class AttemptQuestion(models.Model):
    """One drawn question, in this student's order, with this student's option order."""

    attempt = models.ForeignKey(Attempt, on_delete=models.CASCADE, related_name="items")
    position = models.PositiveIntegerField()
    question = models.ForeignKey(Question, on_delete=models.PROTECT, related_name="+")
    option_order = models.JSONField()  # list of Option ids as shown to the student
    selected = models.ForeignKey(Option, null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    answered_at = models.DateTimeField(null=True, blank=True)
    # The student flagged this question to come back to (shown in the navigator and before submit).
    marked_for_review = models.BooleanField(default=False)

    class Meta:
        ordering = ["position"]
        constraints = [models.UniqueConstraint(fields=["attempt", "position"], name="uniq_attempt_position")]


class SeatOverride(models.Model):
    """Per-student invigilator decisions for one exam (exist before an attempt)."""

    exam = models.ForeignKey(Exam, on_delete=models.CASCADE, related_name="overrides")
    student = models.ForeignKey(Student, on_delete=models.CASCADE, related_name="+")
    allow_unverified = models.BooleanField(default=False)
    allow_move = models.BooleanField(default=False)  # consumed by the next sign-in

    class Meta:
        constraints = [models.UniqueConstraint(fields=["exam", "student"], name="uniq_override")]


class Attendance(models.Model):
    class Kind(models.TextChoices):
        START = "start", "Started"
        RESUME = "resume", "Resumed (same browser)"
        MOVE = "move", "Moved to another PC"

    attempt = models.ForeignKey(Attempt, on_delete=models.CASCADE, related_name="attendance")
    kind = models.CharField(max_length=8, choices=Kind.choices)
    ip = models.GenericIPAddressField(null=True, blank=True)
    pc_host = models.CharField(max_length=255, blank=True)
    pc_device_id = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at"]


class SignInLog(models.Model):
    """Every sign-in attempt for an exam, accepted or not (refusals show on the monitor)."""

    exam = models.ForeignKey(Exam, null=True, on_delete=models.CASCADE, related_name="signins")
    student = models.ForeignKey(Student, null=True, on_delete=models.CASCADE, related_name="+")
    ip = models.GenericIPAddressField(null=True, blank=True)
    accepted = models.BooleanField(default=False)
    reason = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]


class Violation(models.Model):
    class Kind(models.TextChoices):
        TAB_SWITCH = "tab_switch", "Switched tab or window"
        WINDOW_BLUR = "window_blur", "Exam window lost focus"
        FULLSCREEN_EXIT = "fullscreen_exit", "Left full screen"
        DEVTOOLS = "devtools", "Developer tools opened"
        COPY_ATTEMPT = "copy_attempt", "Copy / cut / paste attempt"
        PRINT_ATTEMPT = "print_attempt", "Print or save attempt"
        MULTIPLE_MONITORS = "multiple_monitors", "More than one monitor"
        PAGE_RELOAD = "page_reload", "Page reloaded"
        WINDOW_RESIZED = "window_resized", "Window made small"
        DEVICE_UNVERIFIED = "device_unverified", "Lab PC could not be verified"

    class Action(models.TextChoices):
        NONE = "none", "Recorded"
        DUPLICATE = "duplicate", "Duplicate (not counted)"
        WHILE_LOCKED = "while_locked", "While locked (not counted)"
        PRE_EXAM = "pre_exam", "Before the start (not counted)"
        LOCKED = "locked", "Exam locked"
        SUBMITTED = "submitted", "Final submit"

    attempt = models.ForeignKey(Attempt, on_delete=models.CASCADE, related_name="violations")
    kind = models.CharField(max_length=32, choices=Kind.choices)
    detail = models.CharField(max_length=300, blank=True)
    counted = models.BooleanField(default=True)
    action = models.CharField(max_length=16, choices=Action.choices, default=Action.NONE)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["-created_at"]


class AttestationNonce(models.Model):
    nonce = models.CharField(max_length=64, unique=True)
    session_key = models.CharField(max_length=64, db_index=True)
    exam = models.ForeignKey(Exam, on_delete=models.CASCADE, related_name="+")
    student = models.ForeignKey(Student, null=True, on_delete=models.CASCADE, related_name="+")
    created_at = models.DateTimeField(default=timezone.now)
    used_at = models.DateTimeField(null=True, blank=True)

    LIFETIME = timedelta(minutes=2)


class RecoveryCode(models.Model):
    """A one-time code faculty issue to reopen one locked / auto-submitted attempt.

    Only an HMAC of the code (keyed with SECRET_KEY and bound to the attempt) is
    stored; the plain code is shown to faculty once.
    """

    attempt = models.ForeignKey(Attempt, on_delete=models.CASCADE, related_name="recovery_codes")
    code_hash = models.CharField(max_length=64)
    issued_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    reason = models.CharField(max_length=500)
    created_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
    failed_tries = models.PositiveSmallIntegerField(default=0)
    invalidated_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def is_active(self, now=None) -> bool:
        now = now or timezone.now()
        return self.used_at is None and self.invalidated_at is None and now < self.expires_at


class StudentEvent(models.Model):
    """Student-side activity for the audit log: sign-in, waiting room, warning, violations, lock, submit, recovery."""

    class Kind(models.TextChoices):
        SIGNIN = "signin", "Signed in (attendance)"
        SIGNIN_REFUSED = "signin_refused", "Sign-in refused"
        WAITING_ROOM = "waiting_room", "Entered the waiting room"
        WARNING_ACK = "warning_ack", "Acknowledged the warning"
        WARNING_ACK_LATE = "warning_ack_late", "Acknowledged the warning late"
        FINAL_WARNING_ACK = "final_warning_ack", "Acknowledged the final warning"
        VIOLATION = "violation", "Violation"
        LOCKED = "locked", "Exam locked"
        UNLOCKED = "unlocked", "Unlocked"
        AUTO_SUBMIT = "auto_submit", "Auto-submitted (violations)"
        FINAL_SUBMIT = "final_submit", "Final-warning submit"
        RECOVERY_USED = "recovery_used", "Recovery code used"
        RECOVERY_FAILED = "recovery_failed", "Wrong recovery code"
        SUBMITTED = "submitted", "Submitted"

    college = models.ForeignKey(College, on_delete=models.CASCADE, related_name="student_events")
    exam = models.ForeignKey(Exam, on_delete=models.CASCADE, related_name="student_events")
    student = models.ForeignKey(Student, on_delete=models.CASCADE, related_name="+")
    attempt = models.ForeignKey(Attempt, null=True, blank=True, on_delete=models.CASCADE, related_name="events")
    kind = models.CharField(max_length=24, choices=Kind.choices)
    subkind = models.CharField(max_length=32, blank=True)  # violation kind, submit reason, attendance kind
    detail = models.CharField(max_length=300, blank=True)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    ip = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["college", "-created_at"])]


class LabComputer(models.Model):
    """A lab PC seen through AxonDesk attestation (hostname + AxonDesk device id).

    Every verified attestation records the PC here. A college admin authorises or
    revokes it; with College.require_authorised_pcs on, only authorised PCs may sign in.
    """

    class Status(models.TextChoices):
        PENDING = "pending", "Awaiting review"
        AUTHORISED = "authorised", "Authorised"
        REVOKED = "revoked", "Revoked"

    college = models.ForeignKey(College, on_delete=models.CASCADE, related_name="lab_computers")
    device_id = models.CharField(max_length=64)
    hostname = models.CharField(max_length=255, blank=True)
    label = models.CharField(max_length=80, blank=True, help_text="Lab or room, e.g. Lab 2")
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    first_seen_at = models.DateTimeField(default=timezone.now)
    last_seen_at = models.DateTimeField(default=timezone.now)
    seen_count = models.PositiveIntegerField(default=0)
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    decided_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["hostname", "device_id"]
        constraints = [models.UniqueConstraint(fields=["college", "device_id"], name="uniq_lab_pc_per_college")]

    def __str__(self) -> str:
        return self.hostname or self.device_id

    @property
    def is_authorised(self) -> bool:
        return self.status == self.Status.AUTHORISED


class ExamPermission(models.Model):
    """A grant: this faculty member may create and/or run exams for one department, subject or class.

    Enforced only when College.enforce_exam_permissions is on; college admins are never restricted.
    """

    college = models.ForeignKey(College, on_delete=models.CASCADE, related_name="exam_permissions")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="exam_permissions")
    department = models.ForeignKey(Department, null=True, blank=True, on_delete=models.CASCADE, related_name="+")
    subject = models.ForeignKey(Subject, null=True, blank=True, on_delete=models.CASCADE, related_name="+")
    class_group = models.ForeignKey(ClassGroup, null=True, blank=True, on_delete=models.CASCADE, related_name="+")
    can_create = models.BooleanField(default=True, help_text="Create, edit and publish exams")
    can_run = models.BooleanField(default=True, help_text="Run exams: projector, live monitor, invigilator actions, results")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["user__username", "id"]

    @property
    def scope(self):
        return self.department or self.subject or self.class_group

    @property
    def scope_kind(self) -> str:
        return "Department" if self.department_id else "Subject" if self.subject_id else "Class" if self.class_group_id else ""
