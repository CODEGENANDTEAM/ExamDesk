import calendar
import csv
from datetime import date, timedelta

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Avg, Count, F, FloatField, Q
from django.db.models.functions import Cast
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from academics.models import ClassGroup, Department, Question, Student, Subject
from accounts.audit import admin_label
from accounts.models import AuditLog, Role, User
from accounts.utils import audit, csv_safe, staff_required

from . import broadcast, permissions, services
from .forms import ExamForm
from .models import ALLOWED_QUESTION_COUNTS, Attempt, Exam, LabComputer, StudentEvent, Violation


def _exam(request, pk, action=None) -> Exam:
    """The exam, scoped to the user's college; with permissions enforced, also to their grants."""
    exam = get_object_or_404(Exam.objects.select_related("college", "subject__department"), pk=pk, college=request.college)
    if action is None:
        allowed = permissions.exam_visible(request.user, exam)
    else:
        allowed = permissions.exam_allowed(request.user, exam, action)
    if not allowed:
        raise PermissionDenied
    return exam


def _visible_exams(request, qs):
    if not permissions.is_enforced(request.user):
        return list(qs)
    return [e for e in qs if permissions.exam_visible(request.user, e)]


def _exam_phase(exam, now):
    if exam.status == Exam.Status.DRAFT:
        return "draft"
    if exam.status == Exam.Status.CLOSED or now >= exam.ends_at:
        return "past"
    if now >= exam.starts_at:
        return "live"
    return "upcoming"


def _exam_rows(exams, now):
    rows = []
    for e in exams:
        rows.append({"e": e, "phase": _exam_phase(e, now)})
    return rows


def _month_calendar(request, exams, now):
    """A month grid (Monday first) with the days that have examinations marked."""
    today = timezone.localdate()
    raw = request.GET.get("month") or ""
    try:
        year, month = (int(x) for x in raw.split("-")[:2])
        first = date(year, month, 1)
    except (ValueError, TypeError):
        first = today.replace(day=1)
    by_day = {}
    for e in exams:
        d = timezone.localtime(e.starts_at).date()
        if d.year == first.year and d.month == first.month:
            by_day.setdefault(d.day, []).append(e)
    weeks = []
    for week in calendar.Calendar(firstweekday=0).monthdayscalendar(first.year, first.month):
        weeks.append([{"day": d, "exams": by_day.get(d, []), "today": d and date(first.year, first.month, d) == today} for d in week])
    prev_month = (first - timedelta(days=1)).replace(day=1)
    next_month = (first + timedelta(days=32)).replace(day=1)
    return {"first": first, "weeks": weeks, "prev": f"{prev_month:%Y-%m}", "next": f"{next_month:%Y-%m}", "count": sum(len(v) for v in by_day.values())}


