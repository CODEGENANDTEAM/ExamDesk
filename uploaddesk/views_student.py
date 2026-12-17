"""Student side of UploadDesk: sign in (submission code + roll number + student ID), upload, receipt.

Served on the UploadDesk host. Works without JavaScript: plain forms.
"""
from __future__ import annotations

import hmac
from functools import wraps

from django.conf import settings
from django.db import IntegrityError
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from academics.models import Student
from accounts.utils import audit, client_ip, rate_exceeded, rate_hit

from . import integrity, services
from .files import FileRejected
from .forms import SignInForm
from .middleware import is_upload_host
from .models import Assignment, Submission, TemplateFile

SEAT = "upload_seat"
GENERIC_ERROR = "The submission code, roll number or student ID is not right, or you are not in a class this submission is for."


def upload_host_only(view):
    """With UPLOADDESK_HOSTS set, student pages exist only on that host."""

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if settings.UPLOADDESK_HOSTS and not is_upload_host(request):
            return redirect(f"https://{settings.UPLOADDESK_HOSTS[0]}/")
        return view(request, *args, **kwargs)

    return wrapper


def _seat(request) -> tuple[Assignment, Student] | None:
    seat = request.session.get(SEAT)
    if not isinstance(seat, dict):
        return None
    assignment = Assignment.objects.select_related("college").filter(pk=seat.get("assignment")).exclude(status=Assignment.Status.DRAFT).first()
    if assignment is None:
        return None
    student = Student.objects.select_related("class_group").filter(
        pk=seat.get("student"), college=assignment.college, is_active=True, class_group__in=assignment.classes.all()
    ).first()
    return (assignment, student) if student else None


def seat_required(view):
    @wraps(view)
    @upload_host_only
    def wrapper(request, *args, **kwargs):
        seat = _seat(request)
        if seat is None:
            request.session.pop(SEAT, None)
            return redirect("upload_signin")
        return view(request, *seat, *args, **kwargs)

    return wrapper


def _refused(request, assignment, student, refusal, where: str):
    audit(
        request, "upload.refused", college=assignment.college, actor=None, target=assignment.title,
        assignment=assignment.pk, roll_no=student.roll_no, reason=refusal.detail, code=refusal.code, at=where,
    )


@upload_host_only
def signin(request):
    if request.method != "POST" and _seat(request):
        return redirect("upload_home")
    form = SignInForm(request.POST or None)
    error = refusal = None
    status = 200
    if request.method == "POST" and form.is_valid():
        ip = client_ip(request)
        code = services.normalise_code(form.cleaned_data["code"])
        roll = form.cleaned_data["roll_no"].strip()[:40]
        ip_key, roll_key = f"upsignin:ip:{ip}", f"upsignin:roll:{code}:{roll.lower()}"
        if rate_exceeded(ip_key, settings.UPLOADDESK_SIGNIN_RATE_PER_IP) or rate_exceeded(roll_key, settings.UPLOADDESK_SIGNIN_RATE_PER_ROLL):
            error, status = "Too many attempts. Wait a few minutes and try again.", 429
        else:
            assignment = Assignment.objects.select_related("college").filter(code=code).exclude(status=Assignment.Status.DRAFT).first() if services.code_looks_valid(code) else None
            student = None
            if assignment is not None and roll:
                student = Student.objects.select_related("class_group").filter(
                    college=assignment.college, roll_no__iexact=roll, is_active=True, class_group__in=assignment.classes.all()
                ).first()
            if student is not None and student.student_id:
                given = form.cleaned_data["student_id"].strip().upper().encode()
                if not hmac.compare_digest(given, student.student_id.strip().upper().encode()):
                    student = None
            if student is None:
                rate_hit(ip_key, settings.UPLOADDESK_SIGNIN_RATE_PER_IP)
                rate_hit(roll_key, settings.UPLOADDESK_SIGNIN_RATE_PER_ROLL)
                error, status = GENERIC_ERROR, 400
            else:
                refusal = integrity.check(assignment, student)
                if refusal is not None:
                    _refused(request, assignment, student, refusal, "sign-in")
                    status = 403
                else:
                    request.session.cycle_key()
                    request.session[SEAT] = {"assignment": assignment.pk, "student": student.pk}
                    return redirect("upload_home")
    return render(request, "uploaddesk/signin.html", {"form": form, "error": error, "refusal": refusal}, status=status)


