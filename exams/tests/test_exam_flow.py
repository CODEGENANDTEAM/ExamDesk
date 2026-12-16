from datetime import timedelta
from unittest import mock

from django.core.management import call_command
from django.test import Client
from django.utils import timezone

from academics.models import Option
from exams import services
from exams.models import Attempt, Exam

from .helpers import ExamDeskTestCase


class RandomisationTests(ExamDeskTestCase):
    def test_each_student_gets_own_set_and_order(self):
        sets = []
        for s in self.students:
            c = Client()
            self.assertEqual(self.signin(client=c, student=s).status_code, 200)
            a = self.attempt_for(s)
            sets.append([i.question_id for i in a.items.all()])
            self.assertEqual(len(sets[-1]), self.exam_questions)
            self.assertEqual(len(set(sets[-1])), self.exam_questions)
        self.assertGreater(len({tuple(x) for x in sets}), 1, "every student got the identical paper")

    def test_draw_is_deterministic_per_seed_and_stored(self):
        a = services.draw_questions(self.exam, 12345)
        b = services.draw_questions(self.exam, 12345)
        c = services.draw_questions(self.exam, 54321)
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)
        self.signin()
        attempt = self.attempt_for()
        stored = [(i.question_id, i.option_order) for i in attempt.items.all()]
        self.assertEqual(stored, [(q, o) for q, o in services.draw_questions(self.exam, attempt.seed)])

    def test_options_are_shuffled_for_some_questions(self):
        self.signin()
        attempt = self.attempt_for()
        shuffled = [i.option_order != sorted(i.option_order) for i in attempt.items.all()]
        self.assertTrue(any(shuffled))

    def test_stable_across_reload(self):
        self.signin()
        first = self.client.get("/exam/api/q/1/").json()["question"]
        again = self.client.get("/exam/api/q/1/").json()["question"]
        self.assertEqual(first, again)

    def test_pool_respects_topics(self):
        from academics.models import Topic

        other = Topic.objects.create(college=self.college, name="Networks")
        q = self.make_question(999)
        q.topics.set([other])
        exam = self.make_exam(publish=False)
        exam.topics.set([other])
        self.assertEqual(list(exam.question_pool()), [q])
        with self.assertRaises(services.ExamError):
            services.publish_exam(exam)

    def test_publish_generates_unambiguous_code(self):
        self.assertEqual(len(self.exam.code), 6)
        for ch in "01OIL25SZB8":
            self.assertNotIn(ch, self.exam.code)


class NoAnswerLeakTests(ExamDeskTestCase):
    def test_question_payload_has_no_correctness_or_ids(self):
        self.signin()
        attempt = self.attempt_for()
        option_ids = {str(o) for i in attempt.items.all() for o in i.option_order}
        for pos in range(1, attempt.total + 1):
            res = self.client.get(f"/exam/api/q/{pos}/")
            body = res.content.decode()
            self.assertNotIn("correct", body.lower())
            self.assertNotIn("is_correct", body)
            data = res.json()["question"]
            self.assertEqual(set(data), {"position", "total", "text", "options", "selected", "marked", "marks"})
            self.assertTrue(all(isinstance(t, str) for t in data["options"]))
            for oid in option_ids:
                self.assertNotIn(f'"{oid}"', body)

    def test_exam_page_does_not_contain_the_paper(self):
        self.signin()
        page = self.client.get("/exam/write/").content.decode()
        for q in self.questions:
            self.assertNotIn(q.text, page)
        self.assertNotIn("opt0", page)
        state = self.client.get("/exam/api/state/").content.decode()
        self.assertNotIn("SECRETTEXT", state)

    def test_only_one_question_per_request(self):
        self.signin()
        body = self.client.get("/exam/api/q/1/").content.decode()
        self.assertEqual(body.count("SECRETTEXT"), 1)


class AutosaveAndGradingTests(ExamDeskTestCase):
    def setUp(self):
        super().setUp()
        self.signin()
        self.attempt = self.attempt_for()

    def answer(self, pos, choice):
        return self.post_json("/exam/api/answer/", {"position": pos, "choice": choice})

    def correct_choice(self, pos):
        item = self.attempt.items.get(position=pos)
        correct = Option.objects.get(question=item.question, is_correct=True)
        return item.option_order.index(correct.id)

    def test_answer_is_saved_and_changeable(self):
        self.assertEqual(self.answer(1, 2).status_code, 200)
        item = self.attempt.items.get(position=1)
        self.assertEqual(item.selected_id, item.option_order[2])
        self.answer(1, 0)
        item.refresh_from_db()
        self.assertEqual(item.selected_id, item.option_order[0])
        self.assertEqual(self.client.get("/exam/api/q/1/").json()["question"]["selected"], 0)
        self.answer(1, None)
        item.refresh_from_db()
        self.assertIsNone(item.selected_id)

    def test_bad_answers_rejected(self):
        self.assertEqual(self.answer(1, 9).status_code, 400)
        self.assertEqual(self.answer(99, 0).status_code, 400)
        self.assertEqual(self.post_json("/exam/api/answer/", {"position": "1", "choice": 0}).status_code, 400)
        self.assertEqual(self.post_json("/exam/api/answer/", {"position": 1, "choice": True}).status_code, 400)

    def test_requires_csrf(self):
        c = Client(enforce_csrf_checks=True)
        res = c.post("/exam/api/answer/", data="{}", content_type="application/json")
        self.assertEqual(res.status_code, 403)

    def test_grading(self):
        for pos in range(1, 6):
            self.answer(pos, self.correct_choice(pos))
        self.answer(6, (self.correct_choice(6) + 1) % 4)
        res = self.post_json("/exam/api/submit/")
        self.assertEqual(res.json()["status"], "submitted")
        self.attempt.refresh_from_db()
        self.assertEqual(self.attempt.score, 5)
        self.assertEqual(self.attempt.total, self.exam_questions)
        self.assertEqual(self.attempt.submit_reason, Attempt.SubmitReason.STUDENT)

    def test_submit_is_final(self):
        self.post_json("/exam/api/submit/")
        res = self.answer(1, 0)
        self.assertEqual(res.status_code, 409)
        self.assertEqual(self.client.get("/exam/api/q/1/").status_code, 409)
        # Signing in again does not reopen it.
        res = self.signin(client=Client())
        self.assertEqual(res.json()["state"], "submitted")


