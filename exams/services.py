"""Exam domain logic. Views stay thin; everything enforceable lives here."""
from __future__ import annotations

import hashlib
import hmac
import random
import secrets
from datetime import timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Count, OuterRef, Q, Subquery
from django.utils import timezone

from accounts.models import ViolationPolicy
from academics.models import Option, Student

from . import broadcast
from .models import (
    CODE_ALPHABET,
    Attempt,
    AttemptQuestion,
    Attendance,
    Exam,
    LabComputer,
    ProctorEvent,
    ProctorSnapshot,
    RecoveryCode,
    SeatOverride,
    SignInLog,
    StudentEvent,
    Violation,
)


class ExamError(Exception):
    """Raised with a short code and a message safe to show to the student."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


GENERIC_SIGNIN_ERROR = "We could not sign you in. Check the exam code, your roll number and your student ID (if your college gave you one)."
ELSEWHERE_MESSAGE = (
    "You are already signed in to this exam on another PC or browser. "
    "Ask your invigilator to allow a move to this PC, then sign in here again."
)
EXAM_TZ = ZoneInfo("Asia/Kolkata")


def opens_at_text(exam: Exam) -> str:
    return f"{timezone.localtime(exam.starts_at, EXAM_TZ):%d %b %Y, %I:%M %p} IST"


# ------------------------------------------------------------------ timeline
# T0 = exam.starts_at. Sign-in (and attendance) opens at T0 - EXAM_WAITING_ROOM_SECONDS;
# the mandatory warning screen opens at T0 - EXAM_WARNING_SECONDS; at T0 every
# attempt created before it starts at once (its started_at *is* T0). A late
# arrival starts when they sign in. Nobody sees a question before they have
# acknowledged the warning.
WAITING, WARNING, LIVE = "waiting", "warning", "live"


def signin_opens_at(exam: Exam):
    return exam.starts_at - timedelta(seconds=settings.EXAM_WAITING_ROOM_SECONDS)


def attempt_phase(attempt: Attempt, now=None) -> str:
    now = now or timezone.now()
    if now < attempt.started_at - timedelta(seconds=settings.EXAM_WARNING_SECONDS):
        return WAITING
    if now < attempt.started_at:
        return WARNING
    return LIVE


def is_writing(attempt: Attempt, now=None) -> bool:
    """Questions, answers and counted violations: only after T0 and after the warning was acknowledged."""
    return attempt.status == Attempt.Status.IN_PROGRESS and attempt.acknowledged and attempt_phase(attempt, now) == LIVE


def violation_rules(policy: str, *, final_warning: bool = False) -> list[str]:
    """What happens on each violation, worded for the student, from the college's actual policy."""
    if final_warning:
        return [
            "Final warning: your exam was recovered once. Any violation now submits your exam immediately.",
            "This final submit is absolute: it cannot be unlocked or recovered again.",
        ]
    if policy == ViolationPolicy.LOCK_LOCK_SUBMIT:
        return [
            "1st violation: your exam LOCKS and your invigilator is alerted.",
            "2nd violation: your exam LOCKS again and your invigilator is alerted.",
            "3rd violation: your exam is SUBMITTED automatically. This cannot be undone.",
        ]
    return [
        "1st violation: your exam LOCKS and your invigilator is alerted.",
        "2nd violation: your exam is SUBMITTED automatically. This cannot be undone.",
    ]


VIOLATION_TRIGGERS = [
    "Leaving full screen",
    "Switching tabs or windows (Alt+Tab, Windows key, clicking outside the exam)",
    "Opening developer tools",
    "Copying, cutting or pasting",
    "Printing or saving the page, PrintScreen",
    "A second monitor",
    "Reloading or closing the page",
    "Making the window small",
]


MOBILE_VIOLATION_TRIGGERS = [
    "Switching apps or tabs, opening notifications, or locking the phone",
    "Leaving full screen (where your phone supports it)",
    "Turning the camera off, covering it, or the camera stopping",
    "No face in the camera for 5 seconds",
    "Another face in the camera",
    "Looking away from the screen for 6 seconds (or repeatedly)",
    "Rotating the phone out of portrait",
    "Copying, cutting or pasting; repeated long-press or text selection",
    "Reloading or closing the page",
]


def violation_triggers(college, exam: Exam | None = None) -> list[str]:
    if exam is not None and exam.mobile_proctored:
        return list(MOBILE_VIOLATION_TRIGGERS)
    items = list(VIOLATION_TRIGGERS)
    attestation = exam.requires_attestation if exam is not None else college.requires_attestation
    if attestation:
        items.append("This PC failing the lab-PC check (AxonDesk)")
    return items


# ------------------------------------------------------------------ student activity
def log_event(attempt: Attempt | None, kind: str, *, exam: Exam | None = None, student=None, subkind: str = "",
              detail: str = "", actor=None, ip: str | None = None, at=None) -> StudentEvent:
    exam = exam or attempt.exam
    student = student or attempt.student
    return StudentEvent.objects.create(
        college_id=exam.college_id, exam=exam, student=student, attempt=attempt, kind=kind, subkind=(subkind or "")[:32],
        detail=(detail or "")[:300], actor=actor if getattr(actor, "pk", None) else None, ip=ip, created_at=at or timezone.now(),
    )


REFUSAL_TEXT = {
    "bad_student_id": "wrong student ID",
    "device_unauthorised": "PC not authorised for exams",
    "elsewhere": "already signed in on another PC or browser",
    "submitted": "already submitted",
    "ended": "exam closed",
    "not_open": "exam not open yet",
}


def log_refusal(exam: Exam, student, ip: str | None, reason: str) -> None:
    """A refused sign-in: shown on the monitor (SignInLog) and in the student activity log."""
    SignInLog.objects.create(exam=exam, student=student, ip=ip, reason=reason[:64])
    if student is not None:
        text = REFUSAL_TEXT.get(reason) or ("lab PC not verified" if reason.startswith("device_unverified") else reason)
        log_event(None, StudentEvent.Kind.SIGNIN_REFUSED, exam=exam, student=student, subkind=reason, detail=text, ip=ip)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def new_session_token() -> str:
    return secrets.token_urlsafe(32)


def normalise_code(code: str) -> str:
    return "".join((code or "").split()).upper()[:16]


# ------------------------------------------------------------------ publishing
def publish_exam(exam: Exam) -> Exam:
    from .models import generate_exam_code

    if exam.status != Exam.Status.DRAFT:
        raise ExamError("not_draft", "Only a draft exam can be published.")
    pool = exam.question_pool().count()
    if exam.num_questions < 1:
        raise ExamError("bad_count", "The exam needs at least one question.")
    if pool < exam.num_questions:
        raise ExamError("pool_small", f"Only {pool} questions match the selected topics; the exam needs {exam.num_questions}.")
    if not exam.classes.exists():
        raise ExamError("no_classes", "Choose at least one class.")
    if exam.ends_at <= exam.starts_at:
        raise ExamError("bad_window", "The exam window must end after it starts.")
    exam.code = generate_exam_code()
    exam.status = Exam.Status.PUBLISHED
    exam.save(update_fields=["code", "status"])
    return exam


