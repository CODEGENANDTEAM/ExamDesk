"""Faculty-issued one-time recovery codes and the final warning after a recovery."""
from datetime import timedelta
from unittest import mock

from django.core.cache import cache
from django.test import Client, override_settings
from django.utils import timezone

from accounts.models import AuditLog, College, Role, User, ViolationPolicy
from exams import services
from exams.models import CODE_ALPHABET, Attempt, RecoveryCode, StudentEvent, Violation

from .helpers import TEST_PASSWORD, ExamDeskTestCase
from .test_timeline import Clock


class RecoveryTestCase(ExamDeskTestCase):
    def setUp(self):
        super().setUp()
        self.signin()
        self.attempt = self.attempt_for()
        self.fac = Client()
        self.fac.force_login(self.faculty)

    def url(self, student=None, what="recovery/"):
        return f"/staff/exams/{self.exam.pk}/students/{(student or self.student).pk}/{what}"

    def issue(self, student=None, reason="Accidental Alt+Tab, confirmed by invigilator", client=None):
        return (client or self.fac).post(self.url(student), {"reason": reason})

    def code(self, student=None):
        res = self.issue(student)
        self.assertEqual(res.status_code, 200, res.content)
        return res.json()["code"]

    def recover(self, code, client=None):
        return self.post_json("/exam/api/recover/", {"code": code}, client=client)

    def violate(self, kind="tab_switch", client=None):
        Violation.objects.filter(attempt__exam=self.exam).update(created_at=timezone.now() - timedelta(seconds=10))
        return self.post_json("/exam/api/violation/", {"kind": kind, "detail": "test"}, client=client).json()

    def lock(self):
        self.assertEqual(self.violate()["status"], "locked")

    def auto_submit(self):
        self.lock()
        self.fac.post(f"/staff/exams/{self.exam.pk}/students/{self.student.pk}/action/", {"action": "unlock"})
        self.assertEqual(self.violate("fullscreen_exit")["status"], "submitted")
        self.attempt.refresh_from_db()
        self.assertEqual(self.attempt.submit_reason, Attempt.SubmitReason.VIOLATIONS)


class IssueTests(RecoveryTestCase):
    def test_only_locked_or_violation_submitted(self):
        res = self.issue()
        self.assertEqual(res.status_code, 409)
        self.assertIn("Only a locked attempt", res.json()["error"])
        self.post_json("/exam/api/submit/")  # a normal submit cannot be recovered
        self.assertEqual(self.issue().status_code, 409)

    def test_not_for_time_up_or_force_submit(self):
        services.finalize(self.attempt, Attempt.SubmitReason.TIME_UP)
        self.assertEqual(self.issue().status_code, 409)
        other = self.students[1]
        c = Client()
        self.signin(client=c, student=other)
        services.finalize(self.attempt_for(other), Attempt.SubmitReason.FACULTY)
        self.assertEqual(self.issue(other).status_code, 409)

    def test_reason_required(self):
        self.lock()
        res = self.issue(reason="   ")
        self.assertEqual(res.status_code, 400)
        self.assertFalse(RecoveryCode.objects.exists())

    def test_code_shape_hashed_and_audited(self):
        self.lock()
        res = self.issue().json()
        code = res["code"]
        self.assertEqual(len(code), 8)
        self.assertTrue(set(code) <= set(CODE_ALPHABET))
        record = RecoveryCode.objects.get()
        self.assertEqual(len(record.code_hash), 64)
        self.assertNotIn(code, record.code_hash)
        self.assertEqual(record.issued_by, self.faculty)
        self.assertAlmostEqual((record.expires_at - record.created_at).total_seconds(), 600, delta=1)
        log = AuditLog.objects.get(action="attempt.recovery_code")
        self.assertEqual(log.actor, self.faculty)
        self.assertEqual(log.detail["reason"], "Accidental Alt+Tab, confirmed by invigilator")
        self.assertEqual(log.detail["roll_no"], self.student.roll_no)
        self.assertNotIn(code, str(log.detail))  # the plain code is never stored
        self.assertTrue(res["row"]["recovery"]["pending_until"])

    def test_new_code_replaces_unused_one(self):
        self.lock()
        first = self.code()
        second = self.code()
        self.assertEqual(self.recover(first).status_code, 400)
        self.assertEqual(self.recover(second).status_code, 200)

    def test_violations_review_endpoint(self):
        self.lock()
        data = self.fac.get(self.url(what="violations/")).json()
        self.assertEqual(len(data["violations"]), 1)
        self.assertEqual(data["violations"][0]["action"], "Exam locked")
        self.assertTrue(data["row"]["recovery"]["available"])


