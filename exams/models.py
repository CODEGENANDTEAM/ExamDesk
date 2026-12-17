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
    # Mobile exam: written on the student's phone, proctored by its front camera instead of
    # the AxonDesk lab-PC check (phones cannot run AxonDesk).
    mobile_proctored = models.BooleanField(
        "Mobile exam (camera proctored)", default=False,
        help_text="Students write on their phone. The front camera must stay on: face tracking runs on the phone, "
        "and low-resolution snapshots are sent for review. Replaces the AxonDesk lab-PC check for this exam.",
    )
    mobile_any_network = models.BooleanField(
        "Allow any network (mobile data)", default=True,
        help_text="Mobile exams only. Off: phones must use the college's allowed networks (campus Wi-Fi).",
    )
    snapshot_retention_days = models.PositiveSmallIntegerField(
        "Keep camera snapshots for", default=30,
        choices=[(d, f"{d} days") for d in (7, 30, 90, 180)],
        help_text="Snapshots are deleted automatically after this many days.",
    )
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

    @property
    def requires_attestation(self) -> bool:
        """AxonDesk lab-PC verification: the college's setting, except on mobile exams (the camera replaces it)."""
        return self.college.requires_attestation and not self.mobile_proctored

    def network_allowed(self, ip: str | None) -> bool:
        """The college's allowed networks, unless this is a mobile exam open to mobile data."""
        if self.mobile_proctored and self.mobile_any_network:
            return True
        return self.college.ip_allowed(ip)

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
    # Mobile exams: camera consent, the last camera heartbeat and what it said.
    proctor_consent_at = models.DateTimeField(null=True, blank=True)
    camera_check_at = models.DateTimeField(null=True, blank=True)  # first face check passed
    camera_state = models.CharField(max_length=16, blank=True)  # on / off / denied / unavailable
    camera_seen_at = models.DateTimeField(null=True, blank=True)  # last heartbeat (any state)
    camera_on_at = models.DateTimeField(null=True, blank=True)  # last heartbeat that said "on"
    face_tracking = models.CharField(max_length=16, blank=True)  # on / unavailable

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
        # Mobile exams (camera proctored): raised by the server from proctoring events.
        CAMERA_OFF = "camera_off", "Camera turned off or blocked"
        NO_FACE = "no_face", "No face in the camera"
        MULTIPLE_FACES = "multiple_faces", "More than one face in the camera"
        LOOKING_AWAY = "looking_away", "Looking away from the screen"
        ORIENTATION = "orientation", "Phone rotated out of portrait"
        LONG_PRESS = "long_press", "Repeated long-press or text selection"

    # Kinds the exam page may report directly (POST /exam/api/violation/). The camera kinds
    # only come from proctoring events, through the thresholds in settings.PROCTOR_RULES.
    BROWSER_KINDS = (
        "tab_switch", "window_blur", "fullscreen_exit", "devtools", "copy_attempt", "print_attempt",
        "multiple_monitors", "page_reload", "window_resized",
    )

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
        CAMERA_CONSENT = "camera_consent", "Agreed to camera proctoring"
        CAMERA_CHECK = "camera_check", "Passed the camera face check"
        CAMERA_LOST = "camera_lost", "Camera stopped"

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


class ProctorEvent(models.Model):
    """One proctoring observation from a mobile exam's browser (face tracking, camera, touch).

    The browser only reports what it saw, with the detector's confidence and how long it
    lasted; services.ingest_proctor_events decides (from settings.PROCTOR_RULES) whether it
    becomes a counted Violation under the college's lockout policy.
    """

    class Kind(models.TextChoices):
        NO_FACE = "no_face", "No face in the camera"
        MULTIPLE_FACES = "multiple_faces", "More than one face"
        LOOKING_AWAY = "looking_away", "Looking away (head turned or eyes off the screen)"
        FACE_TOO_FAR = "face_too_far", "Face too far from the camera"
        FACE_TOO_CLOSE = "face_too_close", "Face too close to the camera"
        POOR_LIGHT = "poor_light", "Too dark to see the face"
        CAMERA_MUTED = "camera_muted", "Camera paused by the phone"
        CAMERA_ENDED = "camera_ended", "Camera stopped or permission withdrawn"
        ORIENTATION = "orientation", "Phone rotated out of portrait"
        LONG_PRESS = "long_press", "Long-press on the screen"
        SELECTION = "selection", "Text selection attempt"
        CONTEXT_MENU = "context_menu", "Context menu attempt"
        TRACKING_UNAVAILABLE = "tracking_unavailable", "Face tracking unavailable on this phone"

    # Which Violation each kind can escalate to (kinds not listed never escalate).
    VIOLATION_FOR = {
        "no_face": "no_face",
        "multiple_faces": "multiple_faces",
        "looking_away": "looking_away",
        "camera_muted": "camera_off",
        "camera_ended": "camera_off",
        "orientation": "orientation",
        "long_press": "long_press",
        "selection": "long_press",
        "context_menu": "long_press",
    }

    attempt = models.ForeignKey(Attempt, on_delete=models.CASCADE, related_name="proctor_events")
    kind = models.CharField(max_length=24, choices=Kind.choices)
    confidence = models.FloatField(default=0)
    duration_ms = models.PositiveIntegerField(default=0)
    detail = models.CharField(max_length=200, blank=True)
    # Idempotent retries from a flaky connection: (page load id, sequence number) is unique.
    client_id = models.CharField(max_length=24)
    seq = models.PositiveIntegerField()
    occurred_at = models.DateTimeField(db_index=True)  # when it happened (server clock, from the browser's age)
    created_at = models.DateTimeField(default=timezone.now)
    violation = models.ForeignKey(Violation, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    escalated = models.BooleanField(default=False)  # this event (or a run it ended) was turned into a violation

    class Meta:
        ordering = ["-occurred_at", "-id"]
        constraints = [models.UniqueConstraint(fields=["attempt", "client_id", "seq"], name="uniq_proctor_event_seq")]


class ProctorSnapshot(models.Model):
    """A small JPEG from a mobile exam's front camera, for faculty review. Deleted at expires_at."""

    class Reason(models.TextChoices):
        CHECK = "check", "Face check"
        PERIODIC = "periodic", "Periodic"
        EVENT = "event", "On a proctoring event"
        VIOLATION = "violation", "On a violation"

    attempt = models.ForeignKey(Attempt, on_delete=models.CASCADE, related_name="snapshots")
    reason = models.CharField(max_length=16, choices=Reason.choices, default=Reason.PERIODIC)
    kind = models.CharField(max_length=24, blank=True)  # the event or violation kind it was taken for
    image = models.BinaryField()
    size = models.PositiveIntegerField(default=0)
    width = models.PositiveSmallIntegerField(default=0)
    height = models.PositiveSmallIntegerField(default=0)
    captured_at = models.DateTimeField()
    created_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField(db_index=True)

    class Meta:
        ordering = ["-captured_at", "-id"]
        indexes = [models.Index(fields=["attempt", "-captured_at"])]
