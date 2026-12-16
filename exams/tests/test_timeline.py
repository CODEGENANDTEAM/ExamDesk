"""Waiting room (T0-5 min), mandatory warning (T0-1 min) and the synchronized start at T0."""
from datetime import timedelta
from unittest import mock

from django.test import Client, override_settings
from django.utils import timezone

from accounts.models import ViolationPolicy
from exams import services
from exams.models import Attempt, StudentEvent, Violation

from .helpers import ExamDeskTestCase


class Clock:
    """Patched django.utils.timezone.now: time only moves when the test says so."""

    def __init__(self, at):
        self.at = at

    def __call__(self):
        return self.at

    def set(self, at):
        self.at = at


class TimelineTestCase(ExamDeskTestCase):
    minutes = 30

    def setUp(self):
        super().setUp()
        self.T0 = (timezone.now() + timedelta(hours=1)).replace(microsecond=0)
        self.exam = self.make_exam(starts_at=self.T0, ends_at=self.T0 + timedelta(hours=2), minutes=self.minutes, title="Timed")
        self.clock = Clock(self.T0 - timedelta(minutes=10))
        patcher = mock.patch("django.utils.timezone.now", self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)

    def at(self, **delta):
        """Move the clock to T0 + delta (negative for before the start)."""
        self.clock.set(self.T0 + timedelta(**delta))

    def state(self, client=None, boot=False):
        return (client or self.client).get("/exam/api/state/" + ("?boot=1" if boot else "")).json()

    def report(self, kind="tab_switch", client=None):
        return self.post_json("/exam/api/violation/", {"kind": kind, "detail": "test"}, client=client).json()


class SignInWindowTests(TimelineTestCase):
    def test_signin_opens_exactly_five_minutes_before(self):
        self.at(minutes=-5, seconds=-1)
        body = self.signin(ack=False).json()
        self.assertEqual(body["error"], "not_open")
        self.assertEqual(body["opens_in"], 1)
        self.assertFalse(self.exam.attempts.exists())
        self.at(minutes=-5)
        res = self.signin(ack=False)
        self.assertEqual(res.json()["next"], "/exam/write/")
        attempt = self.attempt_for()
        self.assertEqual(attempt.started_at, self.T0)  # the clock starts at T0, not at sign-in
        self.assertEqual(attempt.deadline, self.T0 + timedelta(minutes=self.minutes))
        self.assertEqual(attempt.attendance.count(), 1)  # attendance is marked at sign-in
        self.assertEqual(self.state()["phase"], "waiting")

    def test_waiting_warning_live_boundaries(self):
        self.at(minutes=-5)
        self.signin(ack=False)
        self.at(seconds=-61)
        s = self.state()
        self.assertEqual(s["phase"], "waiting")
        self.assertEqual(s["starts_in"], 61)
        self.assertEqual(s["warning_in"], 1)
        self.at(seconds=-60)
        self.assertEqual(self.state()["phase"], "warning")
        self.at(seconds=-1)
        self.assertEqual(self.state()["phase"], "warning")
        self.at()
        s = self.state()
        self.assertEqual(s["phase"], "live")
        self.assertEqual(s["seconds_left"], self.minutes * 60)

    @override_settings(EXAM_WAITING_ROOM_SECONDS=600, EXAM_WARNING_SECONDS=120)
    def test_boundaries_follow_settings(self):
        self.at(minutes=-10, seconds=-1)
        self.assertEqual(self.signin(ack=False).json()["error"], "not_open")
        self.at(minutes=-10)
        self.assertEqual(self.signin(ack=False).json()["next"], "/exam/write/")
        self.at(seconds=-121)
        self.assertEqual(self.state()["phase"], "waiting")
        self.at(seconds=-120)
        self.assertEqual(self.state()["phase"], "warning")

    def test_waiting_room_event_logged_once(self):
        self.at(minutes=-4)
        self.signin(ack=False)
        self.signin(ack=False)  # same browser again: resume
        attempt = self.attempt_for()
        self.assertEqual(attempt.events.filter(kind=StudentEvent.Kind.WAITING_ROOM).count(), 1)
        self.assertEqual(attempt.events.filter(kind=StudentEvent.Kind.SIGNIN).count(), 2)


