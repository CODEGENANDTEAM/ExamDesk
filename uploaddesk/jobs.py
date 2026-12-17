"""DB-backed background queue for copy checks.

Uploads only enqueue; the ``uploaddesk-worker`` container (``manage.py
uploaddesk_worker --loop 5``) claims jobs one at a time, runs them and writes
progress to the job row, which the results page polls. A job that fails is
retried up to MAX_TRIES times. When an assignment closes, the worker queues one
final re-check of every submission, so the "common content" discount is computed
over the complete set.
"""
from __future__ import annotations

import logging
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from .models import Assignment, CheckJob, Submission

logger = logging.getLogger("examdesk")
MAX_TRIES = 3
STALE_AFTER = timedelta(minutes=30)


def enqueue(assignment: Assignment, kind: str, submission: Submission | None = None) -> CheckJob:
    queued = CheckJob.objects.filter(assignment=assignment, status=CheckJob.Status.QUEUED)
    existing = queued.filter(kind=CheckJob.Kind.RECHECK).first()
    if existing is None and kind == CheckJob.Kind.SUBMISSION:
        existing = queued.filter(kind=kind, submission=submission).first()
    if existing is not None:
        return existing
    return CheckJob.objects.create(assignment=assignment, kind=kind, submission=submission)


def claim_next() -> CheckJob | None:
    with transaction.atomic():
        job = (
            CheckJob.objects.select_for_update(skip_locked=True)
            .filter(status=CheckJob.Status.QUEUED)
            .order_by("created_at", "id")
            .first()
        )
        if job is None:
            return None
        job.status = CheckJob.Status.RUNNING
        job.started_at = timezone.now()
        job.tries += 1
        job.save(update_fields=["status", "started_at", "tries"])
        return job


def run_job(job: CheckJob) -> CheckJob:
    from .similarity import run_check

    if job.submission_id:
        Submission.objects.filter(pk=job.submission_id).update(check_status=Submission.Check.RUNNING)

    def progress(done, total):
        CheckJob.objects.filter(pk=job.pk).update(done=done, total=total)

    try:
        message = run_check(job, progress=progress)
    except Exception as exc:  # noqa: BLE001 - recorded on the job, retried
        logger.exception("uploaddesk: check job %s failed", job.pk)
        job.refresh_from_db()
        job.message = f"{type(exc).__name__}: {exc}"[:300]
        if job.tries < MAX_TRIES:
            job.status = CheckJob.Status.QUEUED
        else:
            job.status = CheckJob.Status.FAILED
            job.finished_at = timezone.now()
            if job.submission_id:
                Submission.objects.filter(pk=job.submission_id).update(check_status=Submission.Check.FAILED)
        job.save(update_fields=["message", "status", "finished_at"])
        return job
    job.refresh_from_db()
    job.status = CheckJob.Status.DONE
    job.message = message[:300]
    job.done = job.total
    job.finished_at = timezone.now()
    job.save(update_fields=["status", "message", "done", "finished_at"])
    return job


def queue_final_checks(now=None) -> int:
    """One re-check of everything once an assignment has closed."""
    now = now or timezone.now()
    n = 0
    due = Assignment.objects.filter(final_check_queued_at__isnull=True, closes_at__lte=now).exclude(status=Assignment.Status.DRAFT)
    for assignment in due:
        if assignment.submissions.filter(is_current=True).count() > 1:
            enqueue(assignment, CheckJob.Kind.RECHECK)
            n += 1
        Assignment.objects.filter(pk=assignment.pk).update(final_check_queued_at=now)
    return n


def requeue_stale(now=None) -> int:
    now = now or timezone.now()
    return CheckJob.objects.filter(status=CheckJob.Status.RUNNING, started_at__lt=now - STALE_AFTER).update(status=CheckJob.Status.QUEUED)


def run_pending(limit: int | None = None) -> int:
    """Run queued jobs in this process (the worker loop; also used by tests)."""
    n = 0
    while limit is None or n < limit:
        job = claim_next()
        if job is None:
            break
        run_job(job)
        n += 1
    return n


def progress_for(assignment: Assignment) -> dict:
    active = list(CheckJob.objects.filter(assignment=assignment, status__in=[CheckJob.Status.QUEUED, CheckJob.Status.RUNNING]).order_by("created_at"))
    last = CheckJob.objects.filter(assignment=assignment, status__in=[CheckJob.Status.DONE, CheckJob.Status.FAILED]).order_by("-finished_at", "-id").first()
    running = next((j for j in active if j.status == CheckJob.Status.RUNNING), None)
    pct = 0
    if running and running.total:
        pct = int(100 * running.done / running.total)
    return {
        "busy": bool(active),
        "queued": sum(1 for j in active if j.status == CheckJob.Status.QUEUED),
        "running": bool(running),
        "percent": pct,
        "done": running.done if running else 0,
        "total": running.total if running else 0,
        "last": {
            "status": last.status, "message": last.message,
            "finished": timezone.localtime(last.finished_at).strftime("%d %b %Y %H:%M") if last and last.finished_at else "",
        } if last else None,
    }