class PermissionTests(RecoveryTestCase):
    def setUp(self):
        super().setUp()
        self.lock()

    def test_anonymous_and_student_cannot_issue(self):
        self.assertEqual(Client().post(self.url(), {"reason": "x y z"}).status_code, 302)
        self.assertEqual(self.client.post(self.url(), {"reason": "x y z"}).status_code, 302)
        self.assertEqual(Client().get(self.url(what="violations/")).status_code, 302)
        self.assertFalse(RecoveryCode.objects.exists())

    def test_other_college_gets_404(self):
        beta = College.objects.create(name="Beta College")
        beta_admin = User.objects.create_user("beta_admin", password=TEST_PASSWORD, college=beta, role=Role.ADMIN)
        c = Client()
        c.force_login(beta_admin)
        self.assertEqual(self.issue(client=c).status_code, 404)
        self.assertEqual(c.get(self.url(what="violations/")).status_code, 404)
        self.assertFalse(RecoveryCode.objects.exists())

    def test_faculty_and_admin_of_the_college_can_issue(self):
        self.assertEqual(self.issue().status_code, 200)
        admin = Client()
        admin.force_login(self.admin)
        self.assertEqual(self.issue(client=admin).status_code, 200)


class LockedRecoveryTests(RecoveryTestCase):
    def test_locked_recovery_then_final_warning_is_absolute(self):
        self.lock()
        code = self.code()
        res = self.recover(code.lower())  # case and spacing do not matter
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.json()["next"], "/exam/write/")
        self.attempt.refresh_from_db()
        self.assertEqual(self.attempt.status, Attempt.Status.IN_PROGRESS)
        self.assertTrue(self.attempt.recovered)
        self.assertEqual(self.attempt.recovered_by, self.faculty)
        self.assertIsNotNone(self.attempt.recovered_at)
        ev = self.attempt.events.get(kind=StudentEvent.Kind.RECOVERY_USED)
        self.assertEqual(ev.actor, self.faculty)
        # Final warning: questions only after acknowledging it.
        state = self.client.get("/exam/api/state/").json()
        self.assertTrue(state["final_warning"])
        self.assertFalse(state["acknowledged"])
        self.assertEqual(self.client.get("/exam/api/q/1/").status_code, 425)
        self.assertEqual(self.ack().status_code, 200)
        self.assertTrue(self.attempt.events.filter(kind=StudentEvent.Kind.FINAL_WARNING_ACK).exists())
        self.assertEqual(self.client.get("/exam/api/q/1/").status_code, 200)
        # One-time.
        self.assertEqual(self.recover(code).status_code, 400)
        # The very next violation is a final submit, whatever the policy says.
        res = self.violate("copy_attempt")
        self.assertEqual(res["status"], "submitted")
        self.attempt.refresh_from_db()
        self.assertEqual(self.attempt.submit_reason, Attempt.SubmitReason.FINAL_WARNING)
        self.assertTrue(self.attempt.events.filter(kind=StudentEvent.Kind.FINAL_SUBMIT).exists())
        # Absolute: no unlock, no second code; the monitor shows why.
        res = self.fac.post(f"/staff/exams/{self.exam.pk}/students/{self.student.pk}/action/", {"action": "unlock"})
        self.assertEqual(res.status_code, 409)
        res = self.issue()
        self.assertEqual(res.status_code, 409)
        self.assertIn("absolute", res.json()["error"])
        row = self.fac.get(f"/staff/exams/{self.exam.pk}/monitor/data/").json()["rows"][0]
        self.assertFalse(row["recovery"]["available"])
        self.assertIn("absolute", row["recovery"]["reason"])

    def test_no_second_recovery_while_on_final_warning(self):
        self.lock()
        self.recover(self.code())
        res = self.issue()
        self.assertEqual(res.status_code, 409)
        self.assertIn("Already recovered once", res.json()["error"])

    def test_lock_lock_submit_policy_also_final_after_recovery(self):
        self.college.violation_policy = ViolationPolicy.LOCK_LOCK_SUBMIT
        self.college.save()
        self.lock()
        self.recover(self.code())
        self.ack()
        self.assertEqual(self.violate()["status"], "submitted")

    def test_normal_policy_unchanged_without_recovery(self):
        self.lock()
        self.fac.post(f"/staff/exams/{self.exam.pk}/students/{self.student.pk}/action/", {"action": "unlock"})
        self.attempt.refresh_from_db()
        self.assertFalse(self.attempt.recovered)
        self.assertEqual(self.violate()["status"], "submitted")
        self.attempt.refresh_from_db()
        self.assertEqual(self.attempt.submit_reason, Attempt.SubmitReason.VIOLATIONS)

    def test_locked_page_from_another_browser(self):
        self.lock()
        other = Client()
        self.assertEqual(self.signin(client=other).json()["state"], "locked")
        page = other.get("/exam/locked/").content.decode()
        self.assertIn("Enter recovery code from your invigilator", page)
        res = self.recover(self.code(), client=other)
        self.assertEqual(res.status_code, 200)
        self.assertNotIn("next", res.json())  # the seat stays with the PC that held it
        self.attempt.refresh_from_db()
        self.assertEqual(self.attempt.status, Attempt.Status.IN_PROGRESS)