# ------------------------------------------------------------------ randomisation
def draw_questions(exam: Exam, seed: int) -> list[tuple[int, list[int]]]:
    """Deterministic for a given (pool, seed): question ids in order + option order for each."""
    rng = random.Random(seed)
    pool_ids = sorted(exam.question_pool().values_list("id", flat=True))
    if len(pool_ids) < exam.num_questions:
        raise ExamError("pool_small", "This exam does not have enough questions. Tell your invigilator.")
    chosen = rng.sample(pool_ids, exam.num_questions)
    options: dict[int, list[int]] = {}
    for qid, oid in Option.objects.filter(question_id__in=chosen).order_by("question_id", "id").values_list("question_id", "id"):
        options.setdefault(qid, []).append(oid)
    drawn = []
    for qid in chosen:
        order = list(options.get(qid, []))
        rng.shuffle(order)
        drawn.append((qid, order))
    return drawn


def create_attempt(exam: Exam, student: Student, *, token_hash: str, ip: str | None) -> Attempt:
    seed = secrets.randbits(62)
    # Signed in before T0: the clock starts at T0, the same moment for everyone waiting.
    started = max(timezone.now(), exam.starts_at)
    attempt = Attempt(exam=exam, student=student, seed=seed, started_at=started, session_token_hash=token_hash, signin_ip=ip)
    attempt.deadline = attempt.compute_deadline()
    drawn = draw_questions(exam, seed)
    attempt.total = len(drawn)
    attempt.save()
    AttemptQuestion.objects.bulk_create(
        AttemptQuestion(attempt=attempt, position=i + 1, question_id=qid, option_order=order)
        for i, (qid, order) in enumerate(drawn)
    )
    return attempt


# ------------------------------------------------------------------ sign-in
def resolve_signin(*, code: str, roll_no: str, student_id: str, ip: str | None) -> tuple[Exam, Student]:
    code = normalise_code(code)
    roll_no = (roll_no or "").strip()[:40]
    exam = Exam.objects.select_related("college").filter(code=code).first() if code else None
    if exam is None or exam.status == Exam.Status.DRAFT:
        raise ExamError("invalid", GENERIC_SIGNIN_ERROR)
    if not exam.network_allowed(ip):
        raise ExamError("network", "This exam can only be taken from the college lab network.")
    student = (
        Student.objects.filter(college=exam.college, roll_no__iexact=roll_no, is_active=True, class_group__in=exam.classes.all())
        .first()
        if roll_no
        else None
    )
    if student is None:
        raise ExamError("invalid", GENERIC_SIGNIN_ERROR)
    if student.student_id:
        given = (student_id or "").strip().upper().encode()
        if not hmac.compare_digest(given, student.student_id.strip().upper().encode()):
            log_refusal(exam, student, ip, "bad_student_id")
            raise ExamError("invalid", GENERIC_SIGNIN_ERROR)
    return exam, student


def check_exam_window(exam: Exam, attempt: Attempt | None):
    """New attempts need an open exam; an existing attempt may resume until it is final."""
    now = timezone.now()
    if attempt is not None:
        return
    if exam.status != Exam.Status.PUBLISHED or now >= exam.ends_at:
        raise ExamError("ended", "This exam has closed.")
    if now < signin_opens_at(exam):
        minutes = settings.EXAM_WAITING_ROOM_SECONDS // 60
        raise ExamError("not_open", f"This exam opens at {opens_at_text(exam)}. Sign-in opens {minutes} minutes before the start.")


def signin_state(exam: Exam, student: Student, token: str | None) -> tuple[str, Attempt | None]:
    """What a student with *proven* credentials should see next.

    Returns ("submitted" | "locked" | "admit", attempt) or raises ExamError for
    not_open / ended / elsewhere. Callers must only use this after
    resolve_signin() succeeded: every state here is specific to the student.
    """
    attempt = exam.attempts.select_related("exam").filter(student=student).first()
    if attempt is not None:
        enforce_deadline(attempt)
        attempt.refresh_from_db()
        if attempt.is_final:
            return "submitted", attempt
    else:
        check_exam_window(exam, None)
        return "admit", None
    if token and hmac.compare_digest(attempt.session_token_hash, hash_token(token)):
        return "admit", attempt  # same browser: resume (the exam page shows a lock itself)
    override = override_for(exam, student)
    if override is not None and override.allow_move:
        return "admit", attempt
    if attempt.status == Attempt.Status.LOCKED:
        return "locked", attempt
    raise ExamError("elsewhere", ELSEWHERE_MESSAGE)


def override_for(exam: Exam, student: Student) -> SeatOverride | None:
    return SeatOverride.objects.filter(exam=exam, student=student).first()


def admit(exam: Exam, student: Student, *, token: str, ip: str | None, device: dict | None, device_label: str = "") -> tuple[Attempt, str]:
    """Create or resume the student's single attempt for this session. Returns (attempt, kind)."""
    token_hash = hash_token(token)
    with transaction.atomic():
        attempt = Attempt.objects.select_for_update().filter(exam=exam, student=student).first()
        if attempt is not None:
            enforce_deadline(attempt)
        check_exam_window(exam, attempt)
        override = override_for(exam, student)
        if attempt is None:
            try:
                with transaction.atomic():
                    attempt = create_attempt(exam, student, token_hash=token_hash, ip=ip)
            except IntegrityError as exc:
                # Two browsers raced to start the same student's attempt; the other one won.
                raise ExamError("elsewhere", ELSEWHERE_MESSAGE) from exc
            kind = Attendance.Kind.START
        elif attempt.is_final:
            raise ExamError("submitted", "You have already submitted this exam.")
        elif hmac.compare_digest(attempt.session_token_hash, token_hash):
            kind = Attendance.Kind.RESUME
        elif override is not None and override.allow_move:
            attempt.session_token_hash = token_hash
            attempt.page_loads = 0
            override.allow_move = False
            override.save(update_fields=["allow_move"])
            kind = Attendance.Kind.MOVE
        else:
            raise ExamError("elsewhere", ELSEWHERE_MESSAGE)
        attempt.signin_ip = ip
        if device:
            attempt.pc_host = device.get("host", "")
            attempt.pc_device_id = device.get("sub", "")
            attempt.device_verified = True
            attempt.last_attested_at = timezone.now()
        elif kind == Attendance.Kind.MOVE:
            attempt.pc_host, attempt.pc_device_id, attempt.device_verified = "", "", False
        if not device and exam.mobile_proctored and device_label:
            attempt.pc_host = device_label[:255]  # not verified: the browser's own description of itself
            if kind == Attendance.Kind.MOVE:
                attempt.camera_state, attempt.camera_on_at = "", None  # the new phone must show its camera again
        attempt.save()
        Attendance.objects.create(
            attempt=attempt, kind=kind, ip=ip, pc_host=attempt.pc_host if device else "", pc_device_id=attempt.pc_device_id if device else ""
        )
        SignInLog.objects.create(exam=exam, student=student, ip=ip, accepted=True, reason=kind)
        where = f" on {attempt.pc_host}" if device and attempt.pc_host else ""
        if exam.mobile_proctored:
            where = f" on a phone ({attempt.pc_host})" if attempt.pc_host else " on a phone"
        if not device and exam.requires_attestation and override is not None and override.allow_unverified:
            where = " (lab-PC verification waived by the invigilator)"
        late = " (late arrival: the exam had started)" if kind == Attendance.Kind.START and timezone.now() > exam.starts_at else ""
        log_event(attempt, StudentEvent.Kind.SIGNIN, subkind=kind, detail=f"{Attendance.Kind(kind).label}{where}{late}", ip=ip)
        if attempt_phase(attempt) == WAITING and not attempt.events.filter(kind=StudentEvent.Kind.WAITING_ROOM).exists():
            log_event(attempt, StudentEvent.Kind.WAITING_ROOM, detail="waiting for the start", ip=ip)
    broadcast.attempt_changed(attempt)
    return attempt, kind


