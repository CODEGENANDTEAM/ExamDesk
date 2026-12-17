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
    "students.import": ("Students imported", "info"),
    "question.create": ("Question added", "info"),
    "question.update": ("Question changed", "info"),
    "question.delete": ("Question deleted", "info"),
    "question.import": ("Questions imported", "info"),
    "questions.import": ("Questions imported", "info"),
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
    "attempt.proctoring_view": ("Viewed camera snapshots", "muted"),
    "audit.export": ("Audit log exported", "muted"),
    "upload.create": ("Submission created", "info"),
    "upload.update": ("Submission changed", "info"),
    "upload.publish": ("Submission published", "info"),
    "upload.close": ("Submission closed", "info"),
    "upload.template_add": ("Template file added", "info"),
    "upload.template_remove": ("Template file removed", "info"),
    "upload.recheck": ("Copy check re-run", "muted"),
    "upload.review": ("Flagged pair reviewed", "accent"),
    "upload.results_export": ("Copy-check results exported", "muted"),
    "upload.submit": ("Document submitted", "muted"),
    "upload.refused": ("Upload refused", "danger"),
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
    if kind in (E.Kind.SIGNIN_REFUSED, E.Kind.WARNING_ACK_LATE, E.Kind.FINAL_WARNING_ACK, E.Kind.CAMERA_LOST):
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

    qs = AuditLog.objects.filter(college=college).select_related("actor", "college")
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

    qs = StudentEvent.objects.filter(college=college).select_related("exam__college", "student__class_group", "actor", "attempt")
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


# ------------------------------------------------------------------ readable rows
# Every row is a complete sentence with: when, actor, action, target, reason, outcome and
# where it came from, plus every stored field for the expandable panel. Consecutive
# identical entries (e.g. repeated logins, duplicate blur reports) are grouped.

ROLE_TEXT = {"admin": "College admin", "faculty": "Faculty"}
ADMIN_OUTCOME = {
    "attempt.unlock": "Exam locked → unlocked; the student can continue",
    "attempt.allow_move": "The student may sign in on another PC; the current PC loses the seat",
    "attempt.allow_unverified": "Lab-PC verification waived for this student in this exam",
    "attempt.force_submit": "Attempt submitted by the invigilator (final)",
    "exam.publish": "Published; sign-in code issued",
    "exam.close": "Examination closed; unfinished attempts submitted",
    "exam.results_published": "Results and correct answers visible to students",
    "exam.results_hidden": "Results withdrawn from students",
    "staff.deactivate": "Account can no longer sign in",
    "staff.activate": "Account can sign in again",
    "labpc.authorise": "PC may sit examinations",
    "labpc.revoke": "PC refused at sign-in while authorised-only is on",
    "attempt.proctoring_view": "Camera snapshots and the proctoring timeline were shown",
    "upload.publish": "Open for uploads; submission code issued",
    "upload.close": "Uploads closed; final copy check queued",
    "upload.template_add": "Its content is ignored in every comparison",
    "upload.template_remove": "Its content counts again in comparisons",
    "upload.recheck": "Every submission queued for a new copy check",
}


def _actor_admin(e):
    if not e.actor:
        return "System", ""
    name = e.actor.get_full_name() or e.actor.username
    return name, f"{e.actor.username} · {ROLE_TEXT.get(e.actor.role, 'Platform')}"


def _fmt_value(v):
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False)
    return "" if v is None else str(v)


class _Lookups:
    """Per-page caches so a page of 50 rows costs a handful of queries."""

    def __init__(self, college):
        self.college = college
        self._exams, self._students = {}, {}

    def exam(self, pk):
        from exams.models import Exam

        if pk not in self._exams:
            self._exams[pk] = Exam.objects.filter(college=self.college, pk=pk).first() if pk else None
        return self._exams[pk]

    def student(self, roll):
        from academics.models import Student

        if roll not in self._students:
            self._students[roll] = Student.objects.filter(college=self.college, roll_no=roll).select_related("class_group").first() if roll else None
        return self._students[roll]


