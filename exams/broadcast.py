"""Push monitor updates to faculty dashboards over Channels.

Failures here never break an exam request: the dashboard also polls.
"""
from __future__ import annotations

import logging

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.db import transaction

logger = logging.getLogger("examdesk")


def group_name(exam_id: int) -> str:
    return f"exam-monitor-{exam_id}"


def _send(exam_id: int, message: dict) -> None:
    layer = get_channel_layer()
    if layer is None:
        return
    try:
        async_to_sync(layer.group_send)(group_name(exam_id), message)
    except Exception as exc:  # Redis down must not fail the student's request
        logger.warning("monitor broadcast failed: %s", exc)


def attempt_changed(attempt) -> None:
    attempt_id, exam_id = attempt.pk, attempt.exam_id

    def send():
        from .models import Attempt
        from .services import override_for, row_for

        fresh = Attempt.objects.select_related("exam__college", "student__class_group").filter(pk=attempt_id).first()
        if fresh is None:
            return
        row = row_for(fresh.exam, fresh.student, fresh, override=override_for(fresh.exam, fresh.student))
        _send(exam_id, {"type": "monitor.row", "row": row})

    transaction.on_commit(send)


def student_changed(exam, student) -> None:
    def send():
        from .services import override_for, row_for

        attempt = exam.attempts.filter(student=student).first()
        _send(exam.id, {"type": "monitor.row", "row": row_for(exam, student, attempt, override=override_for(exam, student))})

    transaction.on_commit(send)


def alert(attempt, message: str) -> None:
    exam_id = attempt.exam_id
    transaction.on_commit(lambda: _send(exam_id, {"type": "monitor.alert", "message": message, "student": attempt.student_id}))
