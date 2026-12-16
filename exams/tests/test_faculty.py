import asyncio
from datetime import timedelta
from datetime import timezone as dt_timezone

from channels.routing import URLRouter
from channels.testing import WebsocketCommunicator
from django.contrib.auth.models import AnonymousUser
from django.test import Client, TransactionTestCase
from django.urls import path
from django.utils import timezone

from academics.models import ClassGroup, Question, Student, Topic
from accounts.models import AuditLog, College, Role, User
from exams.consumers import MonitorConsumer
from exams.models import Attempt, Exam

from .helpers import TEST_PASSWORD, ExamDeskTestCase


class FacultyActionPermissionTests(ExamDeskTestCase):
    def setUp(self):
        super().setUp()
        self.signin()
        self.attempt = self.attempt_for()
        from exams import services

        services.record_violation(self.attempt, "tab_switch")
        self.url = f"/staff/exams/{self.exam.pk}/students/{self.student.pk}/action/"
        self.beta = College.objects.create(name="Beta College")
        self.beta_fac = User.objects.create_user("beta_fac", password=TEST_PASSWORD, college=self.beta, role=Role.FACULTY)

    def test_anonymous_redirected(self):
        res = Client().post(self.url, {"action": "unlock"})
        self.assertEqual(res.status_code, 302)
        self.attempt.refresh_from_db()
        self.assertEqual(self.attempt.status, Attempt.Status.LOCKED)

    def test_student_session_cannot_unlock(self):
        res = self.client.post(self.url, {"action": "unlock"})
        self.assertEqual(res.status_code, 302)
        self.attempt.refresh_from_db()
        self.assertEqual(self.attempt.status, Attempt.Status.LOCKED)

    def test_other_college_faculty_gets_404(self):
        c = Client()
        c.force_login(self.beta_fac)
        for action in ("unlock", "force_submit", "extend"):
            self.assertEqual(c.post(self.url, {"action": action, "minutes": 5}).status_code, 404)
        self.attempt.refresh_from_db()
        self.assertEqual(self.attempt.status, Attempt.Status.LOCKED)

    def test_get_not_allowed(self):
        c = Client()
        c.force_login(self.faculty)
        self.assertEqual(c.get(self.url).status_code, 405)

    def test_faculty_unlock_extend_force_submit_audited(self):
        c = Client()
        c.force_login(self.faculty)
        self.assertEqual(c.post(self.url, {"action": "unlock"}).json()["row"]["status"], "in_progress")
        before = Attempt.objects.get(pk=self.attempt.pk).deadline
        self.assertEqual(c.post(self.url, {"action": "extend", "minutes": "7"}).status_code, 200)
        self.assertEqual(Attempt.objects.get(pk=self.attempt.pk).deadline - before, timedelta(minutes=7))
        self.assertEqual(c.post(self.url, {"action": "extend", "minutes": "0"}).status_code, 409)
        res = c.post(self.url, {"action": "force_submit"}).json()
        self.assertEqual(res["row"]["status"], "submitted")
        self.assertEqual(Attempt.objects.get(pk=self.attempt.pk).submit_reason, Attempt.SubmitReason.FACULTY)
        actions = set(AuditLog.objects.filter(college=self.college).values_list("action", flat=True))
        self.assertTrue({"attempt.unlock", "attempt.extend", "attempt.force_submit"} <= actions)
        entry = AuditLog.objects.get(action="attempt.force_submit")
        self.assertEqual(entry.actor, self.faculty)

    def test_unknown_action(self):
        c = Client()
        c.force_login(self.faculty)
        self.assertEqual(c.post(self.url, {"action": "delete_everything"}).status_code, 400)

    def test_csrf_enforced_on_actions(self):
        c = Client(enforce_csrf_checks=True)
        c.force_login(self.faculty)
        self.assertEqual(c.post(self.url, {"action": "unlock"}).status_code, 403)


class MonitorTests(ExamDeskTestCase):
    def test_monitor_rows(self):
        self.signin()
        self.post_json("/exam/api/answer/", {"position": 1, "choice": 1})
        c = Client()
        c.force_login(self.faculty)
        data = c.get(f"/staff/exams/{self.exam.pk}/monitor/data/").json()
        rows = {r["roll_no"]: r for r in data["rows"]}
        self.assertEqual(len(rows), 5)
        self.assertEqual(rows["R001"]["status"], "in_progress")
        self.assertEqual(rows["R001"]["answered"], 1)
        self.assertGreater(rows["R001"]["seconds_left"], 0)
        self.assertEqual(rows["R002"]["status"], "not_started")
        self.assertEqual(rows["R001"]["pc"], "not required")
        self.assertEqual(c.get(f"/staff/exams/{self.exam.pk}/monitor/").status_code, 200)

    def test_absent_after_end(self):
        Exam.objects.filter(pk=self.exam.pk).update(ends_at=timezone.now() - timedelta(minutes=1))
        c = Client()
        c.force_login(self.faculty)
        data = c.get(f"/staff/exams/{self.exam.pk}/monitor/data/").json()
        self.assertTrue(all(r["status"] == "absent" for r in data["rows"]))

    def test_projector_shows_code(self):
        c = Client()
        c.force_login(self.faculty)
        self.assertContains(c.get(f"/staff/exams/{self.exam.pk}/projector/"), self.exam.code)


