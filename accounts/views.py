from django.conf import settings
from django.contrib import messages
from django.contrib.auth import views as auth_views
from django.db import connection
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from .forms import CollegeSettingsForm, LoginForm, SetPasswordSimpleForm, StaffCreateForm
from .models import User
from .utils import audit, client_ip, college_admin_required, rate_limited


def home(request):
    user = request.user
    if user.is_authenticated:
        if user.is_staff_member:
            return redirect("staff_dashboard")
        if user.is_superuser:
            return redirect("admin:index")
    return render(request, "home.html")


class LoginView(auth_views.LoginView):
    template_name = "accounts/login.html"
    authentication_form = LoginForm
    redirect_authenticated_user = True

    def post(self, request, *args, **kwargs):
        if rate_limited(f"login:{client_ip(request)}", settings.LOGIN_RATE_PER_IP):
            form = self.get_form()
            form.errors.clear()
            form.add_error(None, "Too many sign-in attempts. Wait a few minutes and try again.")
            return self.render_to_response(self.get_context_data(form=form), status=429)
        return super().post(request, *args, **kwargs)

    def form_valid(self, form):
        response = super().form_valid(form)
        if self.request.user.college_id:
            audit(self.request, "staff.login", target=self.request.user.username)
        return response


def health_live(request):
    return HttpResponse("ok", content_type="text/plain")


def health_ready(request):
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
    except Exception:
        return JsonResponse({"status": "db-unavailable"}, status=503)
    return JsonResponse({"status": "ready"})


# ------------------------------------------------------------------ college admin
@college_admin_required
def college_settings(request):
    college = request.college
    before = {
        "allowed_networks": college.allowed_networks,
        "axondesk_tenant_ids": college.axondesk_tenant_ids,
        "violation_policy": college.violation_policy,
        "require_authorised_pcs": college.require_authorised_pcs,
        "enforce_exam_permissions": college.enforce_exam_permissions,
    }
    form = CollegeSettingsForm(request.POST or None, instance=college)
    if request.method == "POST" and form.is_valid():
        form.save()
        changed = {k: {"from": v, "to": getattr(college, k)} for k, v in before.items() if getattr(college, k) != v}
        audit(request, "college.settings", target=college.name, changes=changed)
        messages.success(request, "Settings saved.")
        return redirect("college_settings")
    return render(request, "accounts/college_settings.html", {"form": form})


@college_admin_required
def staff_list(request):
    from django.db.models import Count, Q

    staff = User.objects.filter(college=request.college).annotate(n_grants=Count("exam_permissions")).order_by("role", "username")
    q = (request.GET.get("q") or "").strip()[:80]
    if q:
        staff = staff.filter(Q(username__icontains=q) | Q(first_name__icontains=q) | Q(last_name__icontains=q) | Q(email__icontains=q))
    form = StaffCreateForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        d = form.cleaned_data
        user = User.objects.create_user(
            username=d["username"], password=d["password"], first_name=d["first_name"], last_name=d["last_name"],
            email=d["email"], college=request.college, role=d["role"],
        )
        audit(request, "staff.create", target=user.username, role=user.role)
        messages.success(request, f"Account {user.username} created.")
        return redirect("staff_list")
    return render(request, "accounts/staff_list.html", {"staff": staff, "form": form, "q": q})


@college_admin_required
@require_POST
def staff_toggle(request, pk):
    user = get_object_or_404(User, pk=pk, college=request.college, is_superuser=False)
    if user == request.user:
        messages.error(request, "You cannot deactivate your own account.")
        return redirect("staff_list")
    user.is_active = not user.is_active
    user.save(update_fields=["is_active"])
    audit(request, "staff.activate" if user.is_active else "staff.deactivate", target=user.username)
    return redirect("staff_list")


@college_admin_required
def staff_password(request, pk):
    user = get_object_or_404(User, pk=pk, college=request.college, is_superuser=False)
    form = SetPasswordSimpleForm(request.POST or None, user=user)
    if request.method == "POST" and form.is_valid():
        user.set_password(form.cleaned_data["password"])
        user.save(update_fields=["password"])
        audit(request, "staff.password_reset", target=user.username)
        messages.success(request, f"Password for {user.username} changed.")
        return redirect("staff_list")
    return render(request, "accounts/staff_password.html", {"form": form, "target": user})


@college_admin_required
def audit_log(request):
    """Admin activity: logins, imports, exams, results, settings and every invigilator action."""
    return _audit(request, "admin")


@college_admin_required
def audit_students(request):
    """Student activity: sign-in, waiting room, warning, violations, lock/unlock, submits, recovery."""
    return _audit(request, "students")


def _audit(request, view):
    from . import audit as audit_views

    if request.GET.get("export") == "csv":
        audit(request, "audit.export", target=view)
        return audit_views.export_csv(request, request.college, view)
    return render(request, "accounts/audit_log.html", audit_views.context(request, request.college, view))
