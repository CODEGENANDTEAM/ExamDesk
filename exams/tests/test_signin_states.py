"""Sign-in states that only a student with valid credentials may see."""
from datetime import timedelta

from django.test import Client
from django.utils import timezone

from exams import services
from exams.models import Attempt, Exam, SignInLog

from .helpers import ExamDeskTestCase


class SignInStateTests(ExamDeskTestCase):
    def submit(self, reason=Attempt.SubmitReason.STUDENT, client=None):
        self.assertEqual(self.signin(client=client).status_code, 200)
        attempt = self.attempt_for()
        services.finalize(attempt, reason)
        return attempt

    # ------------------------------------------------------------ generic failures
    def test_wrong_credentials_get_one_identical_response(self):
        self.student.student_id = "ID-77"
        self.student.save()
        submitted = self.students[1]
        submitted.student_id = "ID-88"
        submitted.save()
        self.assertEqual(self.signin(student=submitted, student_id="ID-88").status_code, 200)
        services.finalize(self.attempt_for(student=submitted), Attempt.SubmitReason.STUDENT)

        def attempt(code, roll, sid=""):
            res = self.post_json("/exam/api/signin/", {"code": code, "roll_no": roll, "student_id": sid}, client=Client())
            return res.status_code, res.content

        cases = {
            "unknown roll": attempt(self.exam.code, "NOPE-999", "ID-77"),
            "wrong code": attempt("XXXXXX", self.student.roll_no, "ID-77"),
            "wrong student_id": attempt(self.exam.code, self.student.roll_no, "WRONG"),
            "missing student_id": attempt(self.exam.code, self.student.roll_no, ""),
            "submitted, wrong student_id": attempt(self.exam.code, submitted.roll_no, "WRONG"),
            "submitted, wrong code": attempt("XXXXXX", submitted.roll_no, "ID-88"),
        }
        first = cases["unknown roll"]
        self.assertEqual(first[0], 400)
        self.assertIn(b'"error": "invalid"', first[1])
        for name, result in cases.items():
            self.assertEqual(result, first, name)
            self.assertNotIn(b"submitted", result[1].lower(), name)

    def test_wrong_credentials_never_reveal_exam_window(self):
        future = self.make_exam(starts_at=timezone.now() + timedelta(hours=1), ends_at=timezone.now() + timedelta(hours=2))
        res = self.post_json("/exam/api/signin/", {"code": future.code, "roll_no": "NOPE"})
        self.assertEqual(res.json()["error"], "invalid")
        self.assertNotIn("opens", res.json()["message"])
        past = self.make_exam(starts_at=timezone.now() - timedelta(hours=2), ends_at=timezone.now() - timedelta(hours=1))
        self.assertEqual(self.post_json("/exam/api/signin/", {"code": past.code, "roll_no": "NOPE"}).json()["error"], "invalid")

    def test_states_pages_need_proven_credentials(self):
        attempt = self.submit()
        stranger = Client()
        for url in ("/exam/done/", "/exam/locked/", "/exam/result/"):
            self.assertRedirects(stranger.get(url), "/exam/", fetch_redirect_response=False)
        # a failed sign-in does not unlock them either
        self.post_json("/exam/api/signin/", {"code": self.exam.code, "roll_no": "NOPE"}, client=stranger)
        self.assertRedirects(stranger.get("/exam/done/"), "/exam/", fetch_redirect_response=False)
        self.assertNotContains(stranger.get("/exam/", follow=True), attempt.student.name)

    def test_failed_attempts_only_are_rate_limited(self):
        self.submit()
        for _ in range(12):
            self.assertEqual(self.signin(client=Client()).json()["state"], "submitted")

    # ------------------------------------------------------------ specific states
    def test_not_open_yet(self):
        start = timezone.now() + timedelta(hours=1)
        future = self.make_exam(starts_at=start, ends_at=start + timedelta(hours=1))
        body = self.signin(exam=future).json()
        self.assertEqual(body["error"], "not_open")
        local = timezone.localtime(start, services.EXAM_TZ)
        self.assertEqual(body["message"], f"This exam opens at {local:%d %b %Y, %I:%M %p} IST. Sign-in opens 5 minutes before the start.")
        self.assertTrue(3200 <= body["opens_in"] <= 3300)  # sign-in (waiting room) opens at T0 - 5 min
        self.assertFalse(future.attempts.exists())

    def test_closed_without_attempt(self):
        past = self.make_exam(starts_at=timezone.now() - timedelta(hours=2), ends_at=timezone.now() - timedelta(hours=1))
        body = self.signin(exam=past).json()
        self.assertEqual((body["error"], body["message"]), ("ended", "This exam has closed."))
        services.close_exam(self.exam)
        self.assertEqual(self.signin().json()["message"], "This exam has closed.")

    def test_already_submitted_each_reason(self):
        expected = {
            Attempt.SubmitReason.STUDENT: "You submitted it on time.",
            Attempt.SubmitReason.TIME_UP: "when your time was up",
            Attempt.SubmitReason.VIOLATIONS: "after violations",
            Attempt.SubmitReason.FACULTY: "by your invigilator",
        }
        for reason, text in expected.items():
            Attempt.objects.all().delete()
            first = Client()
            self.assertEqual(self.signin(client=first).status_code, 200)
            services.finalize(self.attempt_for(), reason)
            for client in (first, Client()):  # same browser and another browser
                res = self.signin(client=client)
                self.assertEqual(res.status_code, 200, reason)
                self.assertEqual(res.json(), {"ok": True, "state": "submitted", "next": "/exam/done/"})
                page = client.get("/exam/done/")
                self.assertContains(page, "You have already submitted this exam")
                self.assertContains(page, text)
                self.assertContains(page, "Your result will appear here once your faculty publishes it.")
                self.assertNotContains(page, "SECRETTEXT")

    def test_time_up_detected_at_signin(self):
        self.signin()
        Attempt.objects.filter(pk=self.attempt_for().pk).update(deadline=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.signin(client=Client()).json()["state"], "submitted")
        self.assertEqual(self.attempt_for().submit_reason, Attempt.SubmitReason.TIME_UP)

    def test_submitted_with_published_results_shows_result(self):
        self.submit()
        services.close_exam(self.exam)
        Exam.objects.filter(pk=self.exam.pk).update(results_published=True)
        client = Client()
        res = self.signin(client=client)
        self.assertEqual(res.json(), {"ok": True, "state": "submitted", "next": "/exam/result/"})
        page = client.get("/exam/result/")
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "You have already submitted this exam")
        self.assertContains(page, "SECRETTEXT")  # the normal result review
        self.assertContains(client.get("/exam/done/"), "See your result")

    def test_locked_elsewhere_goes_to_locked_screen(self):
        self.signin()
        services.record_violation(self.attempt_for(), "tab_switch")
        self.assertEqual(self.attempt_for().status, Attempt.Status.LOCKED)
        other = Client()
        res = self.signin(client=other)
        self.assertEqual(res.json(), {"ok": True, "state": "locked", "next": "/exam/locked/"})
        page = other.get("/exam/locked/")
        self.assertContains(page, "Your exam is locked")
        self.assertEqual(other.get("/exam/write/").status_code, 302)  # no seat taken
        # the original browser still resumes into its own lock screen
        self.assertEqual(self.signin().json()["kind"], "resume")

    def test_in_progress_elsewhere(self):
        self.signin()
        res = self.signin(client=Client())
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.json()["error"], "elsewhere")
        self.assertIn("Ask your invigilator to allow a move", res.json()["message"])
        self.assertTrue(SignInLog.objects.filter(student=self.student, reason="elsewhere").exists())
