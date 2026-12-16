"""Audit log split: admin activity vs student activity, filters, colour tones, CSV export."""
import csv
import io
import re
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.test import Client
from django.utils import timezone

from academics.models import ClassGroup, Student
from accounts.models import AuditLog, College, Role, User
from exams.models import StudentEvent
from exams.tests.helpers import TEST_PASSWORD, ExamDeskTestCase


class AuditViewTests(ExamDeskTestCase):
    def setUp(self):
        super().setUp()
        self.adm = Client()
        self.adm.force_login(self.admin)
        self.fac = Client()
        self.fac.force_login(self.faculty)
        # Student side: sign-in, a lock, an unlock, an auto-submit, a recovery code issued and used.
        self.signin()
        self.post_json("/exam/api/violation/", {"kind": "tab_switch", "detail": "page hidden"})
        act = f"/staff/exams/{self.exam.pk}/students/{self.student.pk}/action/"
        self.fac.post(act, {"action": "unlock"})
        StudentEvent.objects.update(created_at=timezone.now() - timedelta(seconds=30))
        from exams.models import Violation

        Violation.objects.update(created_at=timezone.now() - timedelta(seconds=30))
        self.post_json("/exam/api/violation/", {"kind": "fullscreen_exit"})
        self.fac.post(f"/staff/exams/{self.exam.pk}/students/{self.student.pk}/recovery/", {"reason": "power cut"})
        AuditLog.objects.create(college=self.college, actor=self.admin, action="staff.login", target="alpha_admin")
        AuditLog.objects.create(college=self.college, actor=self.admin, action="exam.publish", target="Unit test", detail={"exam": self.exam.pk})

    def test_admin_activity_tones_and_labels(self):
        body = self.adm.get("/college/audit/").content.decode()
        self.assertIn("Admin activity", body)
        rows = re.findall(r'<tr class="ev-row ev-(\w+)"(.*?)</tr>', body, re.S)
        tones = {}
        for tone, html in rows:
            label = re.search(r'<span class="status[^"]*">([^<]+)</span>', html).group(1)
            tones[label] = tone
        self.assertEqual(tones["Recovery code issued"], "accent")
        self.assertEqual(tones["Unlocked"], "success")
        self.assertEqual(tones["Exam published"], "info")
        self.assertEqual(tones["Login"], "muted")
        self.assertIn("power cut", body)  # the reason is shown
        self.assertNotIn("Violation: Switched tab", body)  # student events are not here

    def test_student_activity_tones_and_labels(self):
        body = self.adm.get("/college/audit/students/").content.decode()
        self.assertIn("Student activity", body)
        self.assertIn('class="ev-row ev-danger"', body)  # violation / lock
        self.assertIn('class="ev-row ev-success"', body)  # unlock
        self.assertIn('class="ev-row ev-accent"', body)  # auto-submit
        self.assertIn('class="ev-row ev-muted"', body)  # sign-in
        for label in ("Violation: Switched tab or window", "Exam locked", "Unlocked", "Auto-submitted (violations)", "Signed in (attendance)"):
            self.assertIn(label, body)
        self.assertIn("unlocked by alpha_fac", body)
        # Colour is never the only signal: every event is a status label with its text.
        self.assertIn('<span class="status danger">Exam locked</span>', body)

    def test_student_events_newest_first(self):
        events = list(StudentEvent.objects.filter(college=self.college).order_by("-created_at", "-id"))
        body = self.adm.get("/college/audit/students/").content.decode()
        first = events[0].get_kind_display()
        last = events[-1].get_kind_display()
        self.assertLess(body.index(first), body.rindex(last))
        self.assertEqual(events[0].kind, StudentEvent.Kind.AUTO_SUBMIT)

    def test_student_filters(self):
        other_group = ClassGroup.objects.create(college=self.college, name="CS-B")
        other = Student.objects.create(college=self.college, roll_no="B001", name="Other Class", class_group=other_group)
        StudentEvent.objects.create(college=self.college, exam=self.exam, student=other, kind="signin", detail="other")
        base = "/college/audit/students/"
        self.assertEqual(self.adm.get(base, {"class": other_group.pk}).context["page"].paginator.count, 1)
        self.assertEqual(self.adm.get(base, {"roll": "b001"}).context["page"].paginator.count, 1)
        n_mine = StudentEvent.objects.filter(student=self.student).count()
        self.assertEqual(self.adm.get(base, {"roll": self.student.roll_no}).context["page"].paginator.count, n_mine)
        self.assertEqual(self.adm.get(base, {"type": "violation:tab_switch"}).context["page"].paginator.count, 1)
        self.assertEqual(self.adm.get(base, {"type": "auto_submit"}).context["page"].paginator.count, 1)
        other_exam = self.make_exam(title="Other exam")
        self.assertEqual(self.adm.get(base, {"exam": other_exam.pk}).context["page"].paginator.count, 0)
        self.assertGreater(self.adm.get(base, {"exam": self.exam.pk}).context["page"].paginator.count, 3)
        today = timezone.localdate()
        self.assertEqual(self.adm.get(base, {"from": (today + timedelta(days=1)).isoformat()}).context["page"].paginator.count, 0)
        self.assertGreater(self.adm.get(base, {"from": today.isoformat(), "to": today.isoformat()}).context["page"].paginator.count, 0)

    def test_admin_filters(self):
        base = "/college/audit/"
        self.assertEqual(self.adm.get(base, {"type": "attempt.recovery_code"}).context["page"].paginator.count, 1)
        self.assertEqual(self.adm.get(base, {"roll": self.student.roll_no}).context["page"].paginator.count, 2)  # unlock + code
        self.assertEqual(self.adm.get(base, {"exam": self.exam.pk}).context["page"].paginator.count, 3)
        self.assertEqual(self.adm.get(base, {"class": self.group.pk}).context["page"].paginator.count, 2)

    def test_csv_export_with_formula_protection(self):
        self.student.name = "=HYPERLINK(\"http://x\")"
        self.student.save()
        res = self.adm.get("/college/audit/students/", {"export": "csv", "type": "auto_submit"})
        self.assertEqual(res["Content-Type"], "text/csv; charset=utf-8")
        rows = list(csv.reader(io.StringIO(res.content.decode())))
        self.assertEqual(rows[0][:4], ["when_ist", "exam", "class", "roll_no"])
        self.assertEqual(len(rows), 2)
        self.assertTrue(rows[1][4].startswith("'="))
        res = self.adm.get("/college/audit/", {"export": "csv"})
        rows = list(csv.reader(io.StringIO(res.content.decode())))
        self.assertIn("attempt.recovery_code", [r[2] for r in rows])
        self.assertTrue(AuditLog.objects.filter(action="audit.export").exists())

    def test_permissions_and_tenant_isolation(self):
        for url in ("/college/audit/", "/college/audit/students/"):
            self.assertEqual(self.fac.get(url).status_code, 403)
            self.assertEqual(Client().get(url).status_code, 302)
        beta = College.objects.create(name="Beta College")
        beta_admin = User.objects.create_user("beta_admin", password=TEST_PASSWORD, college=beta, role=Role.ADMIN)
        c = Client()
        c.force_login(beta_admin)
        self.assertEqual(c.get("/college/audit/students/").context["page"].paginator.count, 0)
        self.assertEqual(c.get("/college/audit/students/", {"exam": self.exam.pk}).context["page"].paginator.count, 0)
        self.assertNotIn("Recovery code issued</span>", c.get("/college/audit/").content.decode().split("Colour key")[-1])

    def test_tone_variables_defined_for_both_themes(self):
        css = (Path(settings.BASE_DIR) / "static/css/app.css").read_text(encoding="utf-8")
        for var in ("--event-danger", "--event-success", "--event-accent", "--event-info", "--event-muted"):
            self.assertIn(var + ":", css)
        dark = css[css.index('[data-theme="dark"] {'):]
        self.assertIn("--event-", dark[: dark.index("}")])


