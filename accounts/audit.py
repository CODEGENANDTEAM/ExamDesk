"""Audit log views: "Admin activity" (AuditLog) and "Student activity" (exams.StudentEvent).

Every row gets a semantic tone (danger / success / accent / info / muted); the CSS
maps tones to --event-* variables so the palette can be swapped in one place.
Colour is never the only signal: each row also carries an icon and a text label.
"""
from __future__ import annotations

import csv
import json
from datetime import date

from django.core.paginator import Paginator
from django.http import HttpResponse
from django.utils import timezone

from .utils import csv_safe

TONE_ICONS = {"danger": "!", "success": "✓", "accent": "★", "info": "i", "muted": "·"}
TONE_NAMES = {"danger": "Violation / lock", "success": "Unlock / recovery", "accent": "Recovery issued / auto-submit", "info": "Admin action", "muted": "Routine"}

# action -> (label, tone). Unknown actions fall back to the raw action name, tone "info".
ADMIN_ACTIONS = {
    "staff.login": ("Login", "muted"),
    "staff.create": ("Faculty account created", "info"),
    "staff.activate": ("Account activated", "info"),
    "staff.deactivate": ("Account deactivated", "info"),
    "staff.password_reset": ("Password reset", "info"),
    "college.settings": ("Settings changed", "info"),
    "class.create": ("Class created", "info"),
    "class.update": ("Class changed", "info"),
    "class.delete": ("Class deleted", "info"),
    "department.create": ("Department created", "info"),
    "department.update": ("Department changed", "info"),
    "department.delete": ("Department deleted", "info"),
    "subject.create": ("Subject created", "info"),
    "subject.update": ("Subject changed", "info"),
    "subject.delete": ("Subject deleted", "info"),
    "labpc.authorise": ("Lab PC authorised", "success"),
    "labpc.revoke": ("Lab PC revoked", "danger"),
    "labpc.update": ("Lab PC changed", "info"),
    "permission.grant": ("Exam permission granted", "info"),
    "permission.revoke": ("Exam permission removed", "info"),
    "student.create": ("Student added", "info"),
    "student.update": ("Student changed", "info"),
    "student.import": ("Students imported", "info"),
    "question.create": ("Question added", "info"),
    "question.update": ("Question changed", "info"),
    "question.delete": ("Question deleted", "info"),
    "question.import": ("Questions imported", "info"),
    "exam.create": ("Exam created", "info"),
    "exam.update": ("Exam changed", "info"),
    "exam.publish": ("Exam published", "info"),
    "exam.close": ("Exam closed", "info"),
    "exam.results_published": ("Results published", "info"),
    "exam.results_hidden": ("Results hidden", "info"),
    "exam.results_export": ("Results exported", "muted"),
    "attempt.unlock": ("Unlocked", "success"),
    "attempt.allow_move": ("Allowed move to another PC", "info"),
    "attempt.allow_unverified": ("Allowed unverified device", "info"),
    "attempt.extend": ("Extended time", "info"),
    "attempt.force_submit": ("Force submit", "accent"),
    "attempt.recovery_code": ("Recovery code issued", "accent"),
    "audit.export": ("Audit log exported", "muted"),
}


def admin_label(action: str) -> tuple[str, str]:
    return ADMIN_ACTIONS.get(action, (action, "info"))


def student_tone(event) -> str:
    from exams.models import StudentEvent as E

    kind = event.kind
    if kind in (E.Kind.VIOLATION, E.Kind.LOCKED, E.Kind.RECOVERY_FAILED):
        # A violation recorded before the start (or a duplicate) is shown, but not as a danger.
        if kind == E.Kind.VIOLATION and ("not counted" in event.detail):
            return "muted"
        return "danger"
    if kind in (E.Kind.UNLOCKED, E.Kind.RECOVERY_USED):
        return "success"
    if kind in (E.Kind.AUTO_SUBMIT, E.Kind.FINAL_SUBMIT):
        return "accent"
    if kind in (E.Kind.SIGNIN_REFUSED, E.Kind.WARNING_ACK_LATE, E.Kind.FINAL_WARNING_ACK):
        return "info"
    return "muted"


def student_label(event) -> str:
    from exams.models import Violation

    if event.kind == "violation" and event.subkind in Violation.Kind.values:
        return "Violation: " + Violation.Kind(event.subkind).label
    return event.get_kind_display()


def _parse_date(text):
    try:
        return date.fromisoformat((text or "").strip())
    except ValueError:
        return None


def _filters(request, college):
    from academics.models import ClassGroup
    from exams.models import Exam

    g = request.GET
    f = {
        "exam": None, "class": None, "roll": (g.get("roll") or "").strip()[:40], "type": (g.get("type") or "").strip()[:64],
        "from": _parse_date(g.get("from")), "to": _parse_date(g.get("to")),
    }
    if (g.get("exam") or "").isdigit():
        f["exam"] = Exam.objects.filter(college=college, pk=int(g["exam"])).first()
    if (g.get("class") or "").isdigit():
        f["class"] = ClassGroup.objects.filter(college=college, pk=int(g["class"])).first()
    return f