class AcknowledgementTests(TimelineTestCase):
    def setUp(self):
        super().setUp()
        self.at(minutes=-4)
        self.signin(ack=False)
        self.attempt = self.attempt_for()

    def test_cannot_acknowledge_in_waiting_room(self):
        self.at(seconds=-61)
        res = self.ack()
        self.assertEqual(res.status_code, 425)
        self.assertEqual(res.json()["error"], "too_early")
        self.attempt.refresh_from_db()
        self.assertIsNone(self.attempt.warning_ack_at)

    def test_must_tick_understood(self):
        self.at(seconds=-30)
        res = self.post_json("/exam/api/ack/", {"understood": "yes"})
        self.assertEqual(res.status_code, 400)
        self.attempt.refresh_from_db()
        self.assertIsNone(self.attempt.warning_ack_at)

    def test_on_time_acknowledgement_recorded(self):
        self.at(seconds=-60)
        res = self.ack()
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()["acknowledged"])
        self.attempt.refresh_from_db()
        self.assertEqual(self.attempt.warning_ack_at, self.T0 - timedelta(seconds=60))
        self.assertFalse(self.attempt.warning_ack_late)
        self.assertTrue(self.attempt.events.filter(kind=StudentEvent.Kind.WARNING_ACK).exists())
        # A second acknowledgement does not move the recorded time.
        self.at(seconds=-10)
        self.ack()
        self.attempt.refresh_from_db()
        self.assertEqual(self.attempt.warning_ack_at, self.T0 - timedelta(seconds=60))

    def test_no_question_before_t0_even_when_acknowledged(self):
        self.at(seconds=-30)
        self.ack()
        for when in (-30, -1):
            self.at(seconds=when)
            self.assertEqual(self.client.get("/exam/api/q/1/").status_code, 425)
            self.assertEqual(self.post_json("/exam/api/answer/", {"position": 1, "choice": 0}).status_code, 425)
            self.assertEqual(self.post_json("/exam/api/submit/").status_code, 425)
        self.at()
        res = self.client.get("/exam/api/q/1/")
        self.assertEqual(res.status_code, 200)
        self.assertNotIn("is_correct", res.content.decode())
        self.assertEqual(self.post_json("/exam/api/answer/", {"position": 1, "choice": 0}).status_code, 200)

    def test_not_acknowledged_by_t0_clock_still_runs(self):
        self.at(seconds=20)
        s = self.state()
        self.assertEqual(s["phase"], "live")
        self.assertFalse(s["acknowledged"])
        self.assertEqual(s["seconds_left"], self.minutes * 60 - 20)
        self.assertEqual(self.client.get("/exam/api/q/1/").status_code, 425)
        # Violations before the acknowledgement are recorded, not counted.
        s = self.report()
        self.assertEqual(s["status"], "in_progress")
        self.assertEqual(s["violations"], 0)
        self.assertEqual(self.attempt.violations.get().action, Violation.Action.PRE_EXAM)
        self.at(seconds=45)
        self.ack()
        self.attempt.refresh_from_db()
        self.assertTrue(self.attempt.warning_ack_late)
        self.assertEqual(self.attempt.warning_ack_at, self.T0 + timedelta(seconds=45))
        self.assertEqual(self.attempt.started_at, self.T0)  # the clock is not reset by a late acknowledgement
        ev = self.attempt.events.get(kind=StudentEvent.Kind.WARNING_ACK_LATE)
        self.assertIn("45 s after", ev.detail)
        self.assertEqual(self.client.get("/exam/api/q/1/").status_code, 200)


class SynchronizedStartTests(TimelineTestCase):
    def test_everyone_waiting_starts_at_t0(self):
        clients = []
        for i, offset in enumerate((-300, -200, -65, -10)):
            self.at(seconds=offset)
            c = Client()
            self.signin(client=c, student=self.students[i], ack=False)
            clients.append(c)
        self.at(seconds=-5)
        for c in clients:
            self.assertEqual(self.ack(client=c).status_code, 200)
        attempts = list(self.exam.attempts.all())
        self.assertEqual({a.started_at for a in attempts}, {self.T0})
        self.assertEqual({a.deadline for a in attempts}, {self.T0 + timedelta(minutes=self.minutes)})
        self.at(seconds=-1)
        self.assertEqual({self.client_q(c) for c in clients}, {425})
        self.at()
        self.assertEqual({self.client_q(c) for c in clients}, {200})

    def client_q(self, c):
        return c.get("/exam/api/q/1/").status_code

    def test_late_arrival_skips_waiting_room_but_must_acknowledge(self):
        self.at(minutes=3)
        res = self.signin(ack=False)
        self.assertEqual(res.json()["next"], "/exam/write/")
        attempt = self.attempt_for()
        self.assertEqual(attempt.started_at, self.T0 + timedelta(minutes=3))
        s = self.state()
        self.assertEqual(s["phase"], "live")
        self.assertFalse(s["acknowledged"])
        self.assertFalse(attempt.events.filter(kind=StudentEvent.Kind.WAITING_ROOM).exists())
        self.assertIn("late arrival", attempt.events.get(kind=StudentEvent.Kind.SIGNIN).detail)
        self.assertEqual(self.client.get("/exam/api/q/1/").status_code, 425)
        self.at(minutes=3, seconds=30)
        self.assertEqual(self.state()["seconds_left"], self.minutes * 60 - 30)  # the timer runs while they read
        self.ack()
        attempt.refresh_from_db()
        self.assertTrue(attempt.warning_ack_late)
        self.assertEqual(self.client.get("/exam/api/q/1/").status_code, 200)