def record_attestation(attempt: Attempt, device: dict) -> None:
    Attempt.objects.filter(pk=attempt.pk).update(
        pc_host=device.get("host", ""), pc_device_id=device.get("sub", ""), device_verified=True, last_attested_at=timezone.now()
    )
    attempt.refresh_from_db()


# ------------------------------------------------------------------ lifecycle
def grade(attempt: Attempt) -> int:
    return attempt.items.filter(selected__is_correct=True).count()


SUBMIT_EVENT = {
    Attempt.SubmitReason.VIOLATIONS: StudentEvent.Kind.AUTO_SUBMIT,
    Attempt.SubmitReason.FINAL_WARNING: StudentEvent.Kind.FINAL_SUBMIT,
}


def finalize(attempt: Attempt, reason: str, *, actor=None) -> Attempt:
    """Final submit + grading. Idempotent. Only a recovery code (once, for violations) can reopen it."""
    with transaction.atomic():
        locked = Attempt.objects.select_for_update().select_related("exam", "student").get(pk=attempt.pk)
        if locked.is_final:
            attempt.refresh_from_db()
            return attempt
        locked.status = Attempt.Status.SUBMITTED
        locked.submitted_at = timezone.now()
        locked.submit_reason = reason
        locked.score = grade(locked)
        locked.save(update_fields=["status", "submitted_at", "submit_reason", "score"])
        left = max(0, int((locked.deadline - locked.submitted_at).total_seconds()))
        log_event(
            locked, SUBMIT_EVENT.get(reason, StudentEvent.Kind.SUBMITTED), subkind=reason,
            detail=f"{locked.get_submit_reason_display()}; {left // 60} min {left % 60} s were left", actor=actor,
        )
    attempt.refresh_from_db()
    broadcast.attempt_changed(attempt)
    return attempt


def enforce_deadline(attempt: Attempt, now=None) -> bool:
    """Lazy server-side close. Returns True if the attempt is (now) final."""
    if attempt.is_final:
        return True
    now = now or timezone.now()
    if attempt.exam.status == Exam.Status.CLOSED:
        finalize(attempt, Attempt.SubmitReason.EXAM_CLOSED)
        return True
    if now >= attempt.deadline:
        finalize(attempt, Attempt.SubmitReason.TIME_UP)
        return True
    return False


def sweep_expired(now=None) -> int:
    """Submit every attempt whose time is up (run by the scheduler every few seconds)."""
    now = now or timezone.now()
    count = 0
    for attempt in Attempt.objects.select_related("exam").filter(
        status__in=[Attempt.Status.IN_PROGRESS, Attempt.Status.LOCKED], deadline__lte=now
    ):
        finalize(attempt, Attempt.SubmitReason.TIME_UP)
        count += 1
    # An exam is closed once its window ended and nobody is still writing.
    for exam in Exam.objects.filter(status=Exam.Status.PUBLISHED, ends_at__lte=now):
        if not exam.attempts.exclude(status=Attempt.Status.SUBMITTED).exists():
            Exam.objects.filter(pk=exam.pk).update(status=Exam.Status.CLOSED)
    return count


def close_exam(exam: Exam) -> int:
    exam.status = Exam.Status.CLOSED
    if exam.ends_at > timezone.now():
        exam.ends_at = timezone.now()
    exam.save(update_fields=["status", "ends_at"])
    count = 0
    for attempt in exam.attempts.exclude(status=Attempt.Status.SUBMITTED):
        finalize(attempt, Attempt.SubmitReason.EXAM_CLOSED)
        count += 1
    return count


# ------------------------------------------------------------------ answers
def save_answer(attempt: Attempt, position: int, choice: int | None) -> AttemptQuestion:
    if enforce_deadline(attempt):
        raise ExamError("final", "This exam has been submitted.")
    now = timezone.now()
    with transaction.atomic():
        # Re-read under the row lock: a submit, lock or time-up committed by a
        # parallel request after this request loaded the attempt must win.
        current = Attempt.objects.select_for_update().select_related("exam").get(pk=attempt.pk)
        if current.is_final or timezone.now() >= current.deadline or current.exam.status == Exam.Status.CLOSED:
            final = True
        else:
            final = False
            if current.status == Attempt.Status.LOCKED:
                raise ExamError("locked", "Your exam is locked. Ask your invigilator.")
            if not is_writing(current, now):
                raise ExamError("not_started", "Your exam has not started yet.")
            item = current.items.filter(position=position).first()
            if item is None:
                raise ExamError("bad_position", "No such question.")
            if choice is None:
                item.selected = None
                item.answered_at = None
            else:
                if not isinstance(choice, int) or not 0 <= choice < len(item.option_order):
                    raise ExamError("bad_choice", "No such option.")
                item.selected_id = item.option_order[choice]
                item.answered_at = timezone.now()
            item.save(update_fields=["selected", "answered_at"])
    if final:
        enforce_deadline(current)
        raise ExamError("final", "This exam has been submitted.")
    broadcast.attempt_changed(attempt)
    return item


def question_payload(attempt: Attempt, position: int) -> dict:
    """What the browser may see of one question: text and option texts, never correctness."""
    item = attempt.items.select_related("question").filter(position=position).first()
    if item is None:
        raise ExamError("bad_position", "No such question.")
    texts = dict(Option.objects.filter(id__in=item.option_order).values_list("id", "text"))
    selected = item.option_order.index(item.selected_id) if item.selected_id in item.option_order else None
    return {
        "position": item.position,
        "total": attempt.total,
        "text": item.question.text,
        "options": [texts.get(oid, "") for oid in item.option_order],
        "selected": selected,
        "marked": item.marked_for_review,
        "marks": attempt.exam.marks_per_question,
    }


def results_releasable(exam: Exam) -> bool:
    """Correct answers may only go out once nobody can still be writing this exam."""
    if exam.status == Exam.Status.DRAFT:
        return False
    if exam.status != Exam.Status.CLOSED and timezone.now() < exam.ends_at:
        return False
    return not exam.attempts.exclude(status=Attempt.Status.SUBMITTED).exists()


def results_visible(exam: Exam) -> bool:
    return exam.results_published and results_releasable(exam)


def touch(attempt: Attempt) -> None:
    """Record that this attempt's browser is still talking to us (monitor liveness)."""
    now = timezone.now()
    if attempt.last_seen_at is None or now - attempt.last_seen_at >= timedelta(seconds=5):
        Attempt.objects.filter(pk=attempt.pk).update(last_seen_at=now)
        attempt.last_seen_at = now


def answered_positions(attempt: Attempt) -> list[int]:
    return list(attempt.items.filter(selected__isnull=False).values_list("position", flat=True))


def marked_positions(attempt: Attempt) -> list[int]:
    return list(attempt.items.filter(marked_for_review=True).values_list("position", flat=True))


def set_review_mark(attempt: Attempt, position: int, marked: bool) -> AttemptQuestion:
    """Flag (or unflag) a question for review. Same guards as an answer: only while writing."""
    if enforce_deadline(attempt):
        raise ExamError("final", "This exam has been submitted.")
    with transaction.atomic():
        current = Attempt.objects.select_for_update().select_related("exam").get(pk=attempt.pk)
        if current.is_final or timezone.now() >= current.deadline or current.exam.status == Exam.Status.CLOSED:
            raise ExamError("final", "This exam has been submitted.")
        if current.status == Attempt.Status.LOCKED:
            raise ExamError("locked", "Your exam is locked. Ask your invigilator.")
        if not is_writing(current):
            raise ExamError("not_started", "Your exam has not started yet.")
        item = current.items.filter(position=position).first()
        if item is None:
            raise ExamError("bad_position", "No such question.")
        item.marked_for_review = bool(marked)
        item.save(update_fields=["marked_for_review"])
    return item