@staff_required
def dashboard(request):
    """Overview. College admin: the institution at a glance. Faculty: their examinations."""
    services.sweep_expired()
    now = timezone.now()
    college = request.college
    user = request.user
    base = (
        Exam.objects.filter(college=college).select_related("subject").prefetch_related("classes")
        .annotate(n_attempts=Count("attempts", distinct=True), n_submitted=Count("attempts", filter=Q(attempts__status=Attempt.Status.SUBMITTED), distinct=True))
    )
    visible = _visible_exams(request, base.order_by("-starts_at")[:1000])
    visible_ids = [e.pk for e in visible]
    live = sorted((e for e in visible if e.status == Exam.Status.PUBLISHED and e.starts_at <= now < e.ends_at), key=lambda e: e.ends_at)
    upcoming = sorted((e for e in visible if e.status == Exam.Status.PUBLISHED and e.starts_at > now), key=lambda e: e.starts_at)
    drafts = [e for e in visible if e.status == Exam.Status.DRAFT][:6]

    graded = Attempt.objects.filter(exam_id__in=visible_ids, status=Attempt.Status.SUBMITTED, score__isnull=False, total__gt=0)
    pct = Cast(F("score"), FloatField()) * 100.0 / Cast(F("total"), FloatField())
    overall = graded.aggregate(avg=Avg(pct))["avg"]
    by_subject = []
    for row in graded.values("exam__subject__name").annotate(avg=Avg(pct), n=Count("id")).order_by("exam__subject__name"):
        by_subject.append({"name": row["exam__subject__name"] or "No subject", "avg": round(row["avg"] or 0, 1), "n": row["n"]})
    by_subject.sort(key=lambda r: (-r["avg"], r["name"]))
    by_subject = by_subject[:8]

    if user.is_college_admin:
        activity_qs = AuditLog.objects.filter(college=college).select_related("actor")
        students = Student.objects.filter(college=college, is_active=True).count()
        subjects = Subject.objects.filter(college=college).count()
    else:
        activity_qs = AuditLog.objects.filter(college=college, actor=user)
        students = Student.objects.filter(college=college, is_active=True, class_group__in=permissions.permitted_classes(user, college, permissions.RUN)).distinct().count()
        subjects = permissions.permitted_subjects(user, college).distinct().count()
    activity = [{"e": e, "label": admin_label(e.action)[0], "tone": admin_label(e.action)[1]} for e in activity_qs.order_by("-created_at")[:7]]

    context = {
        "live": live, "upcoming": upcoming[:6], "drafts": drafts, "now": now,
        "kpi": {
            "exams": len(visible),
            "exams_live": len(live),
            "exams_upcoming": len(upcoming),
            "students": students,
            "average": round(overall, 1) if overall is not None else None,
            "graded": graded.count(),
            "subjects": subjects,
            "faculty": User.objects.filter(college=college, is_active=True, role=Role.FACULTY).count(),
        },
        "by_subject": by_subject,
        "activity": activity,
        "cal": _month_calendar(request, visible, now),
        "next_exam": upcoming[0] if upcoming else (live[0] if live else None),
    }
    if user.is_college_admin:
        since = now - timedelta(days=7)
        context.update(
            {
                "summary": {
                    "classes": ClassGroup.objects.filter(college=college).count(),
                    "departments": Department.objects.filter(college=college).count(),
                    "questions": Question.objects.filter(college=college, is_active=True).count(),
                    "pcs_authorised": LabComputer.objects.filter(college=college, status=LabComputer.Status.AUTHORISED).count(),
                    "pcs_pending": LabComputer.objects.filter(college=college, status=LabComputer.Status.PENDING).count(),
                },
                "security_events": StudentEvent.objects.filter(
                    college=college, created_at__gte=since,
                    kind__in=[StudentEvent.Kind.LOCKED, StudentEvent.Kind.AUTO_SUBMIT, StudentEvent.Kind.FINAL_SUBMIT,
                              StudentEvent.Kind.SIGNIN_REFUSED, StudentEvent.Kind.RECOVERY_USED, StudentEvent.Kind.RECOVERY_FAILED],
                ).select_related("exam", "student")[:8],
                "settings_state": {
                    "networks": bool(college.allowed_networks.strip()),
                    "attestation": college.requires_attestation,
                    "authorised_pcs": college.require_authorised_pcs,
                    "permissions": college.enforce_exam_permissions,
                },
            }
        )
    return render(request, "exams/dashboard.html", context)


EXAM_VIEWS = (("all", "All"), ("live", "Live"), ("upcoming", "Scheduled"), ("draft", "Drafts"), ("past", "History"))


