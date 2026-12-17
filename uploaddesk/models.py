"""UploadDesk: document submissions (Word / PDF) with copy detection.

Part of ExamDesk: the same colleges, classes, students and staff accounts.
Students sign in with a submission code + roll number + student ID on
uploaddesk.<domain>; faculty manage submissions and review flagged pairs in the
ExamDesk staff area.
"""
from __future__ import annotations

import secrets
import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone

from academics.models import ClassGroup, Student, Subject
from accounts.models import College
from exams.models import CODE_ALPHABET, CODE_LENGTH


def generate_submission_code() -> str:
    while True:
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
        if not Assignment.objects.filter(code=code).exists():
            return code


def _upload_path(instance, filename: str) -> str:
    # Never the student's file name: a random name in a per-college folder.
    ext = ".pdf" if getattr(instance, "kind", "") == "pdf" else ".docx"
    college = instance.assignment.college_id
    return f"uploaddesk/{college}/{instance.assignment_id}/{uuid.uuid4().hex}{ext}"


class Assignment(models.Model):
    """A submission window faculty open for one or more classes: an assignment or a practical exam."""

    class Kind(models.TextChoices):
        ASSIGNMENT = "assignment", "Assignment"
        PRACTICAL = "practical", "Practical examination"

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        PUBLISHED = "published", "Open for submissions"
        CLOSED = "closed", "Closed"

    college = models.ForeignKey(College, on_delete=models.CASCADE, related_name="assignments")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    title = models.CharField(max_length=200)
    kind = models.CharField(max_length=16, choices=Kind.choices, default=Kind.ASSIGNMENT)
    subject = models.ForeignKey(Subject, null=True, blank=True, on_delete=models.SET_NULL, related_name="assignments")
    classes = models.ManyToManyField(ClassGroup, related_name="assignments")
    instructions = models.TextField(blank=True)
    opens_at = models.DateTimeField()
    closes_at = models.DateTimeField()
    accept_docx = models.BooleanField("Accept Word (.docx)", default=True)
    accept_pdf = models.BooleanField("Accept PDF", default=True)
    allow_resubmission = models.BooleanField(default=True, help_text="Students may replace their file until the window closes; the latest version is checked.")
    contains_code = models.BooleanField(
        "Practical (contains code)", default=False,
        help_text="Detect code in the documents and compare it token by token, so renamed variables and changed spacing still match.",
    )
    # Thresholds (percent). A pair is flagged when any one score reaches its threshold.
    exact_threshold = models.PositiveSmallIntegerField(
        "Exact copy threshold (%)", default=25,
        help_text="Share of the smaller document's text fingerprints found in the other one.",
    )
    reworded_threshold = models.PositiveSmallIntegerField(
        "Reworded copy threshold (%)", default=30,
        help_text="Share of a document's passages that say the same thing as passages of the other one, in other words.",
    )
    passage_similarity = models.PositiveSmallIntegerField(
        "Passage similarity (%)", default=80,
        help_text="How alike two passages must be in meaning to count (cosine × 100). Higher is stricter.",
    )
    code_threshold = models.PositiveSmallIntegerField(
        "Code structure threshold (%)", default=40,
        help_text="Share of the smaller document's normalised code fingerprints found in the other one.",
    )
    common_share = models.PositiveSmallIntegerField(
        "Common-content share (%)", default=40,
        help_text="Text or code found in at least this share of submissions is treated as expected (e.g. the same standard functions) and ignored. Applies from 5 submissions.",
    )
    compare_earlier_batches = models.BooleanField(
        default=False, help_text="Also compare with earlier submissions for the same subject (previous batches)."
    )
    refuse_examdesk_cheaters = models.BooleanField(
        "Refuse students auto-submitted for cheating in ExamDesk", default=False,
        help_text="Students whose ExamDesk examination was submitted automatically for violations cannot upload.",
    )
    check_axondesk = models.BooleanField(
        "Refuse students barred in AxonDesk", default=True,
        help_text="Asks AxonDesk at sign-in and upload whether the student is barred from submissions (needs the college's AxonDesk tenant).",
    )
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.DRAFT)
    code = models.CharField(max_length=CODE_LENGTH, unique=True, null=True, blank=True)
    final_check_queued_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-closes_at"]

    def __str__(self) -> str:
        return self.title

    @property
    def accepted_kinds(self) -> list[str]:
        return [k for k, on in (("docx", self.accept_docx), ("pdf", self.accept_pdf)) if on]

    @property
    def accepted_text(self) -> str:
        names = {"docx": "Word (.docx)", "pdf": "PDF"}
        return " or ".join(names[k] for k in self.accepted_kinds)

    @property
    def is_open(self) -> bool:
        now = timezone.now()
        return self.status == self.Status.PUBLISHED and self.opens_at <= now < self.closes_at

    @property
    def has_closed(self) -> bool:
        return self.status == self.Status.CLOSED or timezone.now() >= self.closes_at

    def eligible_students(self):
        return Student.objects.filter(college=self.college, is_active=True, class_group__in=self.classes.all()).select_related("class_group")

    def current_submissions(self):
        return self.submissions.filter(is_current=True).select_related("student__class_group")