def receipt_code(attempt: Attempt) -> str:
    """A short, unforgeable submission receipt: shown to the student and on the faculty attempt page."""
    if not attempt.submitted_at:
        return ""
    key = settings.SECRET_KEY.encode("utf-8")
    msg = f"examdesk-receipt:{attempt.pk}:{attempt.submitted_at.isoformat()}".encode("utf-8")
    digest = hmac.new(key, msg, hashlib.sha256).digest()
    letters = "".join(CODE_ALPHABET[b % len(CODE_ALPHABET)] for b in digest[:10])
    return f"{letters[:5]}-{letters[5:]}"


# ------------------------------------------------------------------ lab-PC registry
DEVICE_UNAUTHORISED_MESSAGE = (
    "This PC ({host}) is not on your college's list of authorised examination computers. "
    "Move to an authorised lab PC, or ask your invigilator."
)


def note_lab_pc(college, device: dict) -> LabComputer | None:
    """Record a PC that just passed AxonDesk attestation (first/last seen, hostname)."""
    device_id = str(device.get("sub") or "")[:64]
    if not device_id:
        return None
    now = timezone.now()
    host = str(device.get("host") or "")[:255]
    pc, created = LabComputer.objects.get_or_create(
        college=college, device_id=device_id, defaults={"hostname": host, "first_seen_at": now, "last_seen_at": now, "seen_count": 1}
    )
    if not created:
        LabComputer.objects.filter(pk=pc.pk).update(hostname=host or pc.hostname, last_seen_at=now, seen_count=pc.seen_count + 1)
        pc.refresh_from_db()
    return pc


def lab_pc_refusal(college, pc: LabComputer | None) -> str:
    """"" when this attested PC may sit an exam, else the student-facing reason."""
    if not college.require_authorised_pcs:
        return ""
    if pc is not None and pc.is_authorised:
        return ""
    host = (pc.hostname if pc else "") or "unknown PC"
    return DEVICE_UNAUTHORISED_MESSAGE.format(host=host)


# ------------------------------------------------------------------ violations
def violation_limit(policy: str) -> int:
    return 3 if policy == ViolationPolicy.LOCK_LOCK_SUBMIT else 2


def record_violation(attempt: Attempt, kind: str, detail: str = "") -> Violation | None:
    """Apply the college policy. The browser only reports; the decision is here."""
    if kind not in Violation.Kind.values:
        kind = Violation.Kind.WINDOW_BLUR if kind == "blur" else None
        if kind is None:
            raise ExamError("bad_kind", "Unknown event.")
    detail = (detail or "")[:300]
    now = timezone.now()
    submitted = False
    with transaction.atomic():
        locked = Attempt.objects.select_for_update().select_related("exam__college", "student").get(pk=attempt.pk)
        if locked.is_final:
            return None
        last = locked.violations.filter(counted=True).order_by("-created_at").first()
        if locked.status == Attempt.Status.IN_PROGRESS and not is_writing(locked, now):
            # Waiting room, warning screen, or not yet acknowledged: recorded, never counted.
            violation = Violation.objects.create(attempt=locked, kind=kind, detail=detail, counted=False, action=Violation.Action.PRE_EXAM, created_at=now)
        elif last is not None and now - last.created_at < timedelta(seconds=settings.VIOLATION_DEDUPE_SECONDS):
            violation = Violation.objects.create(attempt=locked, kind=kind, detail=detail, counted=False, action=Violation.Action.DUPLICATE, created_at=now)
        elif locked.status == Attempt.Status.LOCKED:
            # Already locked: the invigilator sees it before deciding to unlock.
            violation = Violation.objects.create(attempt=locked, kind=kind, detail=detail, counted=False, action=Violation.Action.WHILE_LOCKED, created_at=now)
        else:
            locked.violation_count += 1
            if locked.recovered:
                # Final warning after a recovery: the next violation is an absolute final submit.
                action = Violation.Action.SUBMITTED
                submitted = True
            elif locked.violation_count >= violation_limit(locked.exam.college.violation_policy):
                action = Violation.Action.SUBMITTED
                submitted = True
            else:
                action = Violation.Action.LOCKED
                locked.status = Attempt.Status.LOCKED
            locked.save(update_fields=["violation_count", "status"])
            violation = Violation.objects.create(attempt=locked, kind=kind, detail=detail, counted=True, action=action, created_at=now)
        log_event(
            locked, StudentEvent.Kind.VIOLATION, subkind=kind,
            detail=f"{violation.get_kind_display()}{': ' + detail if detail else ''} - {violation.get_action_display()}", at=now,
        )
        if violation.action == Violation.Action.LOCKED:
            log_event(locked, StudentEvent.Kind.LOCKED, subkind=kind, detail=f"violation {locked.violation_count}: {violation.get_kind_display()}", at=now)
        final_warning = locked.recovered
    if submitted:
        finalize(attempt, Attempt.SubmitReason.FINAL_WARNING if final_warning else Attempt.SubmitReason.VIOLATIONS)
    attempt.refresh_from_db()
    broadcast.attempt_changed(attempt)
    if violation.action in (Violation.Action.LOCKED, Violation.Action.SUBMITTED):
        broadcast.alert(
            attempt,
            f"{attempt.student.roll_no} {attempt.student.name}: {violation.get_kind_display()} - "
            + ("exam locked" if violation.action == Violation.Action.LOCKED else "final submit"),
        )
    return violation


def enforce_attestation(attempt: Attempt, now=None) -> Violation | None:
    """Server-side check that the browser keeps attesting; a silent client counts as unverified."""
    if attempt.is_final or attempt.status != Attempt.Status.IN_PROGRESS or not attempt.exam.requires_attestation:
        return None
    if attempt_phase(attempt, now) != LIVE:
        return None
    override = override_for(attempt.exam, attempt.student)
    if override is not None and override.allow_unverified:
        return None
    now = now or timezone.now()
    last = attempt.last_attested_at or attempt.started_at
    if now - last <= timedelta(seconds=settings.ATTESTATION_STALE_SECONDS):
        return None
    # Restart the window so one silence counts once.
    Attempt.objects.filter(pk=attempt.pk).update(last_attested_at=now)
    attempt.last_attested_at = now
    return record_violation(attempt, Violation.Kind.DEVICE_UNVERIFIED, "no attestation received")


# ------------------------------------------------------------------ faculty actions
def unlock(attempt: Attempt, actor=None) -> Attempt:
    with transaction.atomic():
        locked = Attempt.objects.select_for_update().select_related("exam", "student").get(pk=attempt.pk)
        if locked.status != Attempt.Status.LOCKED:
            raise ExamError("not_locked", "This attempt is not locked.")
        locked.status = Attempt.Status.IN_PROGRESS
        locked.save(update_fields=["status"])
        who = getattr(actor, "username", "") or "an invigilator"
        log_event(locked, StudentEvent.Kind.UNLOCKED, detail=f"unlocked by {who}", actor=actor)
    attempt.refresh_from_db()
    broadcast.attempt_changed(attempt)
    return attempt


