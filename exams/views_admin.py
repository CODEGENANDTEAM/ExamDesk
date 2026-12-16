"""College admin: lab-PC registry and examination permissions. Staff: command search and notifications."""
from __future__ import annotations

from datetime import timedelta

from django import forms
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from academics.models import ClassGroup, Department, Student, Subject
from accounts.models import Role, User
from accounts.utils import audit, college_admin_required, staff_required

from . import permissions
from .models import Exam, ExamPermission, LabComputer, StudentEvent


# ------------------------------------------------------------------ lab-PC registry
LAB_VIEWS = (("all", "All"), ("pending", "Awaiting review"), ("authorised", "Authorised"), ("revoked", "Revoked"))


@college_admin_required
def lab_pc_list(request):
    college = request.college
    view = request.GET.get("view", "all")
    if view not in dict(LAB_VIEWS):
        view = "all"
    q = (request.GET.get("q") or "").strip()[:80]
    pcs = LabComputer.objects.filter(college=college).select_related("decided_by")
    counts = {key: pcs.filter(status=key).count() for key, _ in LAB_VIEWS if key != "all"}
    counts["all"] = sum(counts.values())
    if view != "all":
        pcs = pcs.filter(status=view)
    if q:
        pcs = pcs.filter(Q(hostname__icontains=q) | Q(device_id__icontains=q) | Q(label__icontains=q))
    page = Paginator(pcs.order_by("-last_seen_at"), 100).get_page(request.GET.get("page"))
    query = request.GET.copy()
    query.pop("page", None)
    return render(
        request,
        "exams/lab_pcs.html",
        {"page": page, "view": view, "views": LAB_VIEWS, "counts": counts, "q": q, "qs": query.urlencode()},
    )


@college_admin_required
@require_POST
def lab_pc_action(request, pk):
    pc = get_object_or_404(LabComputer, pk=pk, college=request.college)
    action = request.POST.get("action")
    now = timezone.now()
    if action in ("authorise", "revoke"):
        pc.status = LabComputer.Status.AUTHORISED if action == "authorise" else LabComputer.Status.REVOKED
        pc.decided_by, pc.decided_at = request.user, now
        pc.save(update_fields=["status", "decided_by", "decided_at"])
        audit(request, f"labpc.{action}", target=pc.hostname or pc.device_id, device_id=pc.device_id)
        messages.success(request, f"{pc.hostname or pc.device_id} {'authorised' if action == 'authorise' else 'revoked'}.")
    elif action == "label":
        label = " ".join((request.POST.get("label") or "").split())[:80]
        pc.label = label
        pc.save(update_fields=["label"])
        audit(request, "labpc.update", target=pc.hostname or pc.device_id, device_id=pc.device_id, label=label)
        messages.success(request, "Label saved.")
    else:
        messages.error(request, "Unknown action.")
    return redirect(request.POST.get("next") if (request.POST.get("next") or "").startswith("/college/lab-pcs/") else "lab_pc_list")


@college_admin_required
@require_POST
def lab_pc_authorise_pending(request):
    now = timezone.now()
    pending = LabComputer.objects.filter(college=request.college, status=LabComputer.Status.PENDING)
    hosts = list(pending.values_list("hostname", flat=True)[:200])
    count = pending.update(status=LabComputer.Status.AUTHORISED, decided_by=request.user, decided_at=now)
    if count:
        audit(request, "labpc.authorise", target=f"{count} pending PC(s)", hosts=hosts)
    messages.success(request, f"{count} PC{'s' if count != 1 else ''} authorised.")
    return redirect("lab_pc_list")