@staff_required
def exam_list(request):
    """Every examination, searchable and filterable; "History" is the examination history."""
    services.sweep_expired()
    now = timezone.now()
    view = request.GET.get("view", "all")
    if view not in dict(EXAM_VIEWS):
        view = "all"
    q = (request.GET.get("q") or "").strip()[:100]
    subject = request.GET.get("subject") or ""
    qs = (
        Exam.objects.filter(college=request.college).select_related("subject", "created_by").prefetch_related("classes")
        .annotate(n_attempts=Count("attempts", distinct=True), n_submitted=Count("attempts", filter=Q(attempts__status=Attempt.Status.SUBMITTED), distinct=True))
        .order_by("-starts_at")
    )
    if q:
        qs = qs.filter(Q(title__icontains=q) | Q(code__iexact=q) | Q(classes__name__icontains=q) | Q(subject__name__icontains=q)).distinct()
    if subject.isdigit():
        qs = qs.filter(subject_id=int(subject))
    if view == "draft":
        qs = qs.filter(status=Exam.Status.DRAFT)
    elif view == "live":
        qs = qs.filter(status=Exam.Status.PUBLISHED, starts_at__lte=now, ends_at__gt=now)
    elif view == "upcoming":
        qs = qs.filter(status=Exam.Status.PUBLISHED, starts_at__gt=now)
    elif view == "past":
        qs = qs.filter(Q(status=Exam.Status.CLOSED) | Q(status=Exam.Status.PUBLISHED, ends_at__lte=now))
    exams = _visible_exams(request, qs[:500])
    page = Paginator(_exam_rows(exams, now), 50).get_page(request.GET.get("page"))
    query = request.GET.copy()
    query.pop("page", None)
    return render(
        request,
        "exams/exam_list.html",
        {
            "page": page, "view": view, "views": EXAM_VIEWS, "q": q, "subject": subject,
            "subjects": Subject.objects.filter(college=request.college), "qs": query.urlencode(),
        },
    )


@staff_required
def exam_edit(request, pk=None):
    exam = _exam(request, pk, permissions.CREATE) if pk else None
    if exam is not None and exam.status != Exam.Status.DRAFT:
        messages.error(request, "A published exam cannot be edited.")
        return redirect("exam_detail", pk=exam.pk)
    form = ExamForm(request.POST or None, instance=exam, college=request.college, user=request.user)
    if request.method == "POST" and form.is_valid():
        obj = form.save(commit=False)
        obj.college = request.college
        if obj.created_by_id is None:
            obj.created_by = request.user
        obj.save()
        form.save_m2m()
        audit(request, "exam.update" if pk else "exam.create", target=obj.title, exam=obj.pk)
        return redirect("exam_detail", pk=obj.pk)
    return render(request, "exams/exam_edit.html", {
        "form": form, "exam": exam, "counts": ALLOWED_QUESTION_COUNTS, "snapshot_seconds": settings.PROCTOR_SNAPSHOT_SECONDS,
    })


@staff_required
def exam_detail(request, pk):
    exam = _exam(request, pk)
    services.sweep_expired()
    exam.refresh_from_db()
    return render(
        request,
        "exams/exam_detail.html",
        {
            "exam": exam,
            "can_create": permissions.exam_allowed(request.user, exam, permissions.CREATE),
            "can_run": permissions.exam_allowed(request.user, exam, permissions.RUN),
            "phase": _exam_phase(exam, timezone.now()),
            "pool": exam.question_pool().count(),
            "eligible": exam.eligible_students().count(),
            "attempts": exam.attempts.count(),
            "submitted": exam.attempts.filter(status=Attempt.Status.SUBMITTED).count(),
        },
    )


@staff_required
@require_POST
def exam_publish(request, pk):
    exam = _exam(request, pk, permissions.CREATE)
    try:
        services.publish_exam(exam)
    except services.ExamError as exc:
        messages.error(request, exc.message)
        return redirect("exam_detail", pk=pk)
    audit(request, "exam.publish", target=exam.title, exam=exam.pk, code=exam.code)
    messages.success(request, f"Published. Exam code {exam.code}.")
    return redirect("exam_detail", pk=pk)


@staff_required
@require_POST
def exam_close(request, pk):
    exam = _exam(request, pk, permissions.RUN)
    if exam.status != Exam.Status.PUBLISHED:
        raise Http404
    count = services.close_exam(exam)
    audit(request, "exam.close", target=exam.title, exam=exam.pk, submitted=count)
    messages.success(request, f"Exam closed; {count} attempt(s) submitted.")
    return redirect("exam_detail", pk=pk)