class TimerTests(ExamDeskTestCase):
    def test_server_reports_time_left(self):
        self.signin()
        left = self.client.get("/exam/api/state/").json()["seconds_left"]
        self.assertTrue(29 * 60 < left <= 30 * 60)

    def test_deadline_capped_by_exam_window(self):
        exam = self.make_exam(minutes=120, ends_at=timezone.now() + timedelta(minutes=10))
        self.signin(exam=exam)
        a = self.attempt_for(exam=exam)
        self.assertLessEqual(a.deadline, exam.ends_at)

    def test_lazy_auto_submit_on_next_request(self):
        self.signin()
        a = self.attempt_for()
        self.post_json("/exam/api/answer/", {"position": 1, "choice": 0})
        Attempt.objects.filter(pk=a.pk).update(deadline=timezone.now() - timedelta(seconds=1))
        res = self.post_json("/exam/api/answer/", {"position": 2, "choice": 0})
        self.assertEqual(res.status_code, 409)
        a.refresh_from_db()
        self.assertEqual(a.status, Attempt.Status.SUBMITTED)
        self.assertEqual(a.submit_reason, Attempt.SubmitReason.TIME_UP)
        self.assertIsNotNone(a.score)

    def test_scheduler_submits_when_browser_is_gone(self):
        self.signin()
        a = self.attempt_for()
        Attempt.objects.filter(pk=a.pk).update(deadline=timezone.now() - timedelta(seconds=1))
        call_command("close_expired_attempts")
        a.refresh_from_db()
        self.assertEqual(a.status, Attempt.Status.SUBMITTED)
        self.assertEqual(a.submit_reason, Attempt.SubmitReason.TIME_UP)

    def test_locked_attempt_also_auto_submits(self):
        self.signin()
        a = self.attempt_for()
        services.record_violation(a, "tab_switch")
        Attempt.objects.filter(pk=a.pk).update(deadline=timezone.now() - timedelta(seconds=1))
        services.sweep_expired()
        a.refresh_from_db()
        self.assertEqual(a.status, Attempt.Status.SUBMITTED)

    def test_exam_closes_after_window_when_all_done(self):
        self.signin()
        Exam.objects.filter(pk=self.exam.pk).update(ends_at=timezone.now() - timedelta(seconds=1))
        Attempt.objects.filter(exam=self.exam).update(deadline=timezone.now() - timedelta(seconds=1))
        services.sweep_expired()
        self.exam.refresh_from_db()
        self.assertEqual(self.exam.status, Exam.Status.CLOSED)

    def test_extend_time(self):
        self.signin()
        a = self.attempt_for()
        before = a.deadline
        services.extend_time(a, 10)
        a.refresh_from_db()
        self.assertEqual(a.deadline - before, timedelta(minutes=10))

    def test_close_exam_submits_everyone(self):
        self.signin()
        services.close_exam(self.exam)
        a = self.attempt_for()
        self.assertEqual(a.status, Attempt.Status.SUBMITTED)
        self.assertEqual(a.submit_reason, Attempt.SubmitReason.EXAM_CLOSED)


class PageReloadTests(ExamDeskTestCase):
    def test_first_load_ok_second_load_is_violation(self):
        self.signin()
        self.assertEqual(self.client.get("/exam/api/state/?boot=1").json()["status"], "in_progress")
        res = self.client.get("/exam/api/state/?boot=1").json()
        self.assertEqual(res["status"], "locked")
        self.assertEqual(self.attempt_for().violations.first().kind, "page_reload")


class ResultsTests(ExamDeskTestCase):
    def test_student_sees_result_only_after_publish(self):
        self.signin()
        self.post_json("/exam/api/submit/")
        self.assertEqual(self.client.get("/exam/result/").status_code, 302)
        c = Client()
        res = self.signin(client=c)
        self.assertEqual(res.json()["state"], "submitted")
        self.assertEqual(c.get("/exam/result/").status_code, 302)  # not published yet
        services.close_exam(self.exam)
        self.exam.refresh_from_db()
        self.exam.results_published = True
        self.exam.save()
        res = self.signin(client=c)
        self.assertEqual(res.json()["next"], "/exam/result/")
        page = c.get("/exam/result/")
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "SECRETTEXT")

    def test_faculty_sees_scores_immediately(self):
        self.signin()
        self.post_json("/exam/api/submit/")
        self.client.force_login(self.faculty)
        res = self.client.get(f"/staff/exams/{self.exam.pk}/results/")
        self.assertContains(res, "0 / 10")
        csv = self.client.get(f"/staff/exams/{self.exam.pk}/results.csv").content.decode()
        self.assertIn("R001", csv)


class BroadcastResilienceTests(ExamDeskTestCase):
    def test_answer_succeeds_when_channel_layer_fails(self):
        self.signin()
        with mock.patch("exams.broadcast.async_to_sync", side_effect=RuntimeError("redis down")):
            with self.captureOnCommitCallbacks(execute=True):
                res = self.post_json("/exam/api/answer/", {"position": 1, "choice": 0})
        self.assertEqual(res.status_code, 200)