def describe_admin(e, look: _Lookups) -> dict:
    label, tone = admin_label(e.action)
    actor, actor_sub = _actor_admin(e)
    d = e.detail if isinstance(e.detail, dict) else {}
    target = e.target
    exam = look.exam(d.get("exam")) if isinstance(d.get("exam"), int) else None
    student = look.student(d.get("roll_no")) if d.get("roll_no") else None
    if exam is not None:
        target = f"{exam.title}" + (f" ({exam.code})" if exam.code else "")
        if student is not None:
            klass = f", {student.class_group.name}" if student.class_group_id else ""
            target += f" · {student.name} ({student.roll_no}{klass})"
    reason = d.get("reason", "")
    outcome = ADMIN_OUTCOME.get(e.action, "")
    if e.action == "attempt.extend" and d.get("minutes"):
        outcome = f"Deadline extended by {d['minutes']} min"
    elif e.action == "attempt.recovery_code":
        outcome = f"One-time code issued (status {d.get('status', '')}), valid until {d.get('expires', '')} IST"
    elif e.action == "college.settings" and isinstance(d.get("changes"), dict):
        parts = [f"{k.replace('_', ' ')}: {_fmt_value(v.get('from')) or '(empty)'} → {_fmt_value(v.get('to')) or '(empty)'}" for k, v in d["changes"].items() if isinstance(v, dict)]
        outcome = "; ".join(parts) or "No change"
    elif e.action.endswith(".import"):
        outcome = ", ".join(f"{v} {k}" for k, v in d.items() if isinstance(v, int)) or outcome
    elif e.action.startswith("permission.") and d.get("scope"):
        flags = [n for n, f in (("create", d.get("can_create")), ("run", d.get("can_run"))) if f]
        outcome = f"{d.get('scope')} grant" + (f": may {' and '.join(flags)}" if flags else "")
    if e.action.startswith("upload.") and d.get("assignment"):
        from uploaddesk.models import Assignment

        assignment = Assignment.objects.filter(college=look.college, pk=d["assignment"]).first() if isinstance(d.get("assignment"), int) else None
        if assignment is not None:
            target = assignment.title + (f" ({assignment.code})" if assignment.code else "")
        who = f"{student.name} ({student.roll_no})" if student is not None else (d.get("roll_no") or "A student")
        if e.action == "upload.submit":
            actor, actor_sub = (student.name, f"{student.roll_no} · Student") if student is not None else (who, "Student")
            outcome = f"Version {d.get('version')} received: {str(d.get('kind', '')).upper()}, {d.get('size', 0)} bytes, SHA-256 {str(d.get('sha256', ''))[:16]}…"
            if d.get("text") and d.get("text") != "ok":
                outcome += "; no readable text, manual review needed"
        elif e.action == "upload.refused":
            actor, actor_sub = (student.name, f"{student.roll_no} · Student") if student is not None else (who, "Student")
            outcome = f"Not allowed to upload (at {d.get('at', 'sign-in')})"
        elif e.action == "upload.review":
            outcome = f"{d.get('outcome', '')} for {d.get('roll_no', '')} and {d.get('other_roll_no', '')} (score {d.get('score', '')}%)"
        elif e.action == "upload.template_add" or e.action == "upload.template_remove":
            outcome = f"{d.get('file', '')}: {outcome}"
    if e.action == "upload.submit":
        sentence = f"{actor} submitted a document to {target}"
    elif e.action == "upload.refused":
        sentence = f"Upload refused for {actor} in {target}"
    elif e.action == "staff.login":
        sentence, target = f"{actor} signed in to ExamDesk", target or (e.actor.username if e.actor else "")
    elif e.action == "audit.export":
        sentence = f"{actor} exported the {target or 'audit'} log as CSV"
    elif e.action == "attempt.proctoring_view":
        who = f"{student.name} ({student.roll_no})" if student is not None else d.get("roll_no", "a student")
        sentence = f"{actor} viewed the camera snapshots of {who}"
        if isinstance(d.get("snapshots"), int):
            outcome = f"{d['snapshots']} snapshot(s) and the proctoring timeline were shown"
    else:
        sentence = f"{actor}: {label[:1].lower() + label[1:]}" + (f" ({target})" if target else "")
    fields = [("Action code", e.action)] + [(k.replace("_", " ").capitalize(), _fmt_value(v)) for k, v in d.items()]
    return {
        "e": e, "label": label, "tone": tone, "icon": TONE_ICONS[tone], "detail": _detail_text(e.detail),
        "actor": actor, "actor_sub": actor_sub, "target": target, "reason": reason, "outcome": outcome,
        "origin": e.ip or "", "sentence": sentence, "fields": fields, "count": 1, "last": None,
    }


