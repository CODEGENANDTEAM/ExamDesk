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
from django.db.models import Count, Q
from django.utils import timezone

from accounts.models import ViolationPolicy
from academics.models import Option, Student

from . import broadcast
from .models import Attempt, AttemptQuestion, Attendance, Exam, SeatOverride, SignInLog, Violation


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
    now = timezone.now()
    attempt = Attempt(exam=exam, student=student, seed=seed, started_at=now, session_token_hash=token_hash, signin_ip=ip)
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
    if not exam.college.ip_allowed(ip):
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
            SignInLog.objects.create(exam=exam, student=student, ip=ip, reason="bad_student_id")
            raise ExamError("invalid", GENERIC_SIGNIN_ERROR)
    return exam, student


def check_exam_window(exam: Exam, attempt: Attempt | None):
    """New attempts need an open exam; an existing attempt may resume until it is final."""
    now = timezone.now()
    if attempt is not None:
        return
    if exam.status != Exam.Status.PUBLISHED or now >= exam.ends_at:
        raise ExamError("ended", "This exam has closed.")
    if now < exam.starts_at:
        raise ExamError("not_open", f"This exam opens at {opens_at_text(exam)}.")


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


def admit(exam: Exam, student: Student, *, token: str, ip: str | None, device: dict | None) -> tuple[Attempt, str]:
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
        attempt.save()
        Attendance.objects.create(
            attempt=attempt, kind=kind, ip=ip, pc_host=attempt.pc_host if device else "", pc_device_id=attempt.pc_device_id if device else ""
        )
        SignInLog.objects.create(exam=exam, student=student, ip=ip, accepted=True, reason=kind)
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


def finalize(attempt: Attempt, reason: str) -> Attempt:
    """Irreversible final submit + grading. Idempotent."""
    with transaction.atomic():
        locked = Attempt.objects.select_for_update().get(pk=attempt.pk)
        if locked.is_final:
            attempt.refresh_from_db()
            return attempt
        locked.status = Attempt.Status.SUBMITTED
        locked.submitted_at = timezone.now()
        locked.submit_reason = reason
        locked.score = grade(locked)
        locked.save(update_fields=["status", "submitted_at", "submit_reason", "score"])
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
        locked = Attempt.objects.select_for_update().select_related("exam__college").get(pk=attempt.pk)
        if locked.is_final:
            return None
        last = locked.violations.filter(counted=True).order_by("-created_at").first()
        if last is not None and now - last.created_at < timedelta(seconds=settings.VIOLATION_DEDUPE_SECONDS):
            violation = Violation.objects.create(attempt=locked, kind=kind, detail=detail, counted=False, action=Violation.Action.DUPLICATE, created_at=now)
        elif locked.status == Attempt.Status.LOCKED:
            # Already locked: the invigilator sees it before deciding to unlock.
            violation = Violation.objects.create(attempt=locked, kind=kind, detail=detail, counted=False, action=Violation.Action.WHILE_LOCKED, created_at=now)
        else:
            locked.violation_count += 1
            if locked.violation_count >= violation_limit(locked.exam.college.violation_policy):
                action = Violation.Action.SUBMITTED
                submitted = True
            else:
                action = Violation.Action.LOCKED
                locked.status = Attempt.Status.LOCKED
            locked.save(update_fields=["violation_count", "status"])
            violation = Violation.objects.create(attempt=locked, kind=kind, detail=detail, counted=True, action=action, created_at=now)
    if submitted:
        finalize(attempt, Attempt.SubmitReason.VIOLATIONS)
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
    college = attempt.exam.college
    if attempt.is_final or attempt.status != Attempt.Status.IN_PROGRESS or not college.requires_attestation:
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
def unlock(attempt: Attempt) -> Attempt:
    with transaction.atomic():
        locked = Attempt.objects.select_for_update().get(pk=attempt.pk)
        if locked.status != Attempt.Status.LOCKED:
            raise ExamError("not_locked", "This attempt is not locked.")
        locked.status = Attempt.Status.IN_PROGRESS
        locked.save(update_fields=["status"])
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


# ------------------------------------------------------------------ monitor
def monitor_rows(exam: Exam) -> list[dict]:
    now = timezone.now()
    attempts = {
        a.student_id: a
        for a in exam.attempts.select_related("student", "student__class_group").annotate(
            answered=Count("items", filter=Q(items__selected__isnull=False))
        )
    }
    latest = {}
    for v in Violation.objects.filter(attempt__exam=exam).order_by("attempt_id", "-created_at"):
        latest.setdefault(v.attempt_id, v)
    overrides = {o.student_id: o for o in exam.overrides.all()}
    refusals = {}
    for log in SignInLog.objects.filter(exam=exam, accepted=False).order_by("-created_at"):
        refusals.setdefault(log.student_id, log)
    students = {s.id: s for s in exam.eligible_students()}
    for a in attempts.values():
        students.setdefault(a.student_id, a.student)
    rows = []
    for student in sorted(students.values(), key=lambda s: s.roll_no):
        rows.append(
            row_for(exam, student, attempts.get(student.id), latest=latest, override=overrides.get(student.id), refusal=refusals.get(student.id), now=now)
        )
    return rows


_UNSET = object()


def row_for(exam, student, attempt, *, latest=None, override=None, refusal=_UNSET, now=None, answered=None) -> dict:
    now = now or timezone.now()
    if refusal is _UNSET:
        refusal = SignInLog.objects.filter(exam=exam, student=student, accepted=False).order_by("-created_at").first()
    college = exam.college
    if attempt is None:
        status = "absent" if exam.has_ended else "not_started"
    else:
        status = attempt.status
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
        "attestation": college.requires_attestation,
        "allow_unverified": bool(override and override.allow_unverified),
        "allow_move": bool(override and override.allow_move),
        "last_seen": None,
        "silent": False,
        "refusal": refusal.reason if refusal is not None and (attempt is None or refusal.created_at > attempt.started_at) else "",
    }
    if attempt is not None:
        if answered is None:
            answered = getattr(attempt, "answered", None)
        if answered is None:
            answered = attempt.items.filter(selected__isnull=False).count()
        v = (latest or {}).get(attempt.id) if latest is not None else attempt.violations.order_by("-created_at").first()
        if college.requires_attestation:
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
            submit_reason=attempt.get_submit_reason_display() if attempt.submit_reason else "",
            last_seen=attempt.last_seen_at.isoformat() if attempt.last_seen_at else None,
            # The exam page polls every 15 s even when idle; a browser quiet for
            # much longer than that has been closed, blocked or tampered with.
            silent=not attempt.is_final
            and now - (attempt.last_seen_at or attempt.started_at) > timedelta(seconds=settings.SILENT_BROWSER_SECONDS),
        )
    return row
