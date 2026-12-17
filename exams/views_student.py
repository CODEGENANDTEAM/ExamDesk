"""Student side: password-less sign-in and the exam API.

The browser never receives the full paper or any correctness information:
it fetches one question at a time (text + shuffled option texts) and refers
to options by their index in its own shuffled order.
"""
from __future__ import annotations

import hmac
import json
import time
from functools import wraps

from django.conf import settings
from django.http import Http404, JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from academics.models import Option
from accounts.utils import client_ip, rate_exceeded, rate_hit

from . import broadcast, services
from .attestation import AttestationError, issue_nonce, verify_token
from .models import Attempt, Exam, ProctorEvent, Violation
from .services import ExamError

SEAT = "exam_seat"
SEAT_TOKENS = "exam_seat_tokens"
PENDING = "exam_pending_signin"
RESULT = "exam_result_attempt"
STUDENT = "exam_student"  # the student whose credentials this browser proved (dashboard, history)
ATTEST_FAILS = "exam_attest_failures"
PENDING_MAX_AGE = 180


def _json_body(request) -> dict:
    try:
        data = json.loads(request.body or b"{}")
    except (ValueError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _error(code: str, message: str, status: int = 400, **extra) -> JsonResponse:
    return JsonResponse({"ok": False, "error": code, "message": message, **extra}, status=status)


def _ensure_session(request) -> str:
    if not request.session.session_key:
        request.session.save()
    return request.session.session_key


def current_attempt(request) -> Attempt | None:
    seat = request.session.get(SEAT)
    if not isinstance(seat, dict):
        return None
    attempt = Attempt.objects.select_related("exam__college", "student").filter(pk=seat.get("attempt")).first()
    if attempt is None or not seat.get("token"):
        return None
    import hmac

    if not hmac.compare_digest(attempt.session_token_hash, services.hash_token(seat["token"])):
        return None  # moved to another PC: this browser lost the seat
    return attempt


def exam_api(view):
    """Resolve the session's attempt, enforce network, deadline and attestation."""

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        attempt = current_attempt(request)
        if attempt is None:
            return _error("no_seat", "You are not signed in to an exam on this browser.", 401)
        if not attempt.exam.network_allowed(client_ip(request)):
            return _error("network", "Exam requests must come from the college lab network.", 403)
        services.touch(attempt)
        if not services.enforce_deadline(attempt):
            services.enforce_attestation(attempt)
            attempt.refresh_from_db()
        return view(request, attempt, *args, **kwargs)

    return wrapper


def state_payload(attempt: Attempt) -> dict:
    exam = attempt.exam
    college = exam.college
    override = services.override_for(attempt.exam, attempt.student)
    now = timezone.now()
    starts_in = (attempt.started_at - now).total_seconds()
    return {
        "ok": True,
        "status": attempt.status,
        # Server-authoritative timeline: the browser only counts down between polls.
        "phase": services.attempt_phase(attempt, now),
        "starts_in": max(0.0, round(starts_in, 1)),
        "warning_in": max(0.0, round(starts_in - settings.EXAM_WARNING_SECONDS, 1)),
        "acknowledged": attempt.acknowledged,
        "recovered": attempt.recovered,
        "final_warning": attempt.recovered and not attempt.is_final,
        "can_recover": attempt.status == Attempt.Status.LOCKED and not services.recovery_block_reason(attempt, now),
        "device_verified": attempt.device_verified,
        "seconds_left": attempt.seconds_left(now),
        "total": attempt.total,
        "answered": services.answered_positions(attempt) if not attempt.is_final else [],
        "marked": services.marked_positions(attempt) if not attempt.is_final else [],
        "pc": attempt.pc_host if attempt.device_verified else "",
        "violations": attempt.violation_count,
        "violation_limit": services.violation_limit(college.violation_policy),
        "attestation": exam.requires_attestation and not (override and override.allow_unverified),
        "submit_reason": attempt.get_submit_reason_display() if attempt.submit_reason else "",
        "mobile": exam.mobile_proctored,
        "camera_consent": attempt.proctor_consent_at is not None,
        "camera_ready": exam.mobile_proctored and services.camera_ready(attempt, now),
    }


# ------------------------------------------------------------------ sign-in
def signin_page(request):
    attempt = current_attempt(request)
    if attempt is not None and not attempt.is_final:
        return redirect("exam_write")
    return render(request, "exams/signin.html", {"agent_url": settings.AXONDESK_AGENT_URL})


def device_label(user_agent: str) -> str:
    """A short, unverified description of the student's device for the monitor ("Android · Chrome")."""
    ua = user_agent or ""
    os_name = next((name for key, name in (
        ("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"), ("Windows", "Windows PC"),
        ("Macintosh", "Mac"), ("CrOS", "Chromebook"), ("Linux", "Linux"),
    ) if key in ua), "Unknown device")
    browser = next((name for key, name in (
        ("SamsungBrowser", "Samsung Internet"), ("EdgA", "Edge"), ("Edg/", "Edge"), ("OPR", "Opera"), ("Firefox", "Firefox"),
        ("FxiOS", "Firefox"), ("CriOS", "Chrome"), ("Chrome", "Chrome"), ("Safari", "Safari"),
    ) if key in ua), "")
    return f"{os_name} · {browser}" if browser else os_name


def _admit_response(request, exam, student, device=None):
    tokens = request.session.get(SEAT_TOKENS) or {}
    token = tokens.get(str(exam.pk)) or services.new_session_token()
    label = device_label(request.META.get("HTTP_USER_AGENT", "")) if exam.mobile_proctored else ""
    attempt, kind = services.admit(exam, student, token=token, ip=client_ip(request), device=device, device_label=label)
    request.session.cycle_key()  # no session fixation onto an exam seat
    tokens[str(exam.pk)] = token
    request.session[SEAT_TOKENS] = tokens
    request.session[SEAT] = {"attempt": attempt.pk, "token": token}
    request.session[STUDENT] = student.pk
    request.session.pop(PENDING, None)
    request.session[ATTEST_FAILS] = 0
    return JsonResponse({"ok": True, "next": "/exam/home/", "kind": kind})


@require_POST
def signin_api(request):
    data = _json_body(request)
    ip = client_ip(request)
    code = services.normalise_code(str(data.get("code", "")))
    roll = str(data.get("roll_no", "")).strip()[:40]
    # Only failed sign-ins count. A lab sits behind one NAT address, so counting
    # successes would refuse the 31st student; and inside a college's own
    # allow-listed network the per-IP budget is skipped altogether so one
    # student spamming bad roll numbers cannot lock the whole lab out (the
    # per-roll budget still stops student_id guessing).
    ip_key, roll_key = f"signin:ip:{ip}", f"signin:roll:{code}:{roll.lower()}"
    hinted = Exam.objects.select_related("college").filter(code=code).first() if code else None
    trusted_lab = bool(hinted and hinted.college.networks and hinted.college.ip_allowed(ip))
    if (not trusted_lab and rate_exceeded(ip_key, settings.SIGNIN_RATE_PER_IP)) or rate_exceeded(roll_key, settings.SIGNIN_RATE_PER_ROLL):
        return _error("rate_limited", "Too many attempts. Wait a few minutes and try again.", 429)
    try:
        exam, student = services.resolve_signin(code=code, roll_no=roll, student_id=str(data.get("student_id", "")), ip=ip)
    except ExamError as exc:
        if exc.code == "invalid":
            rate_hit(ip_key, settings.SIGNIN_RATE_PER_IP)
            rate_hit(roll_key, settings.SIGNIN_RATE_PER_ROLL)
        return _error(exc.code, exc.message, 403 if exc.code == "network" else 400)

    # Credentials are proven from here on: only now may the reply be specific
    # to this student (submitted, locked, not open yet, closed, elsewhere).
    token = (request.session.get(SEAT_TOKENS) or {}).get(str(exam.pk))
    try:
        state, existing = services.signin_state(exam, student, token)
    except ExamError as exc:
        if exc.code == "elsewhere":
            services.log_refusal(exam, student, ip, exc.code)
            broadcast.student_changed(exam, student)
            return _error(exc.code, exc.message, 409)
        extra = {}
        if exc.code == "not_open":
            opens = services.signin_opens_at(exam)
            extra = {"opens_at": opens.isoformat(), "opens_in": max(0, int((opens - timezone.now()).total_seconds()))}
        return _error(exc.code, exc.message, **extra)
    if state in ("submitted", "locked"):
        request.session.cycle_key()
        request.session[RESULT] = existing.pk
        request.session[STUDENT] = student.pk
        request.session.pop(PENDING, None)
        if state == "submitted":
            request.session.pop(SEAT, None)
        if state == "locked":
            return JsonResponse({"ok": True, "state": "locked", "next": "/exam/locked/"})
        if services.results_visible(exam):
            return JsonResponse({"ok": True, "state": "submitted", "next": "/exam/result/"})
        return JsonResponse({"ok": True, "state": "submitted", "next": "/exam/done/"})

    override = services.override_for(exam, student)
    if exam.requires_attestation and not (override and override.allow_unverified):
        nonce = issue_nonce(session_key=_ensure_session(request), exam=exam, student=student)
        request.session[PENDING] = {"exam": exam.pk, "student": student.pk, "at": time.time()}
        return JsonResponse({"ok": True, "attest": True, "nonce": nonce, "agent": settings.AXONDESK_AGENT_URL})
    try:
        return _admit_response(request, exam, student)
    except ExamError as exc:
        services.log_refusal(exam, student, ip, exc.code)
        broadcast.student_changed(exam, student)
        return _error(exc.code, exc.message, 409 if exc.code == "elsewhere" else 400)


@require_POST
def signin_attest(request):
    pending = request.session.get(PENDING)
    if not isinstance(pending, dict) or time.time() - pending.get("at", 0) > PENDING_MAX_AGE:
        return _error("expired", "Sign-in timed out. Start again.")
    attest_key = f"signin:attest:{client_ip(request)}"
    if rate_exceeded(attest_key, settings.SIGNIN_RATE_PER_IP):  # failures only, as above
        return _error("rate_limited", "Too many attempts. Wait a few minutes and try again.", 429)
    exam = Exam.objects.select_related("college").filter(pk=pending["exam"]).first()
    student = exam.eligible_students().filter(pk=pending["student"]).first() if exam else None
    if exam is None or student is None:
        return _error("expired", "Sign-in timed out. Start again.")
    data = _json_body(request)
    ip = client_ip(request)
    if not exam.network_allowed(ip):
        return _error("network", "This exam can only be taken from the college lab network.", 403)
    token = data.get("token")
    try:
        if not token:
            raise AttestationError("agent_unreachable", str(data.get("error", ""))[:100])
        device = verify_token(token, session_key=_ensure_session(request), exam=exam, college=exam.college)
    except AttestationError as exc:
        rate_hit(attest_key, settings.SIGNIN_RATE_PER_IP)
        request.session.pop(PENDING, None)
        services.log_refusal(exam, student, ip, f"device_unverified:{exc.code}"[:64])
        broadcast.student_changed(exam, student)
        return _error(
            "device_unverified",
            "This PC could not be verified as a college lab PC (AxonDesk). Ask your invigilator.",
            403,
            reason=exc.code,
        )
    # Lab-PC registry: every verified PC is recorded; with the college setting on, only
    # PCs an admin authorised may sit the exam (the invigilator's "allow unverified
    # device" skips attestation altogether, and is audit-logged where it is granted).
    pc = services.note_lab_pc(exam.college, device)
    refusal = services.lab_pc_refusal(exam.college, pc)
    if refusal:
        request.session.pop(PENDING, None)
        services.log_refusal(exam, student, ip, "device_unauthorised")
        broadcast.student_changed(exam, student)
        return _error("device_unauthorised", refusal, 403)
    try:
        return _admit_response(request, exam, student, device=device)
    except ExamError as exc:
        services.log_refusal(exam, student, ip, exc.code)
        broadcast.student_changed(exam, student)
        return _error(exc.code, exc.message, 409 if exc.code == "elsewhere" else 400)


@require_POST
def signout(request):
    for key in (SEAT, PENDING, RESULT, STUDENT):
        request.session.pop(key, None)
    return redirect("exam_signin")


# ------------------------------------------------------------------ exam page
def write_page(request):
    attempt = current_attempt(request)
    if attempt is None:
        return redirect("exam_signin")
    if attempt.is_final or services.enforce_deadline(attempt):
        return redirect("exam_done")
    exam = attempt.exam
    if exam.mobile_proctored:
        # Read by SecurityHeadersMiddleware: this page alone may use the camera and compile WebAssembly.
        request.examdesk_camera_page = True
    return render(
        request,
        "exams/write.html",
        {
            "attempt": attempt,
            "exam": exam,
            "student": attempt.student,
            "mobile": exam.mobile_proctored,
            "proctor": _proctor_config() if exam.mobile_proctored else None,
            "proctor_json": json.dumps(_proctor_config()) if exam.mobile_proctored else "",
            "triggers": services.violation_triggers(exam.college, exam),
            "rules": services.violation_rules(exam.college.violation_policy),
            "final_rules": services.violation_rules(exam.college.violation_policy, final_warning=True),
            "agent_url": settings.AXONDESK_AGENT_URL,
            "attest_interval": settings.ATTESTATION_INTERVAL_SECONDS,
        },
    )


@require_GET
@exam_api
def api_state(request, attempt):
    if request.GET.get("boot") == "1" and not attempt.is_final:
        Attempt.objects.filter(pk=attempt.pk).update(page_loads=attempt.page_loads + 1)
        if attempt.page_loads + 1 > 1:
            services.record_violation(attempt, Violation.Kind.PAGE_RELOAD, "exam page loaded again")
        attempt.refresh_from_db()
    return JsonResponse(state_payload(attempt))


def _not_started(attempt):
    return _error("not_started", "Your exam has not started yet.", 425, state=state_payload(attempt))


@require_GET
@exam_api
def api_question(request, attempt, position):
    if attempt.is_final:
        return _error("final", "This exam has been submitted.", 409, state=state_payload(attempt))
    if attempt.status == Attempt.Status.LOCKED:
        return _error("locked", "Your exam is locked. Ask your invigilator.", 423, state=state_payload(attempt))
    if not services.is_writing(attempt):
        return _not_started(attempt)
    if attempt.exam.mobile_proctored and not services.camera_ready(attempt):
        # The paper pauses (never a violation) until the phone reports its camera again.
        return _error("camera_required", "Your camera must be on to see the questions.", 428, state=state_payload(attempt))
    try:
        payload = services.question_payload(attempt, position)
    except ExamError as exc:
        return _error(exc.code, exc.message, 404)
    return JsonResponse({"ok": True, "question": payload, "seconds_left": attempt.seconds_left()})


@require_POST
@exam_api
def api_answer(request, attempt):
    data = _json_body(request)
    position, choice = data.get("position"), data.get("choice")
    if not isinstance(position, int) or not (choice is None or isinstance(choice, int)) or isinstance(choice, bool):
        return _error("bad_request", "Bad answer.")
    try:
        services.save_answer(attempt, position, choice)
    except ExamError as exc:
        attempt.refresh_from_db()
        status = {"final": 409, "locked": 423, "not_started": 425}.get(exc.code, 400)
        return _error(exc.code, exc.message, status, state=state_payload(attempt))
    return JsonResponse({"ok": True, "position": position, "choice": choice, "seconds_left": attempt.seconds_left()})


@require_POST
@exam_api
def api_mark(request, attempt):
    """Mark (or unmark) a question for review. Persisted server-side per answer."""
    data = _json_body(request)
    position, marked = data.get("position"), data.get("marked")
    if not isinstance(position, int) or isinstance(position, bool) or not isinstance(marked, bool):
        return _error("bad_request", "Bad request.")
    try:
        services.set_review_mark(attempt, position, marked)
    except ExamError as exc:
        attempt.refresh_from_db()
        status = {"final": 409, "locked": 423, "not_started": 425, "bad_position": 404}.get(exc.code, 400)
        return _error(exc.code, exc.message, status, state=state_payload(attempt))
    return JsonResponse({"ok": True, "position": position, "marked": marked})


@require_POST
@exam_api
def api_violation(request, attempt):
    data = _json_body(request)
    kind = str(data.get("kind", ""))
    if kind not in Violation.BROWSER_KINDS:
        # Camera kinds only come from proctoring events, through the server's thresholds.
        return _error("bad_kind", "Unknown event.")
    services.record_violation(attempt, kind, str(data.get("detail", ""))[:300])
    attempt.refresh_from_db()
    return JsonResponse(state_payload(attempt))


@require_POST
@exam_api
def api_attest_nonce(request, attempt):
    if attempt.is_final:
        return _error("final", "Submitted.", 409)
    nonce = issue_nonce(session_key=_ensure_session(request), exam=attempt.exam, student=attempt.student)
    return JsonResponse({"ok": True, "nonce": nonce})


@require_POST
@exam_api
def api_attest(request, attempt):
    """Mid-exam attestation. Two consecutive failures (one retry) count as a violation."""
    if attempt.is_final:
        return JsonResponse(state_payload(attempt))
    data = _json_body(request)
    token = data.get("token")
    try:
        if not token:
            raise AttestationError("agent_unreachable", "")
        device = verify_token(token, session_key=_ensure_session(request), exam=attempt.exam, college=attempt.exam.college)
    except AttestationError as exc:
        fails = int(request.session.get(ATTEST_FAILS, 0)) + 1
        request.session[ATTEST_FAILS] = fails
        if fails >= 2:
            request.session[ATTEST_FAILS] = 0
            override = services.override_for(attempt.exam, attempt.student)
            if attempt.exam.requires_attestation and not (override and override.allow_unverified):
                services.record_violation(attempt, Violation.Kind.DEVICE_UNVERIFIED, exc.code)
        attempt.refresh_from_db()
        return JsonResponse({**state_payload(attempt), "verified": False, "retry": fails == 1})
    request.session[ATTEST_FAILS] = 0
    services.note_lab_pc(attempt.exam.college, device)
    if attempt.pc_device_id and device["sub"] != attempt.pc_device_id:
        services.record_violation(attempt, Violation.Kind.DEVICE_UNVERIFIED, "attested from a different PC")
    else:
        services.record_attestation(attempt, device)
    attempt.refresh_from_db()
    return JsonResponse({**state_payload(attempt), "verified": True})


@require_POST
@exam_api
def api_submit(request, attempt):
    if attempt.status == Attempt.Status.LOCKED:
        return _error("locked", "Your exam is locked. Ask your invigilator.", 423, state=state_payload(attempt))
    if not attempt.is_final and not services.is_writing(attempt):
        return _not_started(attempt)
    services.finalize(attempt, Attempt.SubmitReason.STUDENT)
    attempt.refresh_from_db()
    return JsonResponse({**state_payload(attempt), "next": "/exam/done/"})


@require_POST
@exam_api
def api_ack(request, attempt):
    """The pre-exam warning (or the final warning after a recovery) was read and understood."""
    data = _json_body(request)
    if data.get("understood") is not True:
        return _error("not_understood", "Tick \"I have read and understood\" first.")
    try:
        services.acknowledge_warning(attempt, ip=client_ip(request))
    except ExamError as exc:
        attempt.refresh_from_db()
        status = {"final": 409, "locked": 423, "too_early": 425}.get(exc.code, 400)
        return _error(exc.code, exc.message, status, state=state_payload(attempt))
    attempt.refresh_from_db()
    return JsonResponse(state_payload(attempt))


@require_POST
def api_recover(request):
    """A recovery code from the invigilator, typed on the locked or submitted screen."""
    seat = current_attempt(request)
    attempt = seat or _proven_attempt(request)
    if attempt is None:
        return _error("no_seat", "Sign in again first.", 401)
    ip = client_ip(request)
    if not attempt.exam.network_allowed(ip):
        return _error("network", "Exam requests must come from the college lab network.", 403)
    key = f"recover:{attempt.pk}"
    if rate_exceeded(key, settings.RECOVERY_RATE_PER_ATTEMPT):
        return _error("rate_limited", "Too many attempts. Wait a few minutes and ask your invigilator.", 429)
    rate_hit(key, settings.RECOVERY_RATE_PER_ATTEMPT)
    data = _json_body(request)
    try:
        services.redeem_recovery_code(attempt, str(data.get("code", ""))[:64], ip=ip)
    except ExamError as exc:
        return _error(exc.code, exc.message, 400)
    attempt.refresh_from_db()
    # Back to the exam on this browser only if it is the one that held the seat
    # (same session token); otherwise the student continues on that PC or signs in again.
    token = (request.session.get(SEAT_TOKENS) or {}).get(str(attempt.exam_id))
    if seat is None and token and hmac.compare_digest(attempt.session_token_hash, services.hash_token(token)):
        request.session[SEAT] = {"attempt": attempt.pk, "token": token}
        seat = attempt
    if seat is not None:
        return JsonResponse({"ok": True, "next": "/exam/write/", "state": state_payload(attempt)})
    return JsonResponse(
        {"ok": True, "message": "Your exam is reopened. Continue on the PC where you were writing, or ask your invigilator to allow a move to this PC and sign in again."}
    )


def _proven_attempt(request) -> Attempt | None:
    """The attempt this browser proved credentials for (set by signin_api only)."""
    attempt_id = request.session.get(RESULT)
    if not attempt_id:
        return None
    return Attempt.objects.select_related("exam__college", "student").filter(pk=attempt_id).first()


def done_page(request):
    attempt = current_attempt(request)
    if attempt is not None and not attempt.is_final:
        services.enforce_deadline(attempt)
        if not attempt.is_final:
            return redirect("exam_write")
    again = False
    if attempt is None:
        attempt = _proven_attempt(request)
        again = attempt is not None
        if attempt is not None and not attempt.is_final:
            services.enforce_deadline(attempt)
            if not attempt.is_final:
                return redirect("exam_locked" if attempt.status == Attempt.Status.LOCKED else "exam_signin")
    elif request.session.get(RESULT) == attempt.pk:
        again = True
    if attempt is None:
        return redirect("exam_signin")
    visible = services.results_visible(attempt.exam)
    can_recover = attempt.submit_reason == Attempt.SubmitReason.VIOLATIONS and not services.recovery_block_reason(attempt)
    return render(request, "exams/done.html", {
        "attempt": attempt, "results_visible": visible, "again": again, "can_recover": can_recover,
        "answered": attempt.items.filter(selected__isnull=False).count(), "receipt": services.receipt_code(attempt),
    })


def locked_page(request):
    """A locked attempt, seen from a browser that is not holding the seat."""
    attempt = _proven_attempt(request)
    if attempt is None:
        return redirect("exam_signin")
    if services.enforce_deadline(attempt):
        return redirect("exam_done")
    locked = attempt.status == Attempt.Status.LOCKED
    can_recover = locked and not services.recovery_block_reason(attempt)
    return render(request, "exams/locked.html", {"attempt": attempt, "locked": locked, "can_recover": can_recover})


def _result_items(attempt):
    items = []
    for item in attempt.items.select_related("question", "selected"):
        options = {o.id: o for o in Option.objects.filter(id__in=item.option_order)}
        items.append(
            {
                "position": item.position,
                "text": item.question.text,
                "options": [
                    {"text": options[oid].text, "correct": options[oid].is_correct, "chosen": oid == item.selected_id}
                    for oid in item.option_order
                    if oid in options
                ],
                "is_correct": bool(item.selected and item.selected.is_correct),
            }
        )
    return items


def result_page(request):
    attempt_id = request.session.get(RESULT)
    seat = current_attempt(request)
    attempt = None
    if attempt_id:
        attempt = Attempt.objects.select_related("exam", "student").filter(pk=attempt_id).first()
    elif seat is not None and seat.is_final:
        attempt = seat
    if attempt is None or not attempt.is_final or not services.results_visible(attempt.exam):
        return redirect("exam_signin")
    return render(request, "exams/result.html", {"attempt": attempt, "items": _result_items(attempt), "now": timezone.now(), "again": bool(attempt_id)})


# ------------------------------------------------------------------ student dashboard
def _proven_student_id(request) -> int | None:
    """The student this browser proved credentials for (roll no + student ID + exam code)."""
    sid = request.session.get(STUDENT)
    return sid if isinstance(sid, int) else None


def _exam_card(attempt, now):
    """Status of the student's current exam, worded for the dashboard."""
    if attempt.is_final:
        return {"state": "completed", "label": "Completed"}
    if attempt.status == Attempt.Status.LOCKED:
        return {"state": "locked", "label": "Locked"}
    phase = services.attempt_phase(attempt, now)
    if phase == services.LIVE:
        return {"state": "available", "label": "In progress" if attempt.acknowledged else "Open now"}
    return {"state": "upcoming", "label": "Waiting room open" if phase == services.WAITING else "Starting"}


def student_home(request):
    """After sign-in: this exam, instructions, the student's own examination history and released results.

    Only reachable after the student proved their credentials on this browser; it only
    ever lists attempts of that one student.
    """
    sid = _proven_student_id(request)
    seat = current_attempt(request)
    attempt = seat or _proven_attempt(request)
    if sid is None or attempt is None or attempt.student_id != sid:
        return redirect("exam_signin")
    services.enforce_deadline(attempt)
    attempt.refresh_from_db()
    now = timezone.now()
    exam = attempt.exam
    history = []
    for past in (
        Attempt.objects.select_related("exam__subject").filter(student_id=sid, exam__college_id=exam.college_id)
        .exclude(pk=attempt.pk).order_by("-started_at")[:50]
    ):
        services.enforce_deadline(past)
        visible = past.is_final and services.results_visible(past.exam)
        history.append({"a": past, "visible": visible})
    card = _exam_card(attempt, now)
    return render(
        request,
        "exams/student_home.html",
        {
            "attempt": attempt,
            "exam": exam,
            "student": attempt.student,
            "card": card,
            "has_seat": seat is not None and not attempt.is_final,
            "starts_in": max(0, int((attempt.started_at - now).total_seconds())),
            "warning_in": max(0, int((attempt.started_at - now).total_seconds()) - settings.EXAM_WARNING_SECONDS),
            "results_visible": attempt.is_final and services.results_visible(exam),
            "answered": attempt.items.filter(selected__isnull=False).count(),
            "receipt": services.receipt_code(attempt),
            "triggers": services.violation_triggers(exam.college, exam),
            "rules": services.violation_rules(exam.college.violation_policy),
            "history": history,
        },
    )


def past_result(request, attempt_pk):
    """A released result from the student's own history. Anyone else's attempt is a 404."""
    sid = _proven_student_id(request)
    if sid is None:
        return redirect("exam_signin")
    attempt = Attempt.objects.select_related("exam", "student").filter(pk=attempt_pk, student_id=sid).first()
    if attempt is None or not attempt.is_final or not services.results_visible(attempt.exam):
        raise Http404
    return render(request, "exams/result.html", {"attempt": attempt, "items": _result_items(attempt), "now": timezone.now(), "again": False, "from_history": True})


# ------------------------------------------------------------------ mobile proctoring
def _proctor_config() -> dict:
    """What the exam page needs to know about proctoring; the thresholds stay authoritative here."""
    return {
        "fps": settings.PROCTOR_FPS,
        "heartbeat": settings.PROCTOR_HEARTBEAT_SECONDS,
        "snapshot": settings.PROCTOR_SNAPSHOT_SECONDS,
        "max_side": min(settings.PROCTOR_SNAPSHOT_MAX_SIDE, 320),
        "rules": {k: {"report_ms": v["report_ms"], "violation_ms": v["violation_ms"]} for k, v in settings.PROCTOR_RULES.items()},
    }


def _proctor_event(raw) -> dict | None:
    """One validated event, or None when anything about it is wrong."""
    if not isinstance(raw, dict):
        return None
    kind, seq = raw.get("kind"), raw.get("seq")
    if kind not in ProctorEvent.Kind.values or not isinstance(seq, int) or isinstance(seq, bool) or not 0 <= seq < 2**31:
        return None
    try:
        confidence = float(raw.get("confidence", 0) or 0)
        duration = int(raw.get("duration_ms", 0) or 0)
        age = int(raw.get("age_ms", 0) or 0)
    except (TypeError, ValueError, OverflowError):
        return None
    if not (0.0 <= confidence <= 1.0) or not 0 <= duration <= 6 * 3600 * 1000 or age < 0:
        return None
    detail = raw.get("detail", "")
    return {"kind": kind, "seq": seq, "confidence": round(confidence, 3), "duration_ms": duration, "age_ms": age,
            "detail": detail[:200] if isinstance(detail, str) else ""}


@require_POST
@exam_api
def api_proctor(request, attempt):
    """Camera heartbeat, consent, face check and proctoring events from a mobile exam's page."""
    if not attempt.exam.mobile_proctored:
        return _error("not_mobile", "This exam is not camera proctored.", 404)
    if attempt.is_final:
        return _error("final", "This exam has been submitted.", 409, state=state_payload(attempt))
    data = _json_body(request)
    raw_events = data.get("events", [])
    if not isinstance(raw_events, list):
        return _error("bad_request", "Bad request.")
    if len(raw_events) > settings.PROCTOR_MAX_EVENTS_PER_BATCH:
        return _error("too_many", f"At most {settings.PROCTOR_MAX_EVENTS_PER_BATCH} events per request.", 413)
    events = [_proctor_event(e) for e in raw_events]
    if any(e is None for e in events):
        return _error("bad_event", "Unknown or malformed proctoring event.")
    client_id = data.get("client", "")
    if events and (not isinstance(client_id, str) or not 8 <= len(client_id) <= 24 or not client_id.isalnum()):
        return _error("bad_request", "Bad request.")
    camera, tracking = data.get("camera"), data.get("tracking")
    if camera is not None and camera not in services.CAMERA_STATES:
        return _error("bad_request", "Unknown camera state.")
    if tracking is not None and tracking not in services.TRACKING_STATES:
        return _error("bad_request", "Unknown tracking state.")
    if not services.proctor_rate_ok(attempt, len(events)):
        return _error("rate_limited", "Too many proctoring events. Slow down.", 429, retry_after=30)
    result = services.proctor_report(
        attempt, camera=camera, tracking=tracking, consent=data.get("consent") is True, check=data.get("check") is True,
        events=events, client_id=client_id, ip=client_ip(request),
    )
    attempt.refresh_from_db()
    return JsonResponse({**state_payload(attempt), **result})


@require_POST
@exam_api
def api_snapshot(request, attempt):
    """One low-resolution JPEG from the front camera (multipart field "image")."""
    if not attempt.exam.mobile_proctored:
        return _error("not_mobile", "This exam is not camera proctored.", 404)
    if attempt.is_final:
        return _error("final", "This exam has been submitted.", 409)
    if not services.rate_take(f"snapshot:{attempt.pk}", 1, settings.PROCTOR_SNAPSHOT_RATE):
        return _error("rate_limited", "Too many snapshots.", 429, retry_after=30)
    upload = request.FILES.get("image")
    if upload is None or upload.size > settings.PROCTOR_SNAPSHOT_MAX_BYTES:
        return _error("too_large" if upload is not None else "bad_image", "Snapshots must be JPEG images of at most "
                      f"{settings.PROCTOR_SNAPSHOT_MAX_BYTES // 1024} KB.", 413 if upload is not None else 400)
    if (upload.content_type or "").split(";")[0].strip().lower() not in ("image/jpeg", "image/jpg"):
        return _error("bad_image", "Snapshots must be JPEG images.", 415)
    try:
        age = max(0, int(request.POST.get("age_ms", "0") or 0))
    except ValueError:
        age = 0
    try:
        snap = services.store_snapshot(
            attempt, upload.read(settings.PROCTOR_SNAPSHOT_MAX_BYTES + 1), reason=request.POST.get("reason", "periodic")[:16],
            kind=request.POST.get("kind", "")[:24], age_ms=age,
        )
    except services.SnapshotError as exc:
        return _error(exc.code, exc.message, {"too_large": 413, "bad_image": 415, "final": 409}.get(exc.code, 400))
    return JsonResponse({"ok": True, "id": snap.pk})