@staff_required
@require_POST
def exam_publish_results(request, pk):
    exam = _exam(request, pk, permissions.RUN)
    if exam.status == Exam.Status.DRAFT:
        raise Http404
    publish = request.POST.get("publish") == "1"
    if publish and not services.results_releasable(exam):
        # Published results include the correct answers: never while anyone can still write.
        messages.error(request, "Results can be published once the exam is closed and every attempt is submitted.")
        return redirect("exam_results", pk=pk)
    exam.results_published = publish
    exam.save(update_fields=["results_published"])
    audit(request, "exam.results_published" if exam.results_published else "exam.results_hidden", target=exam.title, exam=exam.pk)
    return redirect("exam_results", pk=pk)


@staff_required
def exam_projector(request, pk):
    exam = _exam(request, pk, permissions.RUN)
    if not exam.code:
        raise Http404
    return render(request, "exams/projector.html", {"exam": exam})


@staff_required
def exam_monitor(request, pk):
    exam = _exam(request, pk, permissions.RUN)
    if exam.status == Exam.Status.DRAFT:
        return redirect("exam_detail", pk=pk)
    return render(request, "exams/monitor.html", {"exam": exam})


@staff_required
def monitor_data(request, pk):
    exam = _exam(request, pk, permissions.RUN)
    for attempt in exam.attempts.select_related("exam__college", "student").exclude(status=Attempt.Status.SUBMITTED):
        if not services.enforce_deadline(attempt):
            services.enforce_attestation(attempt)
    rows = services.monitor_rows(exam)
    counts = {}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    return JsonResponse({"rows": rows, "counts": counts, "server_time": timezone.now().isoformat(), "status": exam.status,
                         "mobile": exam.mobile_proctored})


ACTIONS = {"unlock", "allow_unverified", "allow_move", "extend", "force_submit"}


@staff_required
@require_POST
def monitor_action(request, pk, student_pk):
    exam = _exam(request, pk, permissions.RUN)
    student = get_object_or_404(Student, pk=student_pk, college=request.college)
    action = request.POST.get("action", "")
    if action not in ACTIONS:
        return JsonResponse({"error": "Unknown action."}, status=400)
    attempt = exam.attempts.filter(student=student).select_related("exam__college", "student").first()
    detail = {"exam": exam.pk, "roll_no": student.roll_no}
    try:
        if action == "allow_unverified":
            services.set_override(exam, student, allow_unverified=True)
            if attempt is not None:
                broadcast.attempt_changed(attempt)
            else:
                broadcast.student_changed(exam, student)
        elif action == "allow_move":
            if attempt is None or attempt.is_final:
                raise services.ExamError("no_attempt", "Only a student with an exam in progress can move.")
            services.set_override(exam, student, allow_move=True)
            broadcast.attempt_changed(attempt)
        else:
            if attempt is None:
                raise services.ExamError("no_attempt", "The student has not started.")
            if action == "unlock":
                services.unlock(attempt, actor=request.user)
            elif action == "extend":
                try:
                    minutes = int(request.POST.get("minutes", "0"))
                except ValueError:
                    minutes = 0
                services.extend_time(attempt, minutes)
                detail["minutes"] = minutes
            elif action == "force_submit":
                if attempt.is_final:
                    raise services.ExamError("final", "Already submitted.")
                services.finalize(attempt, Attempt.SubmitReason.FACULTY, actor=request.user)
    except services.ExamError as exc:
        return JsonResponse({"error": exc.message}, status=409)
    audit(request, f"attempt.{action}", target=f"{exam.title} / {student.roll_no}", **detail)
    attempt = exam.attempts.filter(student=student).first()
    row = services.row_for(exam, student, attempt, override=services.override_for(exam, student))
    return JsonResponse({"ok": True, "row": row})