# ------------------------------------------------------------------ examination permissions
class PermissionForm(forms.Form):
    user = forms.ModelChoiceField(queryset=User.objects.none(), label="Faculty member", empty_label="Choose faculty")
    scope = forms.ChoiceField(choices=(("department", "Department"), ("subject", "Subject"), ("class", "Class")), initial="subject", label="Applies to")
    department = forms.ModelChoiceField(queryset=Department.objects.none(), required=False, empty_label="Choose department")
    subject = forms.ModelChoiceField(queryset=Subject.objects.none(), required=False, empty_label="Choose subject")
    class_group = forms.ModelChoiceField(queryset=ClassGroup.objects.none(), required=False, label="Class", empty_label="Choose class")
    can_create = forms.BooleanField(required=False, initial=True, label="May create, edit and publish exams")
    can_run = forms.BooleanField(required=False, initial=True, label="May run exams (projector, monitor, invigilator actions, results)")

    def __init__(self, *args, college=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.college = college
        self.fields["user"].queryset = User.objects.filter(college=college, role=Role.FACULTY, is_active=True).order_by("username")
        self.fields["department"].queryset = Department.objects.filter(college=college)
        self.fields["subject"].queryset = Subject.objects.filter(college=college)
        self.fields["class_group"].queryset = ClassGroup.objects.filter(college=college)

    def clean(self):
        data = super().clean()
        scope = data.get("scope")
        field = {"department": "department", "subject": "subject", "class": "class_group"}.get(scope)
        if field and not data.get(field):
            self.add_error(field, f"Choose the {dict(self.fields['scope'].choices)[scope].lower()} this grant applies to.")
        for other in ("department", "subject", "class_group"):
            if other != field:
                data[other] = None
        if not data.get("can_create") and not data.get("can_run"):
            raise ValidationError("Tick at least one of: create, run.")
        if not self.errors and data.get("user") and field:
            dup = ExamPermission.objects.filter(college=self.college, user=data["user"], **{f"{field}": data[field]})
            if dup.exists():
                raise ValidationError("That faculty member already has a grant for this scope. Remove it first to change it.")
        return data


@college_admin_required
def permission_list(request):
    college = request.college
    form = PermissionForm(request.POST or None, college=college)
    if request.method == "POST" and form.is_valid():
        d = form.cleaned_data
        grant = ExamPermission.objects.create(
            college=college, user=d["user"], department=d["department"], subject=d["subject"], class_group=d["class_group"],
            can_create=d["can_create"], can_run=d["can_run"], created_by=request.user,
        )
        audit(
            request, "permission.grant", target=f"{grant.user.username}: {grant.scope_kind} {grant.scope}",
            user=grant.user.username, scope=grant.scope_kind, can_create=grant.can_create, can_run=grant.can_run,
        )
        messages.success(request, f"Granted {grant.user.username} {grant.scope_kind.lower()} {grant.scope}.")
        return redirect("permission_list")
    q = (request.GET.get("q") or "").strip()[:80]
    grants = ExamPermission.objects.filter(college=college).select_related("user", "department", "subject", "class_group", "created_by")
    if q:
        grants = grants.filter(Q(user__username__icontains=q) | Q(user__first_name__icontains=q) | Q(user__last_name__icontains=q)
                               | Q(department__name__icontains=q) | Q(subject__name__icontains=q) | Q(class_group__name__icontains=q))
    faculty = User.objects.filter(college=college, role=Role.FACULTY, is_active=True)
    ungranted = faculty.exclude(exam_permissions__isnull=False).order_by("username")
    return render(request, "exams/permissions.html", {"form": form, "grants": grants, "q": q, "ungranted": ungranted})


@college_admin_required
@require_POST
def permission_delete(request, pk):
    grant = get_object_or_404(ExamPermission, pk=pk, college=request.college)
    audit(request, "permission.revoke", target=f"{grant.user.username}: {grant.scope_kind} {grant.scope}", user=grant.user.username)
    grant.delete()
    messages.success(request, "Grant removed.")
    return redirect("permission_list")


# ------------------------------------------------------------------ command search (Ctrl/Cmd+K)
def _pages_for(user):
    pages = [
        ("Dashboard", reverse("staff_dashboard"), "dashboard"),
        ("Examinations", reverse("exam_list"), "exam"),
        ("New examination", reverse("exam_new"), "plus"),
        ("Examination history", reverse("exam_list") + "?view=past", "history"),
        ("Question bank", reverse("question_list"), "bank"),
        ("Add question", reverse("question_new"), "plus"),
        ("Import questions", reverse("question_import"), "upload"),
    ]
    if user.is_college_admin:
        pages += [
            ("Students", reverse("student_list"), "students"),
            ("Add student", reverse("student_new"), "plus"),
            ("Import students", reverse("student_import"), "upload"),
            ("Classes", reverse("class_list"), "classes"),
            ("Departments", reverse("department_list"), "building"),
            ("Subjects", reverse("subject_list"), "layers"),
            ("Faculty", reverse("staff_list"), "faculty"),
            ("Examination permissions", reverse("permission_list"), "shield"),
            ("Lab computers", reverse("lab_pc_list"), "pc"),
            ("Admin activity log", reverse("audit_log"), "audit"),
            ("Student activity log", reverse("audit_students"), "audit"),
            ("College settings", reverse("college_settings"), "settings"),
        ]
    return pages


@staff_required
@require_GET
def command_search(request):
    """Pages, exams and (for admins) students matching the query. Scoped to the college and the user's grants."""
    q = " ".join((request.GET.get("q") or "").split())[:80]
    low = q.lower()
    results = []
    for title, url, icon in _pages_for(request.user):
        if not low or low in title.lower():
            results.append({"group": "Pages", "title": title, "meta": "", "url": url, "icon": icon})
    if len(low) >= 2:
        exams = Exam.objects.filter(college=request.college).filter(Q(title__icontains=q) | Q(code__iexact=q)).select_related("subject").order_by("-starts_at")[:20]
        shown = 0
        for e in exams:
            if not permissions.exam_visible(request.user, e):
                continue
            meta = f"{e.get_status_display()} · {timezone.localtime(e.starts_at):%d %b %Y %H:%M}" + (f" · {e.code}" if e.code else "")
            results.append({"group": "Examinations", "title": e.title, "meta": meta, "url": reverse("exam_detail", args=[e.pk]), "icon": "exam"})
            shown += 1
            if shown >= 8:
                break
        if request.user.is_college_admin:
            for s in Student.objects.filter(college=request.college).filter(Q(roll_no__icontains=q) | Q(name__icontains=q)).select_related("class_group")[:8]:
                results.append({
                    "group": "Students", "title": f"{s.roll_no} · {s.name}", "meta": s.class_group.name if s.class_group_id else "No class",
                    "url": reverse("student_edit", args=[s.pk]), "icon": "students",
                })
    return JsonResponse({"q": q, "results": results[:30]})


# ------------------------------------------------------------------ notifications (live security alerts)
ALERT_KINDS = [
    StudentEvent.Kind.LOCKED, StudentEvent.Kind.AUTO_SUBMIT, StudentEvent.Kind.FINAL_SUBMIT,
    StudentEvent.Kind.SIGNIN_REFUSED, StudentEvent.Kind.RECOVERY_FAILED, StudentEvent.Kind.RECOVERY_USED,
]


@staff_required
@require_GET
def notifications(request):
    """Recent security events (locks, auto-submits, refused sign-ins, recovery) for exams the user may run."""
    since = timezone.now() - timedelta(hours=24)
    events = (
        StudentEvent.objects.filter(college=request.college, created_at__gte=since, kind__in=ALERT_KINDS)
        .select_related("exam", "student").order_by("-created_at")[:60]
    )
    allowed = {}
    items = []
    for ev in events:
        if ev.exam_id not in allowed:
            allowed[ev.exam_id] = permissions.exam_allowed(request.user, ev.exam, permissions.RUN)
        if not allowed[ev.exam_id]:
            continue
        items.append({
            "id": ev.pk,
            "at": ev.created_at.isoformat(),
            "time": timezone.localtime(ev.created_at).strftime("%H:%M"),
            "title": f"{ev.student.roll_no} · {ev.get_kind_display()}",
            "detail": f"{ev.exam.title}" + (f" · {ev.detail}" if ev.detail else ""),
            "tone": "alert" if ev.kind in (StudentEvent.Kind.LOCKED, StudentEvent.Kind.AUTO_SUBMIT, StudentEvent.Kind.FINAL_SUBMIT, StudentEvent.Kind.RECOVERY_FAILED) else "caution",
            "url": reverse("exam_monitor", args=[ev.exam_id]),
        })
        if len(items) >= 20:
            break
    return JsonResponse({"items": items})
