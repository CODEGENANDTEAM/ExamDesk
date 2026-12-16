from datetime import timedelta

from django.test import Client
from django.utils import timezone

from accounts.models import ViolationPolicy
from exams import services
from exams.models import Attempt, Violation

from .helpers import ExamDeskTestCase


class ViolationPolicyTests(ExamDeskTestCase):
    def setUp(self):
        super().setUp()
        self.signin()
        self.attempt = self.attempt_for()

    def report(self, kind="tab_switch"):
        return self.post_json("/exam/api/violation/", {"kind": kind, "detail": "test"})

    def age_violations(self, seconds=5):
        Violation.objects.filter(attempt=self.attempt).update(created_at=timezone.now() - timedelta(seconds=seconds))

    def unlock(self):
        self.client_fac = Client()
        self.client_fac.force_login(self.faculty)
        res = self.client_fac.post(f"/staff/exams/{self.exam.pk}/students/{self.student.pk}/action/", {"action": "unlock"})
        self.assertEqual(res.status_code, 200, res.content)

    def test_default_lock_then_submit(self):
        res = self.report().json()
        self.assertEqual(res["status"], "locked")
        self.assertEqual(res["violations"], 1)
        self.assertEqual(res["violation_limit"], 2)
        # Locked: answering is refused.
        self.assertEqual(self.post_json("/exam/api/answer/", {"position": 1, "choice": 0}).status_code, 423)
        self.assertEqual(self.client.get("/exam/api/q/1/").status_code, 423)
        self.age_violations()
        self.unlock()
        self.attempt.refresh_from_db()
        self.assertEqual(self.attempt.status, Attempt.Status.IN_PROGRESS)
        self.assertEqual(self.post_json("/exam/api/answer/", {"position": 1, "choice": 0}).status_code, 200)
        res = self.report("fullscreen_exit").json()
        self.assertEqual(res["status"], "submitted")
        self.attempt.refresh_from_db()
        self.assertEqual(self.attempt.submit_reason, Attempt.SubmitReason.VIOLATIONS)
        self.assertEqual(self.attempt.score, self.attempt.items.filter(selected__is_correct=True).count())

    def test_lock_lock_submit(self):
        self.college.violation_policy = ViolationPolicy.LOCK_LOCK_SUBMIT
        self.college.save()
        self.assertEqual(self.report().json()["status"], "locked")
        self.age_violations()
        self.unlock()
        res = self.report("copy_attempt").json()
        self.assertEqual(res["status"], "locked")
        self.assertEqual(res["violations"], 2)
        self.assertEqual(res["violation_limit"], 3)
        self.age_violations()
        self.unlock()
        res = self.report("devtools").json()
        self.assertEqual(res["status"], "submitted")
        # Final is absolute: faculty cannot unlock it.
        res = self.client_fac.post(f"/staff/exams/{self.exam.pk}/students/{self.student.pk}/action/", {"action": "unlock"})
        self.assertEqual(res.status_code, 409)
        self.attempt.refresh_from_db()
        self.assertEqual(self.attempt.status, Attempt.Status.SUBMITTED)

    def test_duplicate_within_two_seconds_counts_once(self):
        self.report("window_blur")
        res = self.report("tab_switch").json()
        self.assertEqual(res["violations"], 1)
        self.assertEqual(res["status"], "locked")
        kinds = list(self.attempt.violations.order_by("created_at").values_list("action", flat=True))
        self.assertEqual(kinds, [Violation.Action.LOCKED, Violation.Action.DUPLICATE])

    def test_duplicate_window_does_not_eat_later_violations(self):
        self.report()
        self.age_violations(3)
        self.unlock()
        self.assertEqual(self.report().json()["status"], "submitted")

    def test_violations_while_locked_are_recorded_not_counted(self):
        self.report()
        self.age_violations()
        res = self.report("tab_switch").json()
        self.assertEqual(res["status"], "locked")
        self.assertEqual(res["violations"], 1)
        self.assertEqual(self.attempt.violations.filter(action=Violation.Action.WHILE_LOCKED).count(), 1)

    def test_unknown_kind_rejected(self):
        self.assertEqual(self.report("bogus").status_code, 400)
        self.attempt.refresh_from_db()
        self.assertEqual(self.attempt.violation_count, 0)

    def test_student_cannot_submit_while_locked(self):
        self.report()
        self.assertEqual(self.post_json("/exam/api/submit/").status_code, 423)

    def test_faculty_cannot_change_policy(self):
        c = Client()
        c.force_login(self.faculty)
        res = c.post("/college/settings/", {"violation_policy": ViolationPolicy.LOCK_LOCK_SUBMIT, "allowed_networks": "", "axondesk_tenant_ids": ""})
        self.assertEqual(res.status_code, 403)
        self.college.refresh_from_db()
        self.assertEqual(self.college.violation_policy, ViolationPolicy.LOCK_THEN_SUBMIT)

    def test_admin_can_change_policy_and_it_is_audited(self):
        c = Client()
        c.force_login(self.admin)
        res = c.post("/college/settings/", {"violation_policy": ViolationPolicy.LOCK_LOCK_SUBMIT, "allowed_networks": "", "axondesk_tenant_ids": ""})
        self.assertEqual(res.status_code, 302)
        self.college.refresh_from_db()
        self.assertEqual(self.college.violation_policy, ViolationPolicy.LOCK_LOCK_SUBMIT)
        self.assertTrue(self.college.audit_logs.filter(action="college.settings").exists())

    def test_lock_sends_live_alert(self):
        from unittest import mock

        sent = []
        with mock.patch("exams.broadcast._send", side_effect=lambda exam_id, msg: sent.append(msg)):
            with self.captureOnCommitCallbacks(execute=True):
                services.record_violation(self.attempt, "tab_switch")
        types = [m["type"] for m in sent]
        self.assertIn("monitor.alert", types)
        self.assertIn("monitor.row", types)
        row = [m for m in sent if m["type"] == "monitor.row"][-1]["row"]
        self.assertEqual(row["status"], "locked")
