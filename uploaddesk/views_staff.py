"""Faculty side of UploadDesk (ExamDesk staff area, /staff/uploads/)."""
from __future__ import annotations

import csv

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Count, Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from accounts.utils import audit, csv_safe, staff_required
from exams import permissions

from . import jobs, services
from .files import FileRejected
from .forms import AssignmentForm, ReviewForm, TemplateForm
from .models import Assignment, CheckJob, Match, Submission, TemplateFile, generate_submission_code
from .views_student import _file_response


def _allowed(user, assignment, action) -> bool:
    if not permissions.is_enforced(user):
        return True
    return permissions.scope_allowed(user, action, subject=assignment.subject, classes=list(assignment.classes.all()))


def _assignment(request, pk, action=permissions.RUN) -> Assignment:
    a = get_object_or_404(Assignment.objects.select_related("college", "subject"), pk=pk, college=request.college)
    if not _allowed(request.user, a, action):
        raise PermissionDenied
    return a


def public_url() -> str:
    if settings.UPLOADDESK_HOSTS:
        return f"https://{settings.UPLOADDESK_HOSTS[0]}/"
    return "/upload/"


def _phase(a: Assignment, now) -> str:
    if a.status == Assignment.Status.DRAFT:
        return "draft"
    if a.status == Assignment.Status.CLOSED or now >= a.closes_at:
        return "closed"
    if now >= a.opens_at:
        return "open"
    return "upcoming"


@staff_required
def assignment_list(request):
    now = timezone.now()
    qs = (
        Assignment.objects.filter(college=request.college).select_related("subject").prefetch_related("classes")
        .annotate(
            n_subs=Count("submissions", filter=Q(submissions__is_current=True), distinct=True),
            n_flagged=Count("matches", filter=Q(matches__flagged=True), distinct=True),
        )
        .order_by("-closes_at")
    )
    q = (request.GET.get("q") or "").strip()
    if q:
        qs = qs.filter(Q(title__icontains=q) | Q(code__iexact=q) | Q(classes__name__icontains=q)).distinct()
    rows = [{"a": a, "phase": _phase(a, now)} for a in qs if _allowed(request.user, a, permissions.RUN)]
    page = Paginator(rows, 25).get_page(request.GET.get("page"))
    return render(request, "uploaddesk/staff_list.html", {"page": page, "q": q, "public_url": public_url()})


@staff_required
def assignment_edit(request, pk=None):
    assignment = _assignment(request, pk, permissions.CREATE) if pk else None
    form = AssignmentForm(request.POST or None, instance=assignment, college=request.college, user=request.user)
    if request.method == "POST" and form.is_valid():
        obj = form.save(commit=False)
        obj.college = request.college
        if obj.created_by_id is None:
            obj.created_by = request.user
        thresholds_changed = pk and any(
            f in form.changed_data for f in ("exact_threshold", "reworded_threshold", "passage_similarity", "code_threshold", "common_share", "contains_code", "compare_earlier_batches")
        )
        obj.save()
        form.save_m2m()
        audit(request, "upload.update" if pk else "upload.create", target=obj.title, assignment=obj.pk,
              changed=", ".join(form.changed_data) if pk else "")
        if thresholds_changed and obj.submissions.filter(is_current=True).count() > 1:
            jobs.enqueue(obj, CheckJob.Kind.RECHECK)
            messages.info(request, "Settings changed: every submission is being checked again.")
        return redirect("upload_detail", pk=obj.pk)
    return render(request, "uploaddesk/staff_edit.html", {"form": form, "assignment": assignment})


@staff_required
def assignment_detail(request, pk):
    a = _assignment(request, pk)
    subs = list(a.current_submissions().order_by("student__roll_no"))
    eligible = a.eligible_students().count()
    return render(
        request, "uploaddesk/staff_detail.html",
        {
            "a": a, "subs": subs, "eligible": eligible, "phase": _phase(a, timezone.now()),
            "templates": a.templates.all(), "template_form": TemplateForm(), "public_url": public_url(),
            "progress": jobs.progress_for(a), "can_edit": _allowed(request.user, a, permissions.CREATE),
            "flagged": a.matches.filter(flagged=True).count(), "needs_review": sum(1 for s in subs if s.needs_review),
            "late_versions": a.submissions.filter(is_current=False).count(),
        },
    )


@staff_required
@require_POST
def assignment_publish(request, pk):
    a = _assignment(request, pk, permissions.CREATE)
    if a.status == Assignment.Status.DRAFT:
        a.code = a.code or generate_submission_code()
        a.status = Assignment.Status.PUBLISHED
        a.save(update_fields=["code", "status"])
        audit(request, "upload.publish", target=a.title, assignment=a.pk, code=a.code)
        messages.success(request, f"Published. Students sign in with code {a.code}.")
    return redirect("upload_detail", pk=a.pk)


