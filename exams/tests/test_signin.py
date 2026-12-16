from datetime import timedelta

from django.core.cache import cache
from django.test import Client, override_settings
from django.utils import timezone

from academics.models import ClassGroup, Student
from exams.models import Attendance, SignInLog

from .helpers import ExamDeskTestCase


class SignInTests(ExamDeskTestCase):
    def test_success_marks_attendance(self):
        res = self.signin(REMOTE_ADDR="10.1.2.3")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["next"], "/exam/write/")
        attempt = self.attempt_for()
        att = Attendance.objects.get(attempt=attempt)
        self.assertEqual(att.kind, Attendance.Kind.START)
        self.assertEqual(att.ip, "10.1.2.3")
        self.assertIsNotNone(att.created_at)
        self.assertEqual(attempt.signin_ip, "10.1.2.3")
        self.assertEqual(self.client.get("/exam/write/").status_code, 200)

    def test_code_is_case_and_space_insensitive(self):
        res = self.post_json("/exam/api/signin/", {"code": " " + self.exam.code.lower() + " ", "roll_no": "r001"})
        self.assertEqual(res.status_code, 200)

    def test_wrong_code_or_roll_gives_generic_error(self):
        a = self.post_json("/exam/api/signin/", {"code": "XXXXXX", "roll_no": "R001"}).json()
        b = self.post_json("/exam/api/signin/", {"code": self.exam.code, "roll_no": "NOPE"}).json()
        self.assertEqual(a["message"], b["message"])

    def test_student_not_in_exam_class(self):
        other = ClassGroup.objects.create(college=self.college, name="CS-B")
        s = Student.objects.create(college=self.college, roll_no="B001", name="Bee", class_group=other)
        self.assertEqual(self.signin(student=s).status_code, 400)

    def test_inactive_student(self):
        self.student.is_active = False
        self.student.save()
        self.assertEqual(self.signin().status_code, 400)

    def test_student_id_required_when_imported(self):
        self.student.student_id = "ID-77"
        self.student.save()
        self.assertEqual(self.signin().status_code, 400)
        self.assertEqual(self.signin(student_id="WRONG").status_code, 400)
        self.assertEqual(self.signin(student_id="id-77").status_code, 200)

    def test_draft_and_future_and_past_exams(self):
        draft = self.make_exam(publish=False)
        self.assertEqual(self.post_json("/exam/api/signin/", {"code": "", "roll_no": "R001"}).status_code, 400)
        self.assertIsNone(draft.code)
        future = self.make_exam(starts_at=timezone.now() + timedelta(hours=1), ends_at=timezone.now() + timedelta(hours=2))
        self.assertEqual(self.signin(exam=future).json()["error"], "not_open")
        past = self.make_exam(starts_at=timezone.now() - timedelta(hours=2), ends_at=timezone.now() - timedelta(hours=1))
        self.assertEqual(self.signin(exam=past).json()["error"], "ended")

    def test_one_attempt_second_browser_refused(self):
        self.assertEqual(self.signin().status_code, 200)
        other = Client()
        res = self.signin(client=other)
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.json()["error"], "elsewhere")
        self.assertEqual(self.exam.attempts.count(), 1)
        self.assertTrue(SignInLog.objects.filter(student=self.student, accepted=False, reason="elsewhere").exists())

    def test_same_browser_resumes(self):
        self.signin()
        res = self.signin()
        self.assertEqual(res.json()["kind"], "resume")

    def test_faculty_allowed_move(self):
        self.signin()
        old = self.client
        fac = Client()
        fac.force_login(self.faculty)
        res = fac.post(f"/staff/exams/{self.exam.pk}/students/{self.student.pk}/action/", {"action": "allow_move"})
        self.assertEqual(res.status_code, 200)
        new = Client()
        res = self.signin(client=new)
        self.assertEqual(res.json()["kind"], "move")
        # The old PC lost the seat; the new one has it.
        self.assertEqual(old.get("/exam/api/state/").status_code, 401)
        self.assertEqual(new.get("/exam/api/state/").status_code, 200)
        # The permission is single use.
        res = self.signin(client=Client())
        self.assertEqual(res.status_code, 409)
        self.assertTrue(self.college.audit_logs.filter(action="attempt.allow_move").exists())

    def test_no_pii_in_urls(self):
        res = self.signin()
        self.assertNotIn(self.student.roll_no, res.json()["next"])


class RateLimitTests(ExamDeskTestCase):
    @override_settings(SIGNIN_RATE_PER_ROLL=(3, 300))
    def test_per_roll_limit(self):
        self.student.student_id = "STU-1"
        self.student.save()
        for _ in range(3):
            self.post_json("/exam/api/signin/", {"code": self.exam.code, "roll_no": "R001", "student_id": "bad"})
        res = self.signin(student_id="STU-1")
        self.assertEqual(res.status_code, 429)

    @override_settings(SIGNIN_RATE_PER_IP=(4, 300))
    def test_per_ip_limit(self):
        # Failed sign-ins count (successes do not: a lab shares one NAT address).
        for i in range(4):
            self.post_json("/exam/api/signin/", {"code": "XXXXXX", "roll_no": f"Z{i}"}, client=Client(), REMOTE_ADDR="10.9.9.9")
        res = self.signin(client=Client(), student=self.students[4], REMOTE_ADDR="10.9.9.9")
        self.assertEqual(res.status_code, 429)
        cache.clear()
        res = self.signin(client=Client(), student=self.students[4], REMOTE_ADDR="10.9.9.9")
        self.assertEqual(res.status_code, 200)


class NetworkAllowlistTests(ExamDeskTestCase):
    def setUp(self):
        super().setUp()
        self.college.allowed_networks = "10.20.0.0/16\n192.168.5.0/24"
        self.college.save()

    def test_signin_outside_range_refused(self):
        res = self.signin(REMOTE_ADDR="203.0.113.9")
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.json()["error"], "network")

    def test_signin_inside_range(self):
        self.assertEqual(self.signin(REMOTE_ADDR="10.20.4.5").status_code, 200)

    def test_every_exam_request_checked(self):
        self.signin(REMOTE_ADDR="10.20.4.5")
        self.assertEqual(self.client.get("/exam/api/state/", REMOTE_ADDR="10.20.4.5").status_code, 200)
        self.assertEqual(self.client.get("/exam/api/state/", REMOTE_ADDR="8.8.8.8").status_code, 403)
        res = self.post_json("/exam/api/answer/", {"position": 1, "choice": 0}, REMOTE_ADDR="8.8.8.8")
        self.assertEqual(res.status_code, 403)

    @override_settings(TRUST_PROXY=True)
    def test_uses_rightmost_forwarded_hop_behind_proxy(self):
        # A spoofed left-hand entry is ignored; Caddy's appended entry decides.
        res = self.signin(REMOTE_ADDR="172.18.0.1", HTTP_X_FORWARDED_FOR="10.20.1.1, 203.0.113.9")
        self.assertEqual(res.status_code, 403)
        res = self.signin(REMOTE_ADDR="172.18.0.1", HTTP_X_FORWARDED_FOR="203.0.113.9, 10.20.1.1")
        self.assertEqual(res.status_code, 200)

    @override_settings(TRUST_PROXY=False)
    def test_forwarded_header_ignored_without_proxy(self):
        res = self.signin(REMOTE_ADDR="203.0.113.9", HTTP_X_FORWARDED_FOR="10.20.1.1")
        self.assertEqual(res.status_code, 403)