class SubmittedRecoveryTests(RecoveryTestCase):
    def setUp(self):
        super().setUp()
        self.clock = Clock(timezone.now())
        patcher = mock.patch("django.utils.timezone.now", self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_reopened_with_time_left_at_submission(self):
        self.auto_submit()
        left_at_submit = int((self.attempt.deadline - self.attempt.submitted_at).total_seconds())
        page = self.client.get("/exam/done/").content.decode()
        self.assertIn("Enter recovery code from your invigilator", page)
        code = self.code()
        self.clock.set(self.clock.at + timedelta(minutes=4))
        res = self.recover(code)
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.json()["next"], "/exam/write/")
        self.attempt.refresh_from_db()
        self.assertEqual(self.attempt.status, Attempt.Status.IN_PROGRESS)
        self.assertIsNone(self.attempt.score)
        self.assertEqual(self.attempt.seconds_left(), left_at_submit)
        self.assertEqual(self.attempt.page_loads, 0)  # reopening the exam page is not a reload
        self.assertEqual(self.client.get("/exam/write/").status_code, 200)
        self.client.get("/exam/api/state/?boot=1")
        self.attempt.refresh_from_db()
        self.assertEqual(self.attempt.violations.filter(kind="page_reload").count(), 0)
        # A later time extension keeps the restored time.
        services.extend_time(self.attempt, 5)
        self.attempt.refresh_from_db()
        self.assertEqual(self.attempt.seconds_left(), left_at_submit + 300)

    def test_remaining_time_capped_by_exam_end(self):
        self.auto_submit()
        code = self.code()
        end = self.clock.at + timedelta(minutes=3)
        type(self.exam).objects.filter(pk=self.exam.pk).update(ends_at=end)
        self.clock.set(self.clock.at + timedelta(minutes=1))
        self.assertEqual(self.recover(code).status_code, 200)
        self.attempt.refresh_from_db()
        self.assertEqual(self.attempt.deadline, end)
        self.assertEqual(self.attempt.seconds_left(), 120)

    def test_no_time_left_blocks_issue(self):
        self.auto_submit()
        type(self.exam).objects.filter(pk=self.exam.pk).update(ends_at=self.clock.at + timedelta(seconds=10))
        res = self.issue()
        self.assertEqual(res.status_code, 409)
        self.assertIn("No exam time", res.json()["error"])

    def test_expired_code(self):
        self.auto_submit()
        code = self.code()
        self.clock.set(self.clock.at + timedelta(minutes=10, seconds=1))
        self.assertEqual(self.recover(code).status_code, 400)
        self.attempt.refresh_from_db()
        self.assertEqual(self.attempt.status, Attempt.Status.SUBMITTED)

    def test_signed_in_again_same_browser_gets_seat_back(self):
        self.auto_submit()
        self.assertEqual(self.signin().json()["state"], "submitted")  # drops the seat, keeps the browser token
        res = self.recover(self.code())
        self.assertEqual(res.json()["next"], "/exam/write/")
        self.assertEqual(self.client.get("/exam/write/").status_code, 200)


class WrongCodeTests(RecoveryTestCase):
    def test_five_wrong_tries_invalidate_the_code(self):
        self.lock()
        code = self.code()
        wrong = "AAAAAAAA" if code != "AAAAAAAA" else "CCCCCCCC"
        for i in range(4):
            res = self.recover(wrong)
            self.assertEqual(res.json()["error"], "invalid_code")
        res = self.recover(wrong)
        self.assertEqual(res.json()["error"], "exhausted")
        record = RecoveryCode.objects.get()
        self.assertEqual(record.failed_tries, 5)
        self.assertIsNotNone(record.invalidated_at)
        self.assertEqual(self.recover(code).status_code, 400)
        self.attempt.refresh_from_db()
        self.assertEqual(self.attempt.status, Attempt.Status.LOCKED)
        self.assertEqual(self.attempt.events.filter(kind=StudentEvent.Kind.RECOVERY_FAILED).count(), 5)

    def test_code_is_bound_to_one_student(self):
        self.lock()
        other = self.students[1]
        oc = Client()
        self.signin(client=oc, student=other)
        self.assertEqual(self.violate(client=oc)["status"], "locked")
        mine = self.code()
        # The other student has no code of their own: mine does not work for them.
        self.assertEqual(self.recover(mine, client=oc).status_code, 400)
        theirs = self.code(other)
        self.assertEqual(self.recover(mine, client=oc).status_code, 400)  # counted as a wrong try on theirs
        self.assertEqual(RecoveryCode.objects.get(attempt__student=other, used_at__isnull=True, invalidated_at__isnull=True).failed_tries, 1)
        self.assertEqual(self.recover(mine).status_code, 200)
        self.assertEqual(self.recover(theirs, client=oc).status_code, 200)

    def test_no_session_cannot_recover(self):
        self.lock()
        code = self.code()
        self.assertEqual(self.recover(code, client=Client()).status_code, 401)

    @override_settings(RECOVERY_RATE_PER_ATTEMPT=(3, 300))
    def test_rate_limited_per_attempt(self):
        cache.clear()
        self.lock()
        for _ in range(3):
            self.recover("ZZZZZZZZ")
        self.assertEqual(self.recover("ZZZZZZZZ").status_code, 429)