@staff_required
@require_POST
def assignment_close(request, pk):
    a = _assignment(request, pk, permissions.CREATE)
    if a.status == Assignment.Status.PUBLISHED:
        a.status = Assignment.Status.CLOSED
        a.save(update_fields=["status"])
        if a.final_check_queued_at is None and a.submissions.filter(is_current=True).count() > 1:
            jobs.enqueue(a, CheckJob.Kind.RECHECK)
            Assignment.objects.filter(pk=a.pk).update(final_check_queued_at=timezone.now())
        audit(request, "upload.close", target=a.title, assignment=a.pk)
        messages.success(request, "Submissions closed. A final check of every submission is queued.")
    return redirect("upload_detail", pk=a.pk)


@staff_required
@require_POST
def template_add(request, pk):
    a = _assignment(request, pk, permissions.CREATE)
    form = TemplateForm(request.POST, request.FILES)
    if form.is_valid():
        try:
            data, extracted, sha = services.read_upload(form.cleaned_data["file"], ["docx", "pdf"])
            tpl = services.save_template(a, form.cleaned_data["file"], data, extracted, sha, request.user)
        except FileRejected as exc:
            messages.error(request, exc.message)
        else:
            audit(request, "upload.template_add", target=a.title, assignment=a.pk, file=tpl.original_name, sha256=sha)
            messages.success(request, f"Template added: {tpl.original_name}. Its content is now ignored in every comparison.")
    else:
        messages.error(request, "Choose a Word (.docx) or PDF file.")
    return redirect("upload_detail", pk=a.pk)


@staff_required
@require_POST
def template_delete(request, pk, tpk):
    a = _assignment(request, pk, permissions.CREATE)
    tpl = get_object_or_404(TemplateFile, pk=tpk, assignment=a)
    name = tpl.original_name
    tpl.file.delete(save=False)
    tpl.delete()
    if a.submissions.filter(is_current=True).count() > 1:
        jobs.enqueue(a, CheckJob.Kind.RECHECK)
    audit(request, "upload.template_remove", target=a.title, assignment=a.pk, file=name)
    messages.success(request, f"Template removed: {name}.")
    return redirect("upload_detail", pk=a.pk)


@staff_required
def template_file(request, pk, tpk):
    a = _assignment(request, pk)
    tpl = get_object_or_404(TemplateFile, pk=tpk, assignment=a)
    return _file_response(tpl.file, tpl.original_name, tpl.kind)


@staff_required
def submission_file(request, pk, spk):
    a = _assignment(request, pk)
    sub = get_object_or_404(Submission.objects.select_related("student"), pk=spk, assignment__college=request.college)
    if sub.assignment_id != a.pk and not Match.objects.filter(assignment=a).filter(Q(a=sub) | Q(b=sub)).exists():
        raise PermissionDenied
    return _file_response(sub.file, f"{sub.student.roll_no}-v{sub.version}.{sub.kind}", sub.kind)


@staff_required
@require_POST
def recheck(request, pk):
    a = _assignment(request, pk)
    jobs.enqueue(a, CheckJob.Kind.RECHECK)
    audit(request, "upload.recheck", target=a.title, assignment=a.pk)
    messages.info(request, "Every submission is being checked again. Progress shows below.")
    return redirect("upload_results" if request.POST.get("next") == "results" else "upload_detail", pk=a.pk)


@staff_required
def progress(request, pk):
    a = _assignment(request, pk)
    data = jobs.progress_for(a)
    data["flagged"] = a.matches.filter(flagged=True).count()
    data["checked"] = a.submissions.filter(is_current=True, check_status=Submission.Check.DONE).count()
    data["submissions"] = a.submissions.filter(is_current=True).count()
    return JsonResponse(data)


def _match_rows(a: Assignment, review: str = ""):
    qs = Match.objects.filter(assignment=a).filter(Q(flagged=True) | ~Q(review=Match.Review.OPEN)).select_related(
        "a__student__class_group", "b__student__class_group", "b__assignment", "reviewed_by"
    )
    if review:
        qs = qs.filter(review=review)
    return qs.order_by("-score", "id")


@staff_required
def results(request, pk):
    a = _assignment(request, pk)
    review = request.GET.get("review", "")
    if review not in Match.Review.values:
        review = ""
    rows = list(_match_rows(a, review))
    return render(
        request, "uploaddesk/staff_results.html",
        {"a": a, "rows": rows, "review": review, "reviews": Match.Review.choices, "progress": jobs.progress_for(a),
         "n_subs": a.submissions.filter(is_current=True).count()},
    )