def _student_actor(ev):
    s = ev.student
    klass = s.class_group.name if s.class_group_id else "no class"
    return s.name, f"{s.roll_no} · {klass}"


def describe_student(ev, look: _Lookups, extras: dict) -> dict:
    from exams.models import StudentEvent as E, Violation

    tone = student_tone(ev)
    label = student_label(ev)
    actor, actor_sub = _student_actor(ev)
    exam = ev.exam
    target = exam.title + (f" ({exam.code})" if exam.code else "")
    attempt = ev.attempt
    reason = outcome = ""
    detail = ev.detail or ""
    if ev.kind == E.Kind.VIOLATION:
        head, _, tail = detail.rpartition(" - ")
        reason = head or detail
        outcome = tail if head else ""
        sentence = f"{actor} triggered a violation: {Violation.Kind(ev.subkind).label.lower() if ev.subkind in Violation.Kind.values else ev.subkind}"
    elif ev.kind == E.Kind.SIGNIN:
        sentence = f"{actor} signed in"
        outcome = detail
    elif ev.kind == E.Kind.SIGNIN_REFUSED:
        sentence = f"Sign-in refused for {actor}"
        reason = detail
        outcome = "Not admitted"
    elif ev.kind == E.Kind.LOCKED:
        sentence = f"{actor}'s examination was locked"
        reason = detail
        outcome = "In progress → locked; answers refused until an invigilator unlocks"
    elif ev.kind == E.Kind.UNLOCKED:
        by = ev.actor.get_full_name() or ev.actor.username if ev.actor else "an invigilator"
        sentence = f"{actor}'s examination was unlocked"
        outcome = f"Locked → unlocked by {by}"
    elif ev.kind in (E.Kind.AUTO_SUBMIT, E.Kind.FINAL_SUBMIT, E.Kind.SUBMITTED):
        why, _, left = detail.partition("; ")
        sentence = f"{actor}'s examination was submitted"
        reason = why
        answered = extras.get("answered", {}).get(ev.attempt_id)
        total = attempt.total if attempt else 0
        outcome = "Submitted" + (f" with {answered}/{total} answered" if answered is not None else "") + (f"; {left}" if left else "")
    elif ev.kind == E.Kind.RECOVERY_USED:
        sentence = f"{actor} used a recovery code"
        reason = extras.get("recovery_reason", {}).get(ev.attempt_id, "")
        outcome = detail.replace("; final warning", "") + "; now on final warning" if detail else "Reopened on final warning"
    elif ev.kind == E.Kind.RECOVERY_FAILED:
        sentence = f"{actor} entered a wrong recovery code"
        outcome = detail
    elif ev.kind == E.Kind.CAMERA_CONSENT:
        sentence = f"{actor} agreed to camera proctoring and turned on the front camera"
        outcome = detail[:1].upper() + detail[1:] if detail else "Camera on"
    elif ev.kind == E.Kind.CAMERA_CHECK:
        sentence = f"{actor} passed the camera face check"
        outcome = detail[:1].upper() + detail[1:] if detail else "Face visible"
    elif ev.kind == E.Kind.CAMERA_LOST:
        sentence = f"{actor}'s camera stopped sending video"
        reason = detail
        outcome = "Recorded for the invigilator; questions pause until the camera is back"
    else:
        sentence = f"{actor}: {label.lower()}"
        outcome = detail
    origin = ev.ip or ""
    if attempt is not None:
        if exam.mobile_proctored:
            pc = f"phone ({attempt.pc_host}, not verified)" if attempt.pc_host else "phone"
        else:
            pc = f"lab PC {attempt.pc_host} (verified)" if attempt.device_verified and attempt.pc_host else ("lab PC not verified" if exam.requires_attestation else "")
        if pc:
            origin = f"{origin} · {pc}" if origin else pc
    fields = [("Event", ev.kind + (":" + ev.subkind if ev.subkind else "")), ("Stored detail", detail), ("Examination", target),
              ("Student", f"{actor} ({actor_sub})")]
    if ev.actor:
        fields.append(("By", ev.actor.username))
    if attempt is not None:
        fields += [("Attempt status now", attempt.get_status_display()), ("Counted violations", str(attempt.violation_count)),
                   ("Signed in from", attempt.signin_ip or "")]
    return {
        "e": ev, "label": label, "tone": tone, "icon": TONE_ICONS[tone], "actor": actor, "actor_sub": actor_sub,
        "target": target, "reason": reason, "outcome": outcome, "origin": origin, "sentence": sentence,
        "fields": fields, "count": 1, "last": None, "detail": detail,
    }