def _attempt_or_404(request, pk, student_pk):
    exam = _exam(request, pk, permissions.RUN)
    student = get_object_or_404(Student, pk=student_pk, college=request.college)
    attempt = exam.attempts.filter(student=student).select_related("exam__college", "student").first()
    return exam, student, attempt


@staff_required
def attempt_violations(request, pk, student_pk):
    """Violations of one attempt, for review before issuing a recovery code."""
    exam, student, attempt = _attempt_or_404(request, pk, student_pk)
    items = []
    if attempt is not None:
        for v in attempt.violations.order_by("created_at"):
            items.append({
                "at": timezone.localtime(v.created_at).strftime("%H:%M:%S"),
                "kind": v.get_kind_display(),
                "detail": v.detail,
                "action": v.get_action_display(),
                "counted": v.counted,
            })
    row = services.row_for(exam, student, attempt, override=services.override_for(exam, student))
    return JsonResponse({"violations": items, "row": row})


@staff_required
@require_POST
def issue_recovery_code(request, pk, student_pk):
    """One-time code for THIS student's attempt; shown once, stored hashed, reason required."""
    exam, student, attempt = _attempt_or_404(request, pk, student_pk)
    if attempt is None:
        return JsonResponse({"error": "The student has not signed in."}, status=409)
    reason = request.POST.get("reason", "")
    try:
        code, record = services.issue_recovery_code(attempt, actor=request.user, reason=reason)
    except services.ExamError as exc:
        return JsonResponse({"error": exc.message}, status=400 if exc.code == "reason_required" else 409)
    audit(
        request, "attempt.recovery_code", target=f"{exam.title} / {student.roll_no}", exam=exam.pk, roll_no=student.roll_no,
        reason=record.reason, expires=timezone.localtime(record.expires_at).strftime("%H:%M:%S"), status=attempt.status,
    )
    attempt.refresh_from_db()
    row = services.row_for(exam, student, attempt, override=services.override_for(exam, student))
    return JsonResponse({
        "ok": True,
        "code": code,
        "expires_at": record.expires_at.isoformat(),
        "expires_text": timezone.localtime(record.expires_at).strftime("%H:%M"),
        "minutes": settings.RECOVERY_CODE_TTL_SECONDS // 60,
        "row": row,
    })


@staff_required
def exam_results(request, pk):
    exam = _exam(request, pk, permissions.RUN)
    services.sweep_expired()
    rows = services.monitor_rows(exam)
    mpq = exam.marks_per_question
    for r in rows:
        r["marks"] = None if r["score"] is None else r["score"] * mpq
        r["total_marks"] = r["total"] * mpq
    scored = [r for r in rows if r["marks"] is not None]
    avg = round(sum(r["marks"] for r in scored) / len(scored), 2) if scored else None
    high = max((r["marks"] for r in scored), default=None)
    low = min((r["marks"] for r in scored), default=None)
    q = (request.GET.get("q") or "").strip().lower()[:60]
    status = request.GET.get("status") or ""
    shown = [r for r in rows if (not q or q in r["roll_no"].lower() or q in r["name"].lower()) and (not status or r["status"] == status)]
    return render(
        request, "exams/results.html",
        {"exam": exam, "rows": shown, "all_count": len(rows), "avg": avg, "high": high, "low": low, "scored": len(scored),
         "q": q, "status": status, "releasable": services.results_releasable(exam)},
    )



@staff_required
def exam_results_csv(request, pk):
    exam = _exam(request, pk, permissions.RUN)
    rows = services.monitor_rows(exam)
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="exam-{exam.pk}-results.csv"'
    writer = csv.writer(response)
    writer.writerow(["roll_no", "name", "class", "status", "score", "total", "marks", "total_marks", "violations", "submit_reason", "submitted_at", "pc", "ip"])
    mpq = exam.marks_per_question
    for r in rows:
        marks = "" if r["score"] is None else r["score"] * mpq
        writer.writerow([csv_safe(v) for v in (
            r["roll_no"], r["name"], r["class"], r["status"], "" if r["score"] is None else r["score"], r["total"], marks, r["total"] * mpq,
            r["violations"], r["submit_reason"], r["submitted_at"] or "", r["pc"], r["ip"],
        )])
    audit(request, "exam.results_export", target=exam.title, exam=exam.pk)
    return response