def extend_time(attempt: Attempt, minutes: int) -> Attempt:
    if not 1 <= minutes <= 180:
        raise ExamError("bad_minutes", "Extend by 1 to 180 minutes.")
    with transaction.atomic():
        locked = Attempt.objects.select_for_update().select_related("exam").get(pk=attempt.pk)
        if locked.is_final:
            raise ExamError("final", "This attempt is already submitted.")
        locked.extra_seconds += minutes * 60
        locked.deadline = locked.compute_deadline()
        locked.save(update_fields=["extra_seconds", "deadline"])
    attempt.refresh_from_db()
    broadcast.attempt_changed(attempt)
    return attempt


def set_override(exam: Exam, student: Student, **flags) -> SeatOverride:
    override, _ = SeatOverride.objects.get_or_create(exam=exam, student=student)
    for key, value in flags.items():
        setattr(override, key, value)
    override.save()
    return override


# ------------------------------------------------------------------ warning acknowledgement
def acknowledge_warning(attempt: Attempt, ip: str | None = None) -> Attempt:
    """The student ticked "I have read and understood" (the final warning after a recovery)."""
    now = timezone.now()
    logged = False
    with transaction.atomic():
        locked = Attempt.objects.select_for_update().select_related("exam", "student").get(pk=attempt.pk)
        if locked.is_final:
            raise ExamError("final", "This exam has been submitted.")
        if locked.status == Attempt.Status.LOCKED:
            raise ExamError("locked", "Your exam is locked. Ask your invigilator.")
        if attempt_phase(locked, now) == WAITING:
            raise ExamError("too_early", "The warning opens 1 minute before the start.")
        if locked.exam.mobile_proctored and not camera_ready(locked, now):
            # Without camera permission (and the consent notice) a mobile exam cannot start.
            raise ExamError("camera_required", "Turn on your front camera and complete the camera check first.")
        clock = int((now - locked.started_at).total_seconds())
        if locked.recovered:
            if locked.final_warning_ack_at is None:
                locked.final_warning_ack_at = now
                locked.save(update_fields=["final_warning_ack_at"])
                log_event(locked, StudentEvent.Kind.FINAL_WARNING_ACK, detail="any violation now submits the exam", ip=ip, at=now)
                logged = True
        elif locked.warning_ack_at is None:
            locked.warning_ack_at = now
            locked.warning_ack_late = clock > 0
            locked.save(update_fields=["warning_ack_at", "warning_ack_late"])
            if locked.warning_ack_late:
                log_event(locked, StudentEvent.Kind.WARNING_ACK_LATE, detail=f"{clock} s after their clock started", ip=ip, at=now)
            else:
                log_event(locked, StudentEvent.Kind.WARNING_ACK, detail=f"{-clock} s before the start", ip=ip, at=now)
            logged = True
    attempt.refresh_from_db()
    if logged:
        broadcast.attempt_changed(attempt)
    return attempt


# ------------------------------------------------------------------ recovery codes
# Faculty may reopen ONE attempt that was locked, or auto-submitted for violations,
# with a short one-time code. After a recovery the attempt is on final warning:
# the next counted violation is an absolute final submit (no unlock, no second code).
RECOVERY_INVALID = "That code is not valid or has expired. Check it with your invigilator."
RECOVERY_EXHAUSTED = "Too many wrong codes: this code no longer works. Ask your invigilator for a new one."


def _recovery_hash(attempt_id: int, code: str) -> str:
    key = settings.SECRET_KEY.encode("utf-8")
    return hmac.new(key, f"examdesk-recovery:{attempt_id}:{code}".encode("utf-8"), hashlib.sha256).hexdigest()


def normalise_recovery_code(text: str) -> str:
    return "".join(ch for ch in str(text or "").upper() if ch.isalnum())[:32]


def _resume_plan(attempt: Attempt, now) -> tuple[int, object]:
    """(paused_seconds, deadline) if the attempt were reopened now.

    An auto-submitted attempt gets back the time it had left at submission
    (the gap since the submit is added to its clock), capped by the exam end.
    A locked attempt's clock kept running, as it does for any lock.
    """
    paused = attempt.paused_seconds
    if attempt.status == Attempt.Status.SUBMITTED and attempt.submitted_at:
        paused += max(0, int((now - attempt.submitted_at).total_seconds()))
    own = attempt.started_at + timedelta(minutes=attempt.exam.duration_minutes, seconds=paused)
    deadline = min(own, attempt.exam.ends_at) + timedelta(seconds=attempt.extra_seconds)
    return paused, deadline


def recovery_block_reason(attempt: Attempt | None, now=None) -> str:
    """Why a recovery code cannot be issued / used for this attempt ("" when it can)."""
    if attempt is None:
        return "The student has not signed in."
    now = now or timezone.now()
    if attempt.recovered:
        if attempt.is_final:
            return "Final submit after a recovery is absolute: it cannot be reopened."
        return "Already recovered once: the student is on final warning."
    exam = attempt.exam
    if exam.status == Exam.Status.CLOSED or exam.results_published:
        return "The exam is closed."
    if attempt.status == Attempt.Status.LOCKED:
        return ""
    if attempt.status == Attempt.Status.SUBMITTED and attempt.submit_reason == Attempt.SubmitReason.VIOLATIONS:
        _, deadline = _resume_plan(attempt, now)
        if deadline - now < timedelta(seconds=30):
            return "No exam time is left to resume."
        return ""
    return "Only a locked attempt, or one auto-submitted for violations, can be recovered."


def active_recovery_code(attempt: Attempt, now=None) -> RecoveryCode | None:
    now = now or timezone.now()
    return attempt.recovery_codes.filter(used_at__isnull=True, invalidated_at__isnull=True, expires_at__gt=now).first()


def issue_recovery_code(attempt: Attempt, *, actor, reason: str) -> tuple[str, RecoveryCode]:
    """Create a one-time code for this attempt. Returns the plain code (shown once) and the record."""
    reason = " ".join((reason or "").split())
    if len(reason) < 3:
        raise ExamError("reason_required", "Enter the reason for the recovery.")
    enforce_deadline(attempt)
    now = timezone.now()
    with transaction.atomic():
        locked = Attempt.objects.select_for_update().select_related("exam").get(pk=attempt.pk)
        block = recovery_block_reason(locked, now)
        if block:
            raise ExamError("not_recoverable", block)
        # One live code per attempt: a new code replaces any earlier unused one.
        locked.recovery_codes.filter(used_at__isnull=True, invalidated_at__isnull=True).update(invalidated_at=now)
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(settings.RECOVERY_CODE_LENGTH))
        record = RecoveryCode.objects.create(
            attempt=locked, code_hash=_recovery_hash(locked.pk, code), issued_by=actor, reason=reason[:500],
            created_at=now, expires_at=now + timedelta(seconds=settings.RECOVERY_CODE_TTL_SECONDS),
        )
    broadcast.attempt_changed(attempt)
    return code, record