def _date_range(qs, f):
    if f["from"]:
        qs = qs.filter(created_at__date__gte=f["from"])
    if f["to"]:
        qs = qs.filter(created_at__date__lte=f["to"])
    return qs


def admin_queryset(college, f):
    from academics.models import Student

    from .models import AuditLog

    qs = AuditLog.objects.filter(college=college).select_related("actor")
    if f["exam"]:
        qs = qs.filter(detail__exam=f["exam"].pk)
    if f["class"]:
        rolls = list(Student.objects.filter(college=college, class_group=f["class"]).values_list("roll_no", flat=True))
        qs = qs.filter(detail__roll_no__in=rolls) if rolls else qs.none()
    if f["roll"]:
        qs = qs.filter(detail__roll_no__iexact=f["roll"])
    if f["type"]:
        qs = qs.filter(action=f["type"])
    return _date_range(qs, f).order_by("-created_at", "-id")


def student_queryset(college, f):
    from exams.models import StudentEvent

    qs = StudentEvent.objects.filter(college=college).select_related("exam", "student__class_group", "actor")
    if f["exam"]:
        qs = qs.filter(exam=f["exam"])
    if f["class"]:
        qs = qs.filter(student__class_group=f["class"])
    if f["roll"]:
        qs = qs.filter(student__roll_no__iexact=f["roll"])
    if f["type"]:
        if f["type"].startswith("violation:"):
            qs = qs.filter(kind="violation", subkind=f["type"].split(":", 1)[1])
        else:
            qs = qs.filter(kind=f["type"])
    return _date_range(qs, f).order_by("-created_at", "-id")


def admin_type_choices():
    return [(k, v[0]) for k, v in ADMIN_ACTIONS.items()]


def student_type_choices():
    from exams.models import StudentEvent, Violation

    out = [(k, label) for k, label in StudentEvent.Kind.choices]
    out += [(f"violation:{k}", f"Violation: {label}") for k, label in Violation.Kind.choices]
    return out


def _querystring(request) -> str:
    q = request.GET.copy()
    q.pop("page", None)
    q.pop("export", None)
    return q.urlencode()


def _when(dt) -> str:
    return timezone.localtime(dt).strftime("%d %b %Y %H:%M:%S")


def _detail_text(detail) -> str:
    if not detail:
        return ""
    if isinstance(detail, dict):
        return "; ".join(f"{k}: {v if not isinstance(v, (dict, list)) else json.dumps(v)}" for k, v in detail.items())
    return str(detail)


def admin_rows(entries):
    for e in entries:
        label, tone = admin_label(e.action)
        yield {"e": e, "label": label, "tone": tone, "icon": TONE_ICONS[tone], "detail": _detail_text(e.detail)}


def student_rows(events):
    for ev in events:
        tone = student_tone(ev)
        yield {"e": ev, "label": student_label(ev), "tone": tone, "icon": TONE_ICONS[tone]}


def context(request, college, view: str) -> dict:
    from academics.models import ClassGroup
    from exams.models import Exam

    f = _filters(request, college)
    qs = admin_queryset(college, f) if view == "admin" else student_queryset(college, f)
    page = Paginator(qs, 50).get_page(request.GET.get("page"))
    rows = list(admin_rows(page) if view == "admin" else student_rows(page))
    return {
        "view": view,
        "page": page,
        "rows": rows,
        "f": f,
        "exams": Exam.objects.filter(college=college).order_by("-starts_at")[:200],
        "classes": ClassGroup.objects.filter(college=college).order_by("name"),
        "types": admin_type_choices() if view == "admin" else student_type_choices(),
        "qs": _querystring(request),
        "tones": [(t, TONE_ICONS[t], TONE_NAMES[t]) for t in ("danger", "success", "accent", "info", "muted")],
    }


def export_csv(request, college, view: str) -> HttpResponse:
    f = _filters(request, college)
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="audit-{view}-{timezone.localdate():%Y%m%d}.csv"'
    writer = csv.writer(response)
    if view == "admin":
        writer.writerow(["when_ist", "who", "action", "label", "target", "detail", "ip"])
        for r in admin_rows(admin_queryset(college, f)[:50000]):
            e = r["e"]
            writer.writerow([csv_safe(v) for v in (_when(e.created_at), e.actor.username if e.actor else "", e.action, r["label"], e.target, r["detail"], e.ip or "")])
    else:
        writer.writerow(["when_ist", "exam", "class", "roll_no", "name", "event", "type", "detail", "by", "ip"])
        for r in student_rows(student_queryset(college, f)[:50000]):
            e = r["e"]
            klass = e.student.class_group.name if e.student.class_group_id else ""
            writer.writerow([csv_safe(v) for v in (
                _when(e.created_at), e.exam.title, klass, e.student.roll_no, e.student.name, r["label"], e.kind + (":" + e.subkind if e.subkind else ""),
                e.detail, e.actor.username if e.actor else "", e.ip or "",
            )])
    return response