@staff_required
def results_csv(request, pk):
    a = _assignment(request, pk)
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="uploaddesk-{a.pk}-results-{timezone.localdate():%Y%m%d}.csv"'
    w = csv.writer(response)
    w.writerow(["rank", "roll_a", "name_a", "version_a", "roll_b", "name_b", "version_b", "other_assignment", "score",
                "exact_pct", "reworded_pct", "code_pct", "reasons", "flagged", "review", "note", "reviewed_by", "reviewed_at_ist"])
    for i, m in enumerate(_match_rows(a), start=1):
        w.writerow([csv_safe(v) for v in (
            i, m.a.student.roll_no, m.a.student.name, m.a.version, m.b.student.roll_no, m.b.student.name, m.b.version,
            m.b.assignment.title if m.b.assignment_id != a.pk else "", m.score, m.exact_score, m.reworded_score, m.code_score,
            "; ".join(m.reason_labels), "yes" if m.flagged else "no", m.get_review_display(), m.note,
            m.reviewed_by.username if m.reviewed_by else "",
            timezone.localtime(m.reviewed_at).strftime("%d %b %Y %H:%M") if m.reviewed_at else "",
        )])
    w.writerow([])
    w.writerow(["# submissions"])
    w.writerow(["roll_no", "name", "class", "version", "uploaded_at_ist", "type", "sha256", "text", "words", "top_score", "flagged"])
    for s in a.current_submissions().order_by("student__roll_no"):
        w.writerow([csv_safe(v) for v in (
            s.student.roll_no, s.student.name, s.student.class_group.name if s.student.class_group_id else "", s.version,
            timezone.localtime(s.uploaded_at).strftime("%d %b %Y %H:%M:%S"), s.kind, s.sha256, s.get_text_status_display(),
            s.word_count, s.top_score, "yes" if s.flagged else "no",
        )])
    audit(request, "upload.results_export", target=a.title, assignment=a.pk)
    return response


def segments(text: str, ranges: list[tuple[int, int, str, int]]) -> list[dict]:
    """Split text into plain and highlighted pieces. ranges: (start, end, kind, passage number)."""
    out, pos = [], 0
    for s, e, kind, n in sorted(ranges):
        s, e = max(s, pos), min(e, len(text))
        if e <= s:
            continue
        if s > pos:
            out.append({"text": text[pos:s]})
        out.append({"text": text[s:e], "kind": kind, "n": n})
        pos = e
    if pos < len(text):
        out.append({"text": text[pos:]})
    return out


@staff_required
def pair_detail(request, pk, mpk):
    a = _assignment(request, pk)
    m = get_object_or_404(Match.objects.select_related("a__student__class_group", "b__student__class_group", "b__assignment", "reviewed_by"), pk=mpk, assignment=a)
    ra, rb = [], []
    passages = []
    for n, p in enumerate(m.passages, start=1):
        ra.append((p["a"][0], p["a"][1], p["kind"], n))
        rb.append((p["b"][0], p["b"][1], p["kind"], n))
        passages.append({"n": n, "kind": p["kind"], "sim": p.get("sim"), "a": m.a.text[p["a"][0]:p["a"][1]][:600], "b": m.b.text[p["b"][0]:p["b"][1]][:600]})
    return render(
        request, "uploaddesk/staff_pair.html",
        {"a": a, "m": m, "seg_a": segments(m.a.text, ra), "seg_b": segments(m.b.text, rb), "passages": passages,
         "form": ReviewForm(initial={"review": m.review, "note": m.note}), "reviews": Match.Review.choices},
    )


@staff_required
@require_POST
def pair_review(request, pk, mpk):
    a = _assignment(request, pk)
    m = get_object_or_404(Match.objects.select_related("a__student", "b__student"), pk=mpk, assignment=a)
    form = ReviewForm(request.POST)
    if form.is_valid():
        before = m.get_review_display()
        m.review = form.cleaned_data["review"]
        m.note = form.cleaned_data["note"].strip()
        m.reviewed_by = request.user if m.review != Match.Review.OPEN else None
        m.reviewed_at = timezone.now() if m.review != Match.Review.OPEN else None
        m.save(update_fields=["review", "note", "reviewed_by", "reviewed_at", "updated_at"])
        audit(
            request, "upload.review", target=a.title, assignment=a.pk, roll_no=m.a.student.roll_no, other_roll_no=m.b.student.roll_no,
            outcome=f"{before} → {m.get_review_display()}", reason=m.note, score=m.score,
        )
        messages.success(request, f"Marked as {m.get_review_display().lower()}.")
    else:
        messages.error(request, "Choose a review outcome.")
    return redirect("upload_pair", pk=a.pk, mpk=m.pk)