def redeem_recovery_code(attempt: Attempt, code: str, *, ip: str | None = None) -> Attempt:
    """Check a student's code (constant-time) and reopen the attempt. Raises ExamError when refused."""
    code = normalise_recovery_code(code)
    now = timezone.now()
    outcome = "invalid"
    with transaction.atomic():
        locked = Attempt.objects.select_for_update().select_related("exam", "student").get(pk=attempt.pk)
        record = locked.recovery_codes.select_for_update().filter(
            used_at__isnull=True, invalidated_at__isnull=True, expires_at__gt=now
        ).first()
        if record is not None and not recovery_block_reason(locked, now):
            if not hmac.compare_digest(_recovery_hash(locked.pk, code), record.code_hash):
                record.failed_tries += 1
                outcome = "wrong"
                if record.failed_tries >= settings.RECOVERY_CODE_MAX_TRIES:
                    record.invalidated_at = now
                    outcome = "exhausted"
                record.save(update_fields=["failed_tries", "invalidated_at"])
                log_event(
                    locked, StudentEvent.Kind.RECOVERY_FAILED, ip=ip, at=now,
                    detail=f"wrong code ({record.failed_tries} of {settings.RECOVERY_CODE_MAX_TRIES})"
                    + ("; code invalidated" if outcome == "exhausted" else ""),
                )
            else:
                was_submitted = locked.status == Attempt.Status.SUBMITTED
                record.used_at = now
                record.save(update_fields=["used_at"])
                paused, _ = _resume_plan(locked, now)
                locked.paused_seconds = paused
                locked.status = Attempt.Status.IN_PROGRESS
                locked.submitted_at = None
                locked.submit_reason = ""
                locked.score = None
                locked.recovered = True
                locked.recovered_at = now
                locked.recovered_by = record.issued_by
                locked.final_warning_ack_at = None
                if was_submitted:
                    locked.page_loads = 0  # the exam page is opened again from the submitted screen
                locked.deadline = locked.compute_deadline()
                locked.save()
                left = locked.seconds_left(now)
                who = getattr(record.issued_by, "username", "") or "an invigilator"
                log_event(
                    locked, StudentEvent.Kind.RECOVERY_USED, actor=record.issued_by, ip=ip, at=now,
                    detail=("reopened after auto-submit" if was_submitted else "unlocked")
                    + f"; code from {who}; {left // 60} min {left % 60} s left; final warning",
                )
                outcome = "ok"
    if outcome == "exhausted":
        raise ExamError("exhausted", RECOVERY_EXHAUSTED)
    if outcome != "ok":
        raise ExamError("invalid_code", RECOVERY_INVALID)
    attempt.refresh_from_db()
    broadcast.attempt_changed(attempt)
    broadcast.alert(attempt, f"{attempt.student.roll_no} {attempt.student.name}: recovery code used - exam reopened on final warning")
    return attempt


# ------------------------------------------------------------------ monitor
def monitor_rows(exam: Exam) -> list[dict]:
    now = timezone.now()
    qs = exam.attempts.select_related("student", "student__class_group").annotate(
        answered=Count("items", filter=Q(items__selected__isnull=False))
    )
    flags = {}
    if exam.mobile_proctored:
        latest_snap = ProctorSnapshot.objects.filter(attempt=OuterRef("pk")).order_by("-captured_at", "-id")
        qs = qs.annotate(snap_id=Subquery(latest_snap.values("id")[:1]), snap_at=Subquery(latest_snap.values("captured_at")[:1]))
        flags = dict(
            ProctorEvent.objects.filter(attempt__exam=exam).values("attempt_id").annotate(n=Count("id")).values_list("attempt_id", "n")
        )
    attempts = {a.student_id: a for a in qs}
    latest = {}
    for v in Violation.objects.filter(attempt__exam=exam).order_by("attempt_id", "-created_at"):
        latest.setdefault(v.attempt_id, v)
    overrides = {o.student_id: o for o in exam.overrides.all()}
    codes = {}
    for rc in RecoveryCode.objects.filter(
        attempt__exam=exam, used_at__isnull=True, invalidated_at__isnull=True, expires_at__gt=now
    ).order_by("-created_at"):
        codes.setdefault(rc.attempt_id, rc)
    refusals = {}
    for log in SignInLog.objects.filter(exam=exam, accepted=False).order_by("-created_at"):
        refusals.setdefault(log.student_id, log)
    students = {s.id: s for s in exam.eligible_students()}
    for a in attempts.values():
        students.setdefault(a.student_id, a.student)
    rows = []
    for student in sorted(students.values(), key=lambda s: s.roll_no):
        rows.append(
            row_for(
                exam, student, attempts.get(student.id), latest=latest, override=overrides.get(student.id),
                refusal=refusals.get(student.id), now=now, codes=codes, flags=flags,
            )
        )
    return rows


_UNSET = object()


# Monitor states before the exam runs (attempt.status stays in_progress underneath).
PRE_START_STATES = ("waiting", "ready", "warning")


def display_status(attempt: Attempt, now=None) -> str:
    if attempt.status != Attempt.Status.IN_PROGRESS:
        return attempt.status
    phase = attempt_phase(attempt, now)
    if not attempt.acknowledged:
        return "waiting" if phase == WAITING else "warning"
    return "ready" if phase != LIVE else attempt.status


def row_for(exam, student, attempt, *, latest=None, override=None, refusal=_UNSET, now=None, answered=None, codes=None, flags=None) -> dict:
    now = now or timezone.now()
    if refusal is _UNSET:
        refusal = SignInLog.objects.filter(exam=exam, student=student, accepted=False).order_by("-created_at").first()
    if attempt is None:
        status = "absent" if exam.has_ended else "not_started"
    else:
        status = display_status(attempt, now)
    row = {
        "student": student.id,
        "roll_no": student.roll_no,
        "name": student.name,
        "class": student.class_group.name if student.class_group_id else "",
        "status": status,
        "attempt": attempt.id if attempt else None,
        "answered": 0,
        "total": exam.num_questions,
        "deadline": None,
        "seconds_left": 0,
        "violations": 0,
        "latest_violation": None,
        "pc": "",
        "ip": "",
        "score": None,
        "submit_reason": "",
        "attestation": exam.requires_attestation,
        "mobile": exam.mobile_proctored,
        "camera": "",
        "camera_seen": None,
        "face_tracking": "",
        "snapshot": None,
        "proctor_flags": 0,
        "allow_unverified": bool(override and override.allow_unverified),
        "allow_move": bool(override and override.allow_move),
        "last_seen": None,
        "silent": False,
        "starts_at": None,
        "starts_in": 0,
        "warning_ack_at": None,
        "warning_ack_late": False,
        "recovered": False,
        "final_warning": False,
        "recovery": None,
        "submitted_at": None,
        "refusal": refusal.reason if refusal is not None and (attempt is None or refusal.created_at > attempt.started_at) else "",
    }
    if attempt is not None:
        if answered is None:
            answered = getattr(attempt, "answered", None)
        if answered is None:
            answered = attempt.items.filter(selected__isnull=False).count()
        v = (latest or {}).get(attempt.id) if latest is not None else attempt.violations.order_by("-created_at").first()
        if exam.mobile_proctored:
            pc = attempt.pc_host or "phone"
            row.update(_camera_fields(exam, attempt, now, flags))
        elif exam.requires_attestation:
            pc = attempt.pc_host if attempt.device_verified else ("verification waived" if row["allow_unverified"] else "not verified")
        else:
            pc = attempt.pc_host or "not required"
        row.update(
            answered=answered,
            total=attempt.total,
            deadline=attempt.deadline.isoformat(),
            seconds_left=attempt.seconds_left(now),
            violations=attempt.violation_count,
            latest_violation={"kind": v.get_kind_display(), "at": timezone.localtime(v.created_at).strftime("%H:%M:%S"), "action": v.action} if v else None,
            pc=pc,
            ip=attempt.signin_ip or "",
            score=attempt.score,
            submitted_at=timezone.localtime(attempt.submitted_at).strftime("%H:%M:%S") if attempt.submitted_at else None,
            submit_reason=attempt.get_submit_reason_display() if attempt.submit_reason else "",
            last_seen=attempt.last_seen_at.isoformat() if attempt.last_seen_at else None,
            # The exam page polls every 15 s even when idle; a browser quiet for
            # much longer than that has been closed, blocked or tampered with.
            silent=not attempt.is_final
            and now - (attempt.last_seen_at or min(now, attempt.started_at)) > timedelta(seconds=settings.SILENT_BROWSER_SECONDS),
            starts_at=attempt.started_at.isoformat(),
            starts_in=max(0, int((attempt.started_at - now).total_seconds())),
            warning_ack_at=timezone.localtime(attempt.warning_ack_at).strftime("%H:%M:%S") if attempt.warning_ack_at else None,
            warning_ack_late=attempt.warning_ack_late,
            recovered=attempt.recovered,
            final_warning=attempt.recovered and not attempt.is_final,
        )
        # Recovery code button: offered for locked / violation-submitted attempts, or shown
        # disabled with the reason once a recovery was used.
        if attempt.status == Attempt.Status.LOCKED or attempt.recovered or attempt.submit_reason == Attempt.SubmitReason.VIOLATIONS:
            pending = (codes or {}).get(attempt.id) if codes is not None else active_recovery_code(attempt, now)
            block = recovery_block_reason(attempt, now)
            row["recovery"] = {
                "available": not block,
                "reason": block,
                "pending_until": timezone.localtime(pending.expires_at).strftime("%H:%M") if pending and not block else None,
            }
    return row