class MonitorSocketTests(TransactionTestCase):
    """Channels' database_sync_to_async runs in another thread, so no wrapping transaction."""

    def test_websocket_requires_same_college_staff(self):
        alpha = College.objects.create(name="Alpha")
        beta = College.objects.create(name="Beta")
        faculty = User.objects.create_user("f", password=TEST_PASSWORD, college=alpha, role=Role.FACULTY)
        outsider = User.objects.create_user("x", password=TEST_PASSWORD, college=beta, role=Role.FACULTY)
        now = timezone.now()
        exam = Exam.objects.create(college=alpha, title="t", starts_at=now, ends_at=now + timedelta(hours=1))
        app = URLRouter([path("ws/monitor/<int:exam_id>/", MonitorConsumer.as_asgi())])

        async def connect(user):
            comm = WebsocketCommunicator(app, f"/ws/monitor/{exam.pk}/")
            comm.scope["user"] = user
            ok, _ = await comm.connect()
            await comm.disconnect()
            return ok

        self.assertTrue(asyncio.run(connect(faculty)))
        self.assertFalse(asyncio.run(connect(outsider)))
        self.assertFalse(asyncio.run(connect(AnonymousUser())))


class TenantIsolationTests(ExamDeskTestCase):
    def setUp(self):
        super().setUp()
        self.beta = College.objects.create(name="Beta College")
        self.beta_admin = User.objects.create_user("beta_admin", password=TEST_PASSWORD, college=self.beta, role=Role.ADMIN)
        self.beta_group = ClassGroup.objects.create(college=self.beta, name="CS-A")
        self.beta_student = Student.objects.create(college=self.beta, roll_no="R001", name="Beta One", class_group=self.beta_group)
        self.beta_q = Question.objects.create(college=self.beta, text="BETA ONLY QUESTION")
        self.c = Client()
        self.c.force_login(self.beta_admin)

    def test_lists_show_only_own_college(self):
        self.assertNotContains(self.c.get("/college/students/"), "Student 1")
        self.assertContains(self.c.get("/college/students/"), "Beta One")
        self.assertNotContains(self.c.get("/staff/questions/"), "SECRETTEXT")
        self.assertNotContains(self.c.get("/staff/"), "Unit test")

    def test_objects_of_other_college_are_404(self):
        for url in (
            f"/staff/exams/{self.exam.pk}/",
            f"/staff/exams/{self.exam.pk}/monitor/data/",
            f"/staff/exams/{self.exam.pk}/results/",
            f"/staff/exams/{self.exam.pk}/results.csv",
            f"/staff/exams/{self.exam.pk}/projector/",
            f"/staff/questions/{self.questions[0].pk}/",
            f"/college/students/{self.student.pk}/",
            f"/college/classes/{self.group.pk}/",
            f"/college/staff/{self.faculty.pk}/password/",
        ):
            self.assertEqual(self.c.get(url).status_code, 404, url)
        self.assertEqual(self.c.post(f"/staff/exams/{self.exam.pk}/close/").status_code, 404)
        self.assertEqual(self.c.post(f"/staff/questions/{self.questions[0].pk}/delete/").status_code, 404)
        self.assertEqual(self.c.post(f"/college/staff/{self.faculty.pk}/toggle/").status_code, 404)

    def test_exam_form_cannot_reference_other_college_class_or_topic(self):
        topic = Topic.objects.get(college=self.college)
        res = self.c.post("/staff/exams/new/", {
            "title": "x", "classes": [self.group.pk], "topics": [topic.pk], "num_questions": 1, "duration_minutes": 10,
            "starts_at": "2030-01-01T10:00", "ends_at": "2030-01-01T11:00",
        })
        self.assertEqual(res.status_code, 200)
        self.assertFalse(Exam.objects.filter(college=self.beta).exists())

    def test_same_roll_no_in_two_colleges_signs_into_own_exam(self):
        # R001 exists in both colleges; Alpha's exam code only admits Alpha's R001.
        self.signin()
        self.assertEqual(self.attempt_for().student.college, self.college)

    def test_beta_pool_never_includes_alpha_questions(self):
        exam = self.make_exam(college=self.beta, group=self.beta_group, publish=False, n=1)
        self.assertEqual(list(exam.question_pool()), [self.beta_q])

    def test_faculty_cannot_reach_college_admin_pages(self):
        c = Client()
        c.force_login(self.faculty)
        for url in ("/college/settings/", "/college/students/", "/college/staff/", "/college/audit/", "/college/students/import/"):
            self.assertEqual(c.get(url).status_code, 403, url)


class ExamCrudTests(ExamDeskTestCase):
    def test_create_publish_flow(self):
        c = Client()
        c.force_login(self.faculty)
        res = c.post("/staff/exams/new/", {
            "title": "Quiz 2", "classes": [self.group.pk], "topics": [self.topic.pk], "num_questions": 15,
            "duration_minutes": 20, "starts_at": "2030-01-01T10:00", "ends_at": "2030-01-01T11:00",
        })
        self.assertEqual(res.status_code, 302)
        exam = Exam.objects.get(title="Quiz 2")
        # 10:00 IST is 04:30 UTC.
        self.assertEqual(exam.starts_at.astimezone(dt_timezone.utc).strftime("%H:%M"), "04:30")
        c.post(f"/staff/exams/{exam.pk}/publish/")
        exam.refresh_from_db()
        self.assertEqual(exam.status, Exam.Status.PUBLISHED)
        self.assertTrue(AuditLog.objects.filter(action="exam.publish").exists())
        # Published exams are not editable.
        self.assertEqual(c.get(f"/staff/exams/{exam.pk}/edit/").status_code, 302)

    def test_question_count_above_pool_rejected(self):
        c = Client()
        c.force_login(self.faculty)
        res = c.post("/staff/exams/new/", {
            "title": "Too big", "classes": [self.group.pk], "num_questions": 999,
            "duration_minutes": 20, "starts_at": "2030-01-01T10:00", "ends_at": "2030-01-01T11:00",
        })
        self.assertEqual(res.status_code, 200)
        self.assertFalse(Exam.objects.filter(title="Too big").exists())
