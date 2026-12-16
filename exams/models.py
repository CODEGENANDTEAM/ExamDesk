from __future__ import annotations

import secrets
from datetime import timedelta

from django.conf import settings
from django.db import models
from django.utils import timezone

from academics.models import ClassGroup, Option, Question, Student, Topic
from accounts.models import College

# No 0/O, 1/I/L, 2/Z, 5/S, 8/B: easy to read off a projector.
CODE_ALPHABET = "ACDEFGHJKMNPQRTUVWXY34679"
CODE_LENGTH = 6
ALLOWED_QUESTION_COUNTS = (10, 15, 25, 35)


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
    classes = models.ManyToManyField(ClassGroup, related_name="exams")
    topics = models.ManyToManyField(Topic, blank=True, related_name="exams", help_text="Empty draws from the whole bank.")
    num_questions = models.PositiveIntegerField(default=25)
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

    def question_pool(self):
        qs = Question.objects.filter(college=self.college, is_active=True)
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

    class Meta:
        constraints = [models.UniqueConstraint(fields=["exam", "student"], name="one_attempt_per_student_exam")]
        ordering = ["student__roll_no"]

    def __str__(self) -> str:
        return f"{self.exam} / {self.student.roll_no}"

    def compute_deadline(self):
        base = min(self.started_at + timedelta(minutes=self.exam.duration_minutes), self.exam.ends_at)
        return base + timedelta(seconds=self.extra_seconds)

    def seconds_left(self, now=None) -> int:
        if self.status == self.Status.SUBMITTED:
            return 0
        now = now or timezone.now()
        return max(0, int((self.deadline - now).total_seconds()))

    @property
    def is_final(self) -> bool:
        return self.status == self.Status.SUBMITTED

    STUDENT_SUBMIT_TEXT = {
        "student": "You submitted it on time.",
        "time_up": "It was submitted automatically when your time was up.",
        "violations": "It was submitted automatically after violations were recorded.",
        "faculty": "It was submitted by your invigilator.",
        "exam_closed": "It was submitted when the exam was closed.",
    }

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