def snapshot_url(exam_id: int, snapshot_id: int) -> str:
    return f"/staff/exams/{exam_id}/snapshots/{snapshot_id}/"


def camera_status(attempt: Attempt, now=None) -> str:
    """on / off / denied / unavailable from the last heartbeat; "silent" when it is stale; "" before any."""
    if attempt.camera_seen_at is None:
        return ""
    now = now or timezone.now()
    if now - attempt.camera_seen_at > timedelta(seconds=settings.PROCTOR_CAMERA_STALE_SECONDS):
        return "silent"
    return attempt.camera_state or ""


def _camera_fields(exam: Exam, attempt: Attempt, now, flags=None) -> dict:
    """Monitor columns for a mobile exam: camera status, latest snapshot, proctoring flags."""
    if hasattr(attempt, "snap_id"):
        snap = {"id": attempt.snap_id, "captured_at": attempt.snap_at} if attempt.snap_id else None
    else:
        snap = attempt.snapshots.order_by("-captured_at", "-id").values("id", "captured_at").first()
    if flags is None:
        n_flags = attempt.proctor_events.count()
    else:
        n_flags = flags.get(attempt.id, 0)
    return {
        "camera": "" if attempt.is_final else camera_status(attempt, now),
        "camera_seen": attempt.camera_seen_at.isoformat() if attempt.camera_seen_at else None,
        "face_tracking": attempt.face_tracking,
        "snapshot": {
            "id": snap["id"], "url": snapshot_url(exam.pk, snap["id"]),
            "at": timezone.localtime(snap["captured_at"]).strftime("%H:%M:%S"),
        } if snap else None,
        "proctor_flags": n_flags,
    }


# ------------------------------------------------------------------ mobile proctoring
# A mobile exam is written on the student's phone. The front camera replaces the AxonDesk
# lab-PC check: face tracking runs in the browser (MediaPipe Face Landmarker), which reports
# proctoring events (kind, detector confidence, duration). The server alone decides, from
# settings.PROCTOR_RULES, which events are violations under the college's lockout policy.
CAMERA_STATES = ("on", "off", "denied", "unavailable")
TRACKING_STATES = ("on", "unavailable")


def camera_ready(attempt: Attempt, now=None) -> bool:
    """Consent given and the camera reported "on" recently (questions and the start need it)."""
    now = now or timezone.now()
    return (
        attempt.proctor_consent_at is not None
        and attempt.camera_state == "on"
        and attempt.camera_on_at is not None
        and now - attempt.camera_on_at <= timedelta(seconds=settings.PROCTOR_CAMERA_STALE_SECONDS)
    )


def rate_take(key: str, n: int, limit: tuple[int, int]) -> bool:
    """Count n hits against a fixed-window budget. False when over the limit."""
    from django.core.cache import cache

    count, window = limit
    key = f"rl:{key}"
    if cache.add(key, n, timeout=window):
        return n <= count
    try:
        current = cache.incr(key, n)
    except ValueError:
        cache.set(key, n, timeout=window)
        current = n
    return current <= count


def proctor_rate_ok(attempt: Attempt, n_events: int) -> bool:
    return rate_take(f"proctor:{attempt.pk}", max(1, n_events), settings.PROCTOR_EVENT_RATE)


def _seconds(ms: int) -> str:
    sec = ms / 1000
    return f"{sec:.0f} s" if sec >= 10 else f"{sec:.1f} s"


def _escalate(attempt: Attempt, event: ProctorEvent, now) -> Violation | None:
    """Turn one stored proctoring event into a violation when the rules say so."""
    vkind = ProctorEvent.VIOLATION_FOR.get(event.kind)
    rule = settings.PROCTOR_RULES.get(event.kind) or {}
    if vkind is None or event.confidence < rule.get("min_confidence", 0):
        return None
    label = ProctorEvent.Kind(event.kind).label
    conf = f", confidence {event.confidence:.0%}" if event.confidence else ""
    sustained_ms = rule.get("violation_ms")
    if sustained_ms is not None and event.duration_ms >= sustained_ms:
        detail = f"{label} for {_seconds(event.duration_ms)}{conf}" if event.duration_ms else label
        violation = record_violation(attempt, vkind, detail[:300])
        ProctorEvent.objects.filter(pk=event.pk).update(escalated=True, violation=violation)
        return violation
    repeat = rule.get("repeat")
    if not repeat or event.duration_ms < rule.get("report_ms", 0):
        return None
    times, window = repeat
    group = [k for k, v in ProctorEvent.VIOLATION_FOR.items() if v == vkind]
    run = list(
        attempt.proctor_events.filter(
            kind__in=group, escalated=False, occurred_at__gt=event.occurred_at - timedelta(seconds=window),
            occurred_at__lte=event.occurred_at + timedelta(seconds=1),
        ).values_list("pk", "kind", "confidence", "duration_ms")
    )
    run = [
        pk for pk, kind, confidence, duration in run
        if confidence >= settings.PROCTOR_RULES[kind]["min_confidence"] and duration >= settings.PROCTOR_RULES[kind]["report_ms"]
    ]
    if len(run) < times:
        return None
    violation = record_violation(attempt, vkind, f"{ProctorEvent.Kind(event.kind).label}: {len(run)} times within {window} s"[:300])
    ProctorEvent.objects.filter(pk__in=run).update(escalated=True)
    ProctorEvent.objects.filter(pk=event.pk).update(violation=violation)
    return violation