class AuditRowContentTests(AuditViewTests):
    """Each row reads as a complete entry: actor, target, reason, outcome, origin, all fields."""

    def row(self, rows, label):
        return next(r for r in rows if r["label"] == label)

    def test_student_rows_have_full_context(self):
        rows = self.adm.get("/college/audit/students/").context["rows"]
        v = self.row(rows, "Violation: Switched tab or window")
        self.assertEqual(v["actor"], self.student.name)
        self.assertIn(self.student.roll_no, v["actor_sub"])
        self.assertIn("CS-A", v["actor_sub"])
        self.assertIn(self.exam.code, v["target"])
        self.assertIn("page hidden", v["reason"])
        self.assertEqual(v["outcome"], "Exam locked")
        unlocked = self.row(rows, "Unlocked")
        self.assertIn("unlocked by alpha_fac", unlocked["outcome"])
        sub = self.row(rows, "Auto-submitted (violations)")
        self.assertEqual(sub["reason"], "Violation limit")
        self.assertRegex(sub["outcome"], r"Submitted with \d+/10 answered")
        signin = self.row(rows, "Signed in (attendance)")
        self.assertTrue(signin["origin"])  # the IP
        self.assertTrue(signin["fields"])
        body = self.adm.get("/college/audit/students/").content.decode()
        self.assertIn("All fields", body)
        self.assertIn("Reason:", body)
        self.assertIn("Outcome:", body)

    def test_admin_rows_have_full_context(self):
        rows = self.adm.get("/college/audit/").context["rows"]
        rc = self.row(rows, "Recovery code issued")
        self.assertEqual(rc["actor"], "alpha_fac")
        self.assertIn("Faculty", rc["actor_sub"])
        self.assertIn(self.exam.code, rc["target"])
        self.assertIn(self.student.name, rc["target"])
        self.assertEqual(rc["reason"], "power cut")
        self.assertIn("valid until", rc["outcome"])
        unlock = self.row(rows, "Unlocked")
        self.assertIn("unlocked", unlock["outcome"])
        self.adm.post("/college/settings/", {"allowed_networks": "10.0.0.0/8", "axondesk_tenant_ids": "", "violation_policy": "lock_lock_submit"})
        rows = self.adm.get("/college/audit/").context["rows"]
        settings_row = self.row(rows, "Settings changed")
        self.assertIn("violation policy: lock_then_submit → lock_lock_submit", settings_row["outcome"])
        self.assertIn("College admin", settings_row["actor_sub"])

    def test_identical_consecutive_entries_are_grouped_but_exported_in_full(self):
        for _ in range(4):
            AuditLog.objects.create(college=self.college, actor=self.admin, action="staff.login", target="alpha_admin")
        rows = self.adm.get("/college/audit/").context["rows"]
        logins = [r for r in rows if r["e"].action == "staff.login"]
        self.assertEqual(logins[0]["count"], 4)  # the setUp login is not adjacent
        csv_rows = list(csv.reader(io.StringIO(self.adm.get("/college/audit/", {"export": "csv"}).content.decode())))
        self.assertEqual(sum(1 for r in csv_rows if r[2] == "staff.login"), 5)
        self.assertIn("outcome", csv_rows[0])
        self.assertIn("reason", csv_rows[0])