def _group(rows, key):
    """Collapse consecutive identical entries (newest first) into one row with a count."""
    out = []
    for r in rows:
        k = key(r)
        if out and out[-1]["_key"] == k:
            out[-1]["count"] += 1
            out[-1]["last"] = r["e"].created_at  # the oldest of the run
            continue
        r["_key"] = k
        out.append(r)
    return out


def admin_rows(entries, college=None):
    entries = list(entries)
    look = _Lookups(college or (entries[0].college if entries else None))
    rows = [describe_admin(e, look) for e in entries]
    return _group(rows, lambda r: (r["e"].action, r["e"].actor_id, r["e"].target, r["reason"], r["outcome"]))


def _student_extras(events):
    from django.db.models import Count, Q

    from exams.models import Attempt, RecoveryCode

    ids = {ev.attempt_id for ev in events if ev.attempt_id}
    answered = dict(Attempt.objects.filter(pk__in=ids).annotate(n=Count("items", filter=Q(items__selected__isnull=False))).values_list("pk", "n"))
    reasons = {}
    for rc in RecoveryCode.objects.filter(attempt_id__in=ids, used_at__isnull=False).order_by("used_at"):
        reasons[rc.attempt_id] = rc.reason
    return {"answered": answered, "recovery_reason": reasons}


def student_rows(events, college=None):
    events = list(events)
    look = _Lookups(college)
    extras = _student_extras(events)
    rows = [describe_student(ev, look, extras) for ev in events]
    return _group(rows, lambda r: (r["e"].kind, r["e"].subkind, r["e"].student_id, r["e"].exam_id, r["detail"], r["tone"]))


def context(request, college, view: str) -> dict:
    from academics.models import ClassGroup
    from exams.models import Exam

    f = _filters(request, college)
    qs = admin_queryset(college, f) if view == "admin" else student_queryset(college, f)
    page = Paginator(qs, 50).get_page(request.GET.get("page"))
    rows = admin_rows(page, college) if view == "admin" else student_rows(page, college)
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
        writer.writerow(["when_ist", "who", "action", "label", "role", "target", "reason", "outcome", "detail", "ip"])
        qs = admin_queryset(college, f)[:50000]
        look = _Lookups(college)
        for chunk_start in range(0, qs.count(), 500):
            for e in qs[chunk_start:chunk_start + 500]:
                r = describe_admin(e, look)  # every entry, never grouped
                writer.writerow([csv_safe(v) for v in (
                    _when(e.created_at), e.actor.username if e.actor else "", e.action, r["label"],
                    r["actor_sub"].split(" · ")[-1] if r["actor_sub"] else "", r["target"], r["reason"], r["outcome"], r["detail"], e.ip or "",
                )])
    else:
        writer.writerow(["when_ist", "exam", "class", "roll_no", "name", "event", "type", "reason", "outcome", "origin", "detail", "by", "ip"])
        qs = student_queryset(college, f)[:50000]
        for chunk_start in range(0, qs.count(), 500):
            events = list(qs[chunk_start:chunk_start + 500])
            look, extras = _Lookups(college), _student_extras(events)
            for ev in events:
                r = describe_student(ev, look, extras)
                klass = ev.student.class_group.name if ev.student.class_group_id else ""
                writer.writerow([csv_safe(v) for v in (
                    _when(ev.created_at), ev.exam.title, klass, ev.student.roll_no, ev.student.name, r["label"],
                    ev.kind + (":" + ev.subkind if ev.subkind else ""), r["reason"], r["outcome"], r["origin"], ev.detail,
                    ev.actor.username if ev.actor else "", ev.ip or "",
                )])
    return response