class PreStartViolationTests(TimelineTestCase):
    def test_waiting_room_and_warning_violations_not_counted(self):
        self.at(minutes=-4)
        self.signin(ack=False)
        attempt = self.attempt_for()
        self.state(boot=True)
        self.state(boot=True)  # reload in the waiting room
        self.report("tab_switch")
        self.at(seconds=-30)
        self.ack()
        self.report("fullscreen_exit")  # acknowledged, but before T0
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, Attempt.Status.IN_PROGRESS)
        self.assertEqual(attempt.violation_count, 0)
        self.assertEqual(set(attempt.violations.values_list("action", flat=True)), {Violation.Action.PRE_EXAM})
        self.assertEqual(attempt.violations.count(), 3)
        self.at(seconds=1)
        self.assertEqual(self.report("tab_switch")["status"], "locked")  # from T0 the policy applies

    def test_attestation_not_enforced_before_start(self):
        self.college.axondesk_tenant_ids = "6f1c1a52-2f43-4f7e-9d5e-0d3b7f1e2a11"
        self.college.save()
        self.at(minutes=-4)
        attempt = services.create_attempt(self.exam, self.student, token_hash="x", ip=None)
        self.assertIsNone(services.enforce_attestation(attempt))


class MonitorStateTests(TimelineTestCase):
    def setUp(self):
        super().setUp()
        self.fac = Client()
        self.fac.force_login(self.faculty)

    def monitor(self):
        data = self.fac.get(f"/staff/exams/{self.exam.pk}/monitor/data/").json()
        return {r["roll_no"]: r for r in data["rows"]}, data["counts"]

    def test_waiting_acknowledged_and_warning_states(self):
        self.at(minutes=-4)
        a, b, c = Client(), Client(), Client()
        self.signin(client=a, student=self.students[0], ack=False)
        self.signin(client=b, student=self.students[1], ack=False)
        rows, counts = self.monitor()
        self.assertEqual(rows["R001"]["status"], "waiting")
        self.assertEqual(rows["R001"]["starts_in"], 240)
        self.assertEqual(counts["waiting"], 2)
        self.assertEqual(counts["not_started"], 3)
        self.at(seconds=-50)
        self.ack(client=a)
        rows, counts = self.monitor()
        self.assertEqual(rows["R001"]["status"], "ready")
        self.assertEqual(rows["R001"]["warning_ack_at"], timezone.localtime(self.T0 - timedelta(seconds=50)).strftime("%H:%M:%S"))
        self.assertEqual(rows["R002"]["status"], "warning")
        self.assertEqual(counts, {"ready": 1, "warning": 1, "not_started": 3})
        self.at(seconds=5)
        self.signin(client=c, student=self.students[2], ack=False)  # late arrival, reading the warning
        rows, counts = self.monitor()
        self.assertEqual(rows["R001"]["status"], "in_progress")
        self.assertEqual(rows["R002"]["status"], "warning")
        self.assertEqual(rows["R003"]["status"], "warning")
        self.ack(client=b)
        rows, _ = self.monitor()
        self.assertEqual(rows["R002"]["status"], "in_progress")
        self.assertTrue(rows["R002"]["warning_ack_late"])


class WarningTextTests(ExamDeskTestCase):
    def test_warning_lists_policy_consequences(self):
        self.signin(ack=False)
        body = self.client.get("/exam/write/").content.decode()
        self.assertIn("Leaving full screen", body)
        self.assertIn("2nd violation: your exam is SUBMITTED automatically", body)
        self.assertNotIn("3rd violation", body)
        self.assertIn("I have read and understood", body)
        self.assertIn("Final warning: any violation submits your exam", body)

    def test_lock_lock_submit_wording(self):
        self.college.violation_policy = ViolationPolicy.LOCK_LOCK_SUBMIT
        self.college.save()
        self.signin(ack=False)
        body = self.client.get("/exam/write/").content.decode()
        self.assertIn("2nd violation: your exam LOCKS again", body)
        self.assertIn("3rd violation: your exam is SUBMITTED automatically", body)