def proctor_report(attempt: Attempt, *, camera: str | None = None, tracking: str | None = None, consent: bool = False,
                   check: bool = False, events=(), client_id: str = "", ip: str | None = None, now=None) -> dict:
    """A heartbeat and/or a batch of proctoring events from a mobile exam's browser.

    Events are validated by the caller (see views_student.api_proctor). Retries are
    idempotent: an event already stored under (client_id, seq) is acknowledged again but
    never counted twice. Returns {"accepted": [seq, ...], "violations": n}.
    """
    now = now or timezone.now()
    changed = False
    with transaction.atomic():
        locked = Attempt.objects.select_for_update().select_related("exam", "student").get(pk=attempt.pk)
        fields = []
        if camera in CAMERA_STATES:
            was_on = locked.camera_state == "on"
            locked.camera_state, locked.camera_seen_at = camera, now
            fields += ["camera_state", "camera_seen_at"]
            if camera == "on":
                locked.camera_on_at = now
                fields.append("camera_on_at")
            elif was_on and not locked.is_final:
                log_event(locked, StudentEvent.Kind.CAMERA_LOST, detail=f"camera reported {camera}", ip=ip, at=now)
            changed = changed or (camera == "on") != was_on
        if tracking in TRACKING_STATES and tracking != locked.face_tracking:
            locked.face_tracking = tracking
            fields.append("face_tracking")
            changed = True
        if consent and locked.proctor_consent_at is None and not locked.is_final:
            locked.proctor_consent_at = now
            fields.append("proctor_consent_at")
            retention = locked.exam.snapshot_retention_days
            log_event(locked, StudentEvent.Kind.CAMERA_CONSENT, detail=f"camera on; snapshots kept {retention} days", ip=ip, at=now)
            changed = True
        if check and locked.camera_check_at is None and locked.proctor_consent_at is not None and camera == "on" and not locked.is_final:
            locked.camera_check_at = now
            fields.append("camera_check_at")
            log_event(
                locked, StudentEvent.Kind.CAMERA_CHECK, ip=ip, at=now,
                detail="one face, well lit" if tracking != "unavailable" else "camera on; face tracking unavailable on this phone",
            )
            changed = True
        if fields:
            locked.save(update_fields=fields)
    accepted, stored = [], []
    for ev in sorted(events, key=lambda e: -e["age_ms"]):
        occurred = now - timedelta(milliseconds=min(ev["age_ms"], settings.PROCTOR_MAX_EVENT_AGE_SECONDS * 1000))
        try:
            with transaction.atomic():
                obj = ProctorEvent.objects.create(
                    attempt=attempt, kind=ev["kind"], confidence=ev["confidence"], duration_ms=ev["duration_ms"],
                    detail=ev.get("detail", "")[:200], client_id=client_id[:24], seq=ev["seq"], occurred_at=occurred, created_at=now,
                )
        except IntegrityError:
            accepted.append(ev["seq"])  # a retry of an event already stored
            continue
        accepted.append(ev["seq"])
        stored.append(obj)
    violations = 0
    for obj in stored:
        if _escalate(attempt, obj, now) is not None:
            violations += 1
    if (changed or stored) and not violations:
        broadcast.attempt_changed(attempt)
    attempt.refresh_from_db()
    return {"accepted": accepted, "violations": violations}


# ------------------------------------------------------------------ snapshots
class SnapshotError(ExamError):
    pass


def jpeg_size(data: bytes) -> tuple[int, int] | None:
    """(width, height) of a baseline or progressive JPEG, or None if it is not one."""
    if len(data) < 4 or data[:3] != b"\xff\xd8\xff" or not data.rstrip(b"\x00").endswith(b"\xff\xd9"):
        return None
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            return None
        marker = data[i + 1]
        if marker == 0xFF:  # fill byte
            i += 1
            continue
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        length = int.from_bytes(data[i + 2:i + 4], "big")
        if length < 2:
            return None
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            height = int.from_bytes(data[i + 5:i + 7], "big")
            width = int.from_bytes(data[i + 7:i + 9], "big")
            return (width, height) if width and height else None
        if marker == 0xDA:  # start of scan before a frame header
            return None
        i += 2 + length
    return None


def store_snapshot(attempt: Attempt, data: bytes, *, reason: str, kind: str = "", age_ms: int = 0, now=None) -> ProctorSnapshot:
    """Validate and keep one camera snapshot (JPEG only, small, bounded size) until the exam's retention ends."""
    now = now or timezone.now()
    if attempt.is_final:
        raise SnapshotError("final", "This exam has been submitted.")
    if not data or len(data) > settings.PROCTOR_SNAPSHOT_MAX_BYTES:
        raise SnapshotError("too_large", f"Snapshots must be JPEG images of at most {settings.PROCTOR_SNAPSHOT_MAX_BYTES // 1024} KB.")
    size = jpeg_size(data)
    if size is None:
        raise SnapshotError("bad_image", "Snapshots must be JPEG images.")
    width, height = size
    if max(width, height) > settings.PROCTOR_SNAPSHOT_MAX_SIDE:
        raise SnapshotError("too_large", f"Snapshots may be at most {settings.PROCTOR_SNAPSHOT_MAX_SIDE} pixels on a side.")
    if reason not in ProctorSnapshot.Reason.values:
        reason = ProctorSnapshot.Reason.PERIODIC
    if kind and kind not in ProctorEvent.Kind.values and kind not in Violation.Kind.values:
        kind = ""
    captured = now - timedelta(milliseconds=max(0, min(age_ms, settings.PROCTOR_MAX_EVENT_AGE_SECONDS * 1000)))
    snap = ProctorSnapshot.objects.create(
        attempt=attempt, reason=reason, kind=kind, image=data, size=len(data), width=width, height=height,
        captured_at=captured, created_at=now, expires_at=now + timedelta(days=attempt.exam.snapshot_retention_days),
    )
    broadcast.attempt_changed(attempt)
    return snap


def purge_expired_snapshots(now=None) -> int:
    """Delete every snapshot past its exam's retention (run by the scheduler)."""
    deleted, _ = ProctorSnapshot.objects.filter(expires_at__lte=now or timezone.now()).delete()
    return deleted


def proctor_timeline(attempt: Attempt, limit: int = 300) -> list[dict]:
    """Violations, proctoring events and camera events of one attempt, oldest first, for faculty review."""
    items = []
    for v in attempt.violations.order_by("-created_at")[:limit]:
        items.append({
            "at": v.created_at, "type": "violation", "kind": v.kind, "label": v.get_kind_display(), "detail": v.detail,
            "result": v.get_action_display(), "counted": v.counted, "tone": "danger" if v.counted else "muted",
        })
    for e in attempt.proctor_events.order_by("-occurred_at")[:limit]:
        rule = settings.PROCTOR_RULES.get(e.kind) or {}
        items.append({
            "at": e.occurred_at, "type": "event", "kind": e.kind, "label": e.get_kind_display(),
            "detail": " · ".join(x for x in (
                _seconds(e.duration_ms) if e.duration_ms else "", f"confidence {e.confidence:.0%}" if e.confidence else "", e.detail,
            ) if x),
            "result": "Counted as a violation" if e.escalated else ("Logged" if rule.get("violation_ms") is None and not rule.get("repeat") else "Below the threshold"),
            "counted": False, "tone": "warn" if e.escalated else "muted",
        })
    for ev in attempt.events.filter(kind__in=[
        StudentEvent.Kind.CAMERA_CONSENT, StudentEvent.Kind.CAMERA_CHECK, StudentEvent.Kind.CAMERA_LOST,
        StudentEvent.Kind.LOCKED, StudentEvent.Kind.UNLOCKED, StudentEvent.Kind.RECOVERY_USED,
    ]).order_by("-created_at")[:limit]:
        items.append({
            "at": ev.created_at, "type": "camera" if ev.kind.startswith("camera") else "status", "kind": ev.kind,
            "label": ev.get_kind_display(), "detail": ev.detail, "result": "", "counted": False,
            "tone": "danger" if ev.kind in (StudentEvent.Kind.CAMERA_LOST, StudentEvent.Kind.LOCKED) else "ok",
        })
    items.sort(key=lambda x: x["at"])
    for x in items:
        x["time"] = timezone.localtime(x.pop("at")).strftime("%H:%M:%S")
    return items[-limit:]
