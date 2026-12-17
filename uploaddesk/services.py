"""Storing uploads (student submissions and faculty templates)."""
from __future__ import annotations

import hashlib

from django.conf import settings
from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone

from exams.models import CODE_ALPHABET

from . import files, jobs
from .files import FileRejected
from .models import Assignment, CheckJob, Submission, TemplateFile

KIND_TEXT = {"docx": "Word (.docx)", "pdf": "PDF"}


def normalise_code(code: str) -> str:
    return "".join((code or "").split()).upper()[:16]


def code_looks_valid(code: str) -> bool:
    return len(code) == 6 and all(c in CODE_ALPHABET for c in code)


def read_upload(uploaded, allowed_kinds: list[str]) -> tuple[bytes, files.Extracted, str]:
    """Size-check, sniff, validate and extract one uploaded file. Raises FileRejected."""
    limit = settings.UPLOADDESK_MAX_BYTES
    if uploaded is None:
        raise FileRejected("missing", "Choose a file to upload.")
    if uploaded.size > limit:
        raise FileRejected("size", f"The file is larger than {limit // (1024 * 1024)} MB. Compress the images in it or export it to PDF, then try again.")
    if uploaded.size == 0:
        raise FileRejected("empty", "The file is empty.")
    data = uploaded.read(limit + 1)
    if len(data) > limit:
        raise FileRejected("size", f"The file is larger than {limit // (1024 * 1024)} MB.")
    extracted = files.parse(data, uploaded.name or "", timeout=settings.UPLOADDESK_PARSE_TIMEOUT, isolate=settings.UPLOADDESK_PARSE_ISOLATE)
    if extracted.kind not in allowed_kinds:
        allowed = " or ".join(KIND_TEXT[k] for k in allowed_kinds)
        raise FileRejected("not_allowed", f"This submission accepts {allowed} only.")
    return data, extracted, hashlib.sha256(data).hexdigest()


def _fill(obj, extracted: files.Extracted) -> None:
    obj.kind = extracted.kind
    obj.text = extracted.text
    obj.mono_lines = extracted.mono_lines
    obj.text_status = extracted.status
    obj.word_count = extracted.word_count
    obj.pages = extracted.pages


def save_submission(assignment: Assignment, student, uploaded, data: bytes, extracted, sha256: str, ip: str | None) -> Submission:
    with transaction.atomic():
        previous = assignment.submissions.filter(student=student)
        versions = list(previous.select_for_update().values_list("version", flat=True))
        version = max(versions, default=0) + 1
        previous.filter(is_current=True).update(is_current=False)
        sub = Submission(
            assignment=assignment, student=student, version=version, is_current=True, original_name=(uploaded.name or "")[:255],
            sha256=sha256, size=len(data), uploaded_at=timezone.now(), ip=ip,
            check_status=Submission.Check.QUEUED if extracted.status == "ok" else Submission.Check.DONE,
        )
        _fill(sub, extracted)
        sub.file.save("upload", ContentFile(data), save=False)
        sub.save()
        if extracted.status == "ok":
            transaction.on_commit(lambda: jobs.enqueue(assignment, CheckJob.Kind.SUBMISSION, sub))
    return sub


def save_template(assignment: Assignment, uploaded, data: bytes, extracted, sha256: str, user) -> TemplateFile:
    tpl = TemplateFile(assignment=assignment, original_name=(uploaded.name or "")[:255], sha256=sha256, size=len(data), uploaded_by=user)
    _fill(tpl, extracted)
    tpl.file.save("template", ContentFile(data), save=False)
    tpl.save()
    if assignment.submissions.filter(is_current=True).count() > 1:
        transaction.on_commit(lambda: jobs.enqueue(assignment, CheckJob.Kind.RECHECK))
    return tpl


def can_upload_now(assignment: Assignment, current: Submission | None) -> tuple[bool, str]:
    if assignment.status == Assignment.Status.DRAFT:
        return False, "This submission is not open yet."
    now = timezone.now()
    if now < assignment.opens_at:
        return False, f"Submissions open at {timezone.localtime(assignment.opens_at):%d %b %Y, %H:%M} IST."
    if assignment.has_closed:
        return False, "Submissions have closed."
    if current is not None and not assignment.allow_resubmission:
        return False, "You have already submitted. This submission does not accept a second upload."
    return True, ""