@seat_required
def home(request, assignment, student, *, error=None, status=200):
    history = list(assignment.submissions.filter(student=student).order_by("-version"))
    current = next((s for s in history if s.is_current), None)
    allowed, why_not = services.can_upload_now(assignment, current)
    return render(
        request, "uploaddesk/home.html",
        {
            "assignment": assignment, "student": student, "current": current, "history": history,
            "can_upload": allowed, "why_not": why_not, "error": error, "templates": assignment.templates.all(),
            "max_mb": settings.UPLOADDESK_MAX_BYTES // (1024 * 1024),
            "accept": ",".join({"docx": ".docx,application/vnd.openxmlformats-officedocument.wordprocessingml.document", "pdf": ".pdf,application/pdf"}[k] for k in assignment.accepted_kinds),
        },
        status=status,
    )


@require_POST
@seat_required
def upload(request, assignment, student):
    limit = settings.UPLOADDESK_MAX_BYTES
    try:
        length = int(request.META.get("CONTENT_LENGTH") or 0)
    except ValueError:
        length = 0
    if length > limit + 256 * 1024:
        return home(request, error=f"The file is larger than {limit // (1024 * 1024)} MB.", status=413)
    refusal = integrity.check(assignment, student)
    if refusal is not None:
        _refused(request, assignment, student, refusal, "upload")
        return home(request, error=refusal.message, status=403)
    current = assignment.submissions.filter(student=student, is_current=True).first()
    allowed, why_not = services.can_upload_now(assignment, current)
    if not allowed:
        return home(request, error=why_not, status=403)
    try:
        data, extracted, sha = services.read_upload(request.FILES.get("file"), assignment.accepted_kinds)
        sub = services.save_submission(assignment, student, request.FILES["file"], data, extracted, sha, client_ip(request))
    except FileRejected as exc:
        return home(request, error=exc.message, status=400)
    except IntegrityError:
        return home(request, error="Another upload of yours was saved at the same moment. Check your receipt below and try again if needed.", status=409)
    audit(
        request, "upload.submit", college=assignment.college, actor=None, target=assignment.title,
        assignment=assignment.pk, roll_no=student.roll_no, version=sub.version, sha256=sub.sha256, size=sub.size,
        kind=sub.kind, text=sub.text_status,
    )
    return redirect("upload_receipt", pk=sub.pk)


@seat_required
def receipt(request, assignment, student, pk):
    sub = get_object_or_404(Submission, pk=pk, assignment=assignment, student=student)
    return render(request, "uploaddesk/receipt.html", {"assignment": assignment, "student": student, "sub": sub})


@seat_required
def template_download(request, assignment, student, pk):
    tpl = get_object_or_404(TemplateFile, pk=pk, assignment=assignment)
    return _file_response(tpl.file, tpl.original_name, tpl.kind)


@require_POST
@upload_host_only
def signout(request):
    request.session.flush()
    return redirect("upload_signin")


def _file_response(fieldfile, name: str, kind: str):
    try:
        fh = fieldfile.open("rb")
    except (FileNotFoundError, ValueError) as exc:
        raise Http404 from exc
    safe = "".join(c for c in (name or f"file.{kind}") if c.isalnum() or c in "._- ")[:120] or f"file.{kind}"
    ctype = "application/pdf" if kind == "pdf" else "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    response = FileResponse(fh, as_attachment=True, filename=safe, content_type=ctype)
    response["X-Content-Type-Options"] = "nosniff"
    return response
