import csv

from django.contrib import messages
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from academics.models import Student
from accounts.utils import audit, staff_required

from . import broadcast, services
from .forms import ExamForm
from .models import ALLOWED_QUESTION_COUNTS, Attempt, Exam, Violation


def _exam(request, pk) -> Exam:
    return get_object_or_404(Exam.objects.select_related("college"), pk=pk, college=request.college)


@staff_required
def dashboard(request):
    services.sweep_expired()
    exams = Exam.objects.filter(college=request.college).prefetch_related("classes")[:100]
    return render(request, "exams/dashboard.html", {"exams": exams})


@staff_required
def exam_edit(request, pk=None):
    exam = _exam(request, pk) if pk else None
    if exam is not None and exam.status != Exam.Status.DRAFT:
        messages.error(request, "A published exam cannot be edited.")
        return redirect("exam_detail", pk=exam.pk)
    form = ExamForm(request.POST or None, instance=exam, college=request.college)
    if request.method == "POST" and form.is_valid():
        obj = form.save(commit=False)
        obj.college = request.college
        if obj.created_by_id is None:
            obj.created_by = request.user
        obj.save()
        form.save_m2m()
        audit(request, "exam.update" if pk else "exam.create", target=obj.title, exam=obj.pk)
        return redirect("exam_detail", pk=obj.pk)
    return render(request, "exams/exam_edit.html", {"form": form, "exam": exam, "counts": ALLOWED_QUESTION_COUNTS})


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
            "pool": exam.question_pool().count(),
            "eligible": exam.eligible_students().count(),
            "attempts": exam.attempts.count(),
            "submitted": exam.attempts.filter(status=Attempt.Status.SUBMITTED).count(),
        },
    )


@staff_required
@require_POST
def exam_publish(request, pk):
    exam = _exam(request, pk)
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
    exam = _exam(request, pk)
    if exam.status != Exam.Status.PUBLISHED:
        raise Http404
    count = services.close_exam(exam)
    audit(request, "exam.close", target=exam.title, exam=exam.pk, submitted=count)
    messages.success(request, f"Exam closed; {count} attempt(s) submitted.")
    return redirect("exam_detail", pk=pk)


@staff_required
@require_POST
def exam_publish_results(request, pk):
    exam = _exam(request, pk)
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
    exam = _exam(request, pk)
    if not exam.code:
        raise Http404
    return render(request, "exams/projector.html", {"exam": exam})


@staff_required
def exam_monitor(request, pk):
    exam = _exam(request, pk)
    if exam.status == Exam.Status.DRAFT:
        return redirect("exam_detail", pk=pk)
    return render(request, "exams/monitor.html", {"exam": exam})


@staff_required
def monitor_data(request, pk):
    exam = _exam(request, pk)
    for attempt in exam.attempts.select_related("exam__college", "student").exclude(status=Attempt.Status.SUBMITTED):
        if not services.enforce_deadline(attempt):
            services.enforce_attestation(attempt)
    rows = services.monitor_rows(exam)
    counts = {}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    return JsonResponse({"rows": rows, "counts": counts, "server_time": timezone.now().isoformat(), "status": exam.status})


ACTIONS = {"unlock", "allow_unverified", "allow_move", "extend", "force_submit"}


@staff_required
@require_POST
def monitor_action(request, pk, student_pk):
    exam = _exam(request, pk)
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
                services.unlock(attempt)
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
                services.finalize(attempt, Attempt.SubmitReason.FACULTY)
    except services.ExamError as exc:
        return JsonResponse({"error": exc.message}, status=409)
    audit(request, f"attempt.{action}", target=f"{exam.title} / {student.roll_no}", **detail)
    attempt = exam.attempts.filter(student=student).first()
    row = services.row_for(exam, student, attempt, override=services.override_for(exam, student))
    return JsonResponse({"ok": True, "row": row})


@staff_required
def exam_results(request, pk):
    exam = _exam(request, pk)
    services.sweep_expired()
    rows = services.monitor_rows(exam)
    scored = [r for r in rows if r["score"] is not None]
    avg = round(sum(r["score"] for r in scored) / len(scored), 2) if scored else None
    return render(request, "exams/results.html", {"exam": exam, "rows": rows, "avg": avg, "scored": len(scored)})


def _csv_safe(value) -> str:
    """Stop spreadsheet formula injection from student names, roll numbers or PC names."""
    text = "" if value is None else str(value)
    if text[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


@staff_required
def exam_results_csv(request, pk):
    exam = _exam(request, pk)
    rows = services.monitor_rows(exam)
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="exam-{exam.pk}-results.csv"'
    writer = csv.writer(response)
    writer.writerow(["roll_no", "name", "class", "status", "score", "total", "violations", "submit_reason", "pc", "ip"])
    for r in rows:
        writer.writerow([_csv_safe(v) for v in (r["roll_no"], r["name"], r["class"], r["status"], "" if r["score"] is None else r["score"], r["total"], r["violations"], r["submit_reason"], r["pc"], r["ip"])])
    audit(request, "exam.results_export", target=exam.title, exam=exam.pk)
    return response


@staff_required
def attempt_detail(request, pk, student_pk):
    exam = _exam(request, pk)
    student = get_object_or_404(Student, pk=student_pk, college=request.college)
    attempt = exam.attempts.filter(student=student).first()
    context = {"exam": exam, "student": student, "attempt": attempt}
    if attempt is not None:
        context["violations"] = attempt.violations.all()
        context["attendance"] = attempt.attendance.all()
        context["items"] = attempt.items.select_related("question", "selected")
    context["signins"] = exam.signins.filter(student=student)[:50]
    context["Violation"] = Violation
    return render(request, "exams/attempt_detail.html", context)
