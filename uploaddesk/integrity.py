"""Who may not upload: students barred in AxonDesk, and (when faculty turn it on)
students ExamDesk itself auto-submitted for cheating.

AxonDesk contract (server to server, see the AxonDesk PR "Integrity API"):

    POST {AXONDESK_INTEGRITY_URL}            Authorization: Bearer {AXONDESK_INTEGRITY_TOKEN}
    {"tenant": "<AxonDesk tenant uuid>", "roll": "<roll number>"}
    200 {"tenant", "roll", "known": bool, "barred": bool, "reason": str, "since": iso|null}

The college's AxonDesk tenant ids (College settings) scope every lookup; a
student is barred if any of the college's tenants says so.

Unreachable AxonDesk: UPLOADDESK_INTEGRITY_FAIL_MODE, default "closed".
Fail-closed means a student cannot upload while their status cannot be
confirmed. That is the safe default here: otherwise a barred student only has
to upload while AxonDesk is down or slow, and the bar is silently bypassed;
whereas a refused honest student simply retries a minute later (the outage
answer is cached for only UPLOADDESK_INTEGRITY_DOWN_CACHE_SECONDS, default 20 s)
and faculty can extend the window. Answers are cached for
UPLOADDESK_INTEGRITY_CACHE_SECONDS (default 60 s), so a new bar takes effect
within a minute. Set the mode to "open" during a planned AxonDesk outage.
When the college has no AxonDesk tenant, or ExamDesk has no integrity token,
the AxonDesk check is not configured and is skipped (no fail mode applies).
"""
from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass

import requests
from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger("examdesk")


@dataclass
class Refusal:
    code: str  # axondesk_barred | examdesk_cheating | axondesk_unavailable
    message: str  # shown to the student
    detail: str  # for the audit log / staff


class Unavailable(Exception):
    pass


def _cache_key(tenant: str, roll: str) -> str:
    digest = hashlib.sha256(f"{tenant}:{roll.strip().lower()}".encode()).hexdigest()[:32]
    return f"uploaddesk:bar:{digest}"


def axondesk_configured(college) -> bool:
    return bool(college.tenant_ids and settings.AXONDESK_INTEGRITY_TOKEN and settings.AXONDESK_INTEGRITY_URL)


def axondesk_status(tenant: str, roll: str) -> dict:
    """{"barred": bool, "reason": str, "since": str|None}; raises Unavailable."""
    key = _cache_key(tenant, roll)
    cached = cache.get(key)
    if cached is not None:
        if cached == "down":
            raise Unavailable("AxonDesk unreachable (cached)")
        return cached
    try:
        resp = requests.post(
            settings.AXONDESK_INTEGRITY_URL,
            json={"tenant": tenant, "roll": roll.strip()},
            headers={"Authorization": f"Bearer {settings.AXONDESK_INTEGRITY_TOKEN}", "Accept": "application/json"},
            timeout=(3, 5),
            allow_redirects=False,
        )
        if resp.status_code != 200:
            raise Unavailable(f"AxonDesk answered HTTP {resp.status_code}")
        data = resp.json()
        if not isinstance(data, dict) or not isinstance(data.get("barred"), bool):
            raise Unavailable("AxonDesk sent an unexpected answer")
    except (requests.RequestException, ValueError, Unavailable) as exc:
        logger.warning("uploaddesk: integrity lookup failed: %s", exc)
        cache.set(key, "down", settings.UPLOADDESK_INTEGRITY_DOWN_CACHE_SECONDS)
        raise Unavailable(str(exc)) from exc
    answer = {"barred": data["barred"], "reason": str(data.get("reason") or "")[:300], "since": data.get("since")}
    cache.set(key, answer, settings.UPLOADDESK_INTEGRITY_CACHE_SECONDS)
    return answer


def examdesk_cheating(student) -> bool:
    from exams.models import Attempt

    return Attempt.objects.filter(
        student=student, submit_reason__in=[Attempt.SubmitReason.VIOLATIONS, Attempt.SubmitReason.FINAL_WARNING]
    ).exists()


def check(assignment, student) -> Refusal | None:
    """None when the student may upload to this assignment."""
    if assignment.refuse_examdesk_cheaters and examdesk_cheating(student):
        return Refusal(
            "examdesk_cheating",
            "You cannot submit here: an ExamDesk examination of yours was submitted automatically for cheating. "
            "Speak to your faculty if you think this is a mistake.",
            "ExamDesk recorded an examination auto-submitted for violations",
        )
    college = assignment.college
    if not (assignment.check_axondesk and axondesk_configured(college)):
        return None
    unavailable = None
    for tenant in college.tenant_ids:
        try:
            status = axondesk_status(tenant, student.roll_no)
        except Unavailable as exc:
            unavailable = str(exc)
            continue
        if status["barred"]:
            since = f" since {status['since'][:10]}" if status.get("since") else ""
            return Refusal(
                "axondesk_barred",
                "You cannot submit: your college has barred you from submissions after an integrity violation recorded "
                "in the lab. Speak to your faculty or the college administration.",
                f"Barred in AxonDesk{since}" + (f": {status['reason']}" if status["reason"] else ""),
            )
    if unavailable is not None and settings.UPLOADDESK_INTEGRITY_FAIL_MODE != "open":
        return Refusal(
            "axondesk_unavailable",
            "Submissions are paused for a moment: the college's integrity check could not be reached. "
            "Try again in a minute; your deadline has not changed.",
            f"AxonDesk integrity check unavailable ({unavailable}); refused (fail-closed)",
        )
    return None