class Analysed(models.Model):
    """Extracted text and the fingerprints / embeddings derived from it."""

    class TextStatus(models.TextChoices):
        OK = "ok", "Text extracted"
        SCANNED = "scanned", "Scanned (image only): needs manual review"
        EMPTY = "empty", "No text found: needs manual review"

    kind = models.CharField(max_length=8)  # docx | pdf, from the file's bytes
    text = models.TextField(blank=True)
    mono_lines = models.JSONField(default=list, blank=True)
    text_status = models.CharField(max_length=12, choices=TextStatus.choices, default=TextStatus.OK)
    word_count = models.PositiveIntegerField(default=0)
    pages = models.PositiveIntegerField(default=0)
    # Filled by the background check (uploaddesk.similarity.analyse).
    code_spans = models.JSONField(default=list, blank=True)
    text_fps = models.JSONField(default=list, blank=True)  # [[hash, char_start, char_end], ...]
    code_fps = models.JSONField(default=list, blank=True)  # [[hash, char_start, char_end, token_index], ...]
    code_tokens = models.PositiveIntegerField(default=0)
    chunk_spans = models.JSONField(default=list, blank=True)  # [[char_start, char_end], ...]
    embeddings = models.BinaryField(blank=True, default=b"")
    engine = models.CharField(max_length=16, blank=True)
    analysis_version = models.PositiveSmallIntegerField(default=0)
    analysed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        abstract = True

    @property
    def needs_review(self) -> bool:
        return self.text_status != self.TextStatus.OK


class TemplateFile(Analysed):
    """Starter / template material from faculty. Its content is never counted as copying."""

    assignment = models.ForeignKey(Assignment, on_delete=models.CASCADE, related_name="templates")
    file = models.FileField(upload_to=_upload_path, max_length=255)
    original_name = models.CharField(max_length=255)
    sha256 = models.CharField(max_length=64)
    size = models.PositiveIntegerField(default=0)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["uploaded_at"]


class Submission(Analysed):
    class Check(models.TextChoices):
        QUEUED = "queued", "Waiting to be checked"
        RUNNING = "running", "Checking"
        DONE = "done", "Checked"
        FAILED = "failed", "Check failed"

    assignment = models.ForeignKey(Assignment, on_delete=models.CASCADE, related_name="submissions")
    student = models.ForeignKey(Student, on_delete=models.CASCADE, related_name="submissions")
    version = models.PositiveIntegerField(default=1)
    is_current = models.BooleanField(default=True)
    file = models.FileField(upload_to=_upload_path, max_length=255)
    original_name = models.CharField(max_length=255)  # shown to staff only; never compared
    sha256 = models.CharField(max_length=64)
    size = models.PositiveIntegerField(default=0)
    uploaded_at = models.DateTimeField(default=timezone.now)
    ip = models.GenericIPAddressField(null=True, blank=True)
    check_status = models.CharField(max_length=12, choices=Check.choices, default=Check.QUEUED)
    top_score = models.FloatField(default=0)
    flagged = models.BooleanField(default=False)

    class Meta:
        ordering = ["-uploaded_at"]
        constraints = [models.UniqueConstraint(fields=["assignment", "student", "version"], name="uniq_submission_version")]
        indexes = [models.Index(fields=["assignment", "is_current"])]

    def __str__(self) -> str:
        return f"{self.assignment} / {self.student.roll_no} v{self.version}"


class Match(models.Model):
    """A compared pair of submissions with at least one score at its threshold (or reviewed)."""

    class Review(models.TextChoices):
        OPEN = "open", "Not reviewed"
        REVIEWED = "reviewed", "Reviewed"
        CONFIRMED = "confirmed", "Confirmed copying"
        FALSE_POSITIVE = "false_positive", "False positive"

    assignment = models.ForeignKey(Assignment, on_delete=models.CASCADE, related_name="matches")
    a = models.ForeignKey(Submission, on_delete=models.CASCADE, related_name="+")
    b = models.ForeignKey(Submission, on_delete=models.CASCADE, related_name="+")
    exact_score = models.FloatField(default=0)
    reworded_score = models.FloatField(default=0)
    code_score = models.FloatField(default=0)
    score = models.FloatField(default=0, db_index=True)
    reasons = models.JSONField(default=list)  # "exact" | "reworded" | "code"
    passages = models.JSONField(default=list)  # [{"kind", "a": [s, e], "b": [s, e], "sim"?}]
    flagged = models.BooleanField(default=True)
    review = models.CharField(max_length=16, choices=Review.choices, default=Review.OPEN)
    note = models.CharField(max_length=500, blank=True)
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    reviewed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    REASON_TEXT = {"exact": "Exact copy", "reworded": "Reworded", "code": "Code structure"}

    class Meta:
        ordering = ["-score", "id"]
        constraints = [models.UniqueConstraint(fields=["a", "b"], name="uniq_match_pair")]

    @property
    def reason_labels(self) -> list[str]:
        return [self.REASON_TEXT.get(r, r) for r in self.reasons]


class CheckJob(models.Model):
    """The background-check queue (worked by ``manage.py uploaddesk_worker``)."""

    class Kind(models.TextChoices):
        SUBMISSION = "submission", "Check one submission against the others"
        RECHECK = "recheck", "Re-check every submission"

    class Status(models.TextChoices):
        QUEUED = "queued", "Queued"
        RUNNING = "running", "Running"
        DONE = "done", "Done"
        FAILED = "failed", "Failed"

    assignment = models.ForeignKey(Assignment, on_delete=models.CASCADE, related_name="jobs")
    submission = models.ForeignKey(Submission, null=True, blank=True, on_delete=models.CASCADE, related_name="jobs")
    kind = models.CharField(max_length=16, choices=Kind.choices)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.QUEUED, db_index=True)
    total = models.PositiveIntegerField(default=0)
    done = models.PositiveIntegerField(default=0)
    message = models.CharField(max_length=300, blank=True)
    tries = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(default=timezone.now)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["created_at", "id"]