@staff_required
def attempt_detail(request, pk, student_pk):
    exam = _exam(request, pk, permissions.RUN)
    student = get_object_or_404(Student, pk=student_pk, college=request.college)
    attempt = exam.attempts.filter(student=student).first()
    context = {"exam": exam, "student": student, "attempt": attempt}
    if attempt is not None:
        context["violations"] = attempt.violations.all()
        context["attendance"] = attempt.attendance.all()
        context["items"] = attempt.items.select_related("question", "selected")
        context["receipt"] = services.receipt_code(attempt)
        context["answered"] = attempt.items.filter(selected__isnull=False).count()
        context["marked"] = attempt.items.filter(marked_for_review=True).count()
    context["signins"] = exam.signins.filter(student=student)[:50]
    context["Violation"] = Violation
    if exam.mobile_proctored and attempt is not None:
        context["timeline"] = services.proctor_timeline(attempt)
        context["snapshots"] = _snapshot_list(exam, attempt)
        context["camera"] = services.camera_status(attempt)
    return render(request, "exams/attempt_detail.html", context)


# ------------------------------------------------------------------ mobile exams: camera proctoring review
def _snapshot_list(exam, attempt, limit=200):
    snaps = attempt.snapshots.defer("image").order_by("-captured_at", "-id")[:limit]
    return [
        {
            "id": s.pk, "url": services.snapshot_url(exam.pk, s.pk), "at": timezone.localtime(s.captured_at).strftime("%H:%M:%S"),
            "reason": s.get_reason_display(), "kind": s.kind, "kind_label": _kind_label(s.kind),
            "expires": timezone.localtime(s.expires_at).strftime("%d %b %Y"),
        }
        for s in snaps
    ]


def _kind_label(kind):
    from .models import ProctorEvent

    if kind in Violation.Kind.values:
        return Violation.Kind(kind).label
    if kind in ProctorEvent.Kind.values:
        return ProctorEvent.Kind(kind).label
    return ""


@staff_required
def attempt_proctoring(request, pk, student_pk):
    """Camera status, snapshots and the violation timeline of one student (mobile exams), for the monitor."""
    exam, student, attempt = _attempt_or_404(request, pk, student_pk)
    if not exam.mobile_proctored:
        raise Http404
    row = services.row_for(exam, student, attempt, override=services.override_for(exam, student))
    if attempt is None:
        return JsonResponse({"row": row, "timeline": [], "snapshots": []})
    snapshots = _snapshot_list(exam, attempt, limit=60)
    # Looking at a student's camera snapshots is recorded (once per opening of the panel).
    audit(request, "attempt.proctoring_view", target=f"{exam.title} / {student.roll_no}", exam=exam.pk, roll_no=student.roll_no,
          snapshots=len(snapshots))
    return JsonResponse({"row": row, "timeline": services.proctor_timeline(attempt, limit=150), "snapshots": snapshots,
                         "retention_days": exam.snapshot_retention_days})


@staff_required
def proctor_snapshot(request, pk, snapshot_pk):
    """One snapshot image. Only staff of the exam's college, with run permission for the exam."""
    from .models import ProctorSnapshot

    exam = _exam(request, pk, permissions.RUN)
    snap = get_object_or_404(ProctorSnapshot.objects.select_related("attempt"), pk=snapshot_pk, attempt__exam=exam)
    if snap.expires_at <= timezone.now():
        raise Http404
    response = HttpResponse(bytes(snap.image), content_type="image/jpeg")
    response["Content-Disposition"] = f'inline; filename="snapshot-{snap.pk}.jpg"'
    response["Cache-Control"] = "private, no-store"
    return response
