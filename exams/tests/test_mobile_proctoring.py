"""Mobile exams (camera proctored): settings, sign-in, the camera gate, proctoring events,
lockout integration, snapshots (validation, permissions, retention), monitor and CSP."""
from datetime import timedelta
from io import StringIO

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import Client, override_settings
from django.utils import timezone

from academics.models import ClassGroup, Student
from accounts.audit import describe_student, student_rows
from accounts.models import AuditLog, College, Role, User, ViolationPolicy
from exams import services
from exams.models import Attempt, Exam, ExamPermission, ProctorEvent, ProctorSnapshot, StudentEvent, Violation

from .helpers import TENANT, TEST_PASSWORD, ExamDeskTestCase


def jpeg(width=320, height=240, pad=2000) -> bytes:
    """A minimal JPEG byte stream: SOI, a baseline frame header, a scan, EOI."""
    sof = b"\xff\xc0" + (17).to_bytes(2, "big") + b"\x08" + height.to_bytes(2, "big") + width.to_bytes(2, "big") + b"\x03" + b"\x01\x22\x00\x02\x11\x01\x03\x11\x01"
    sos = b"\xff\xda" + (12).to_bytes(2, "big") + b"\x03\x01\x00\x02\x11\x03\x11\x00\x3f\x00"
    return b"\xff\xd8" + sof + sos + b"\x5a" * pad + b"\xff\xd9"


class MobileExamTestCase(ExamDeskTestCase):
    def setUp(self):
        super().setUp()
        self.exam.mobile_proctored = True
        self.exam.save()
        self.seq = 0

    def proctor(self, browser=None, **data):
        """POST /exam/api/proctor/ (camera "on" unless given). browser: the student's Client."""
        body = {"camera": "on", "tracking": "on", **data}
        return self.post_json("/exam/api/proctor/", body, client=browser)

    def camera_on(self, browser=None):
        return self.proctor(browser, consent=True, check=True)

    def start(self, browser=None, **extra):
        """Sign in, turn the camera on, acknowledge the warning: writing."""
        res = self.signin(browser, ack=False, **extra)
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(self.camera_on(browser).status_code, 200)
        self.assertEqual(self.ack(browser).status_code, 200)
        return self.attempt_for()

    def event(self, kind, duration_ms=0, confidence=1.0, age_ms=0, browser=None, client_id="pageAAAA1111", seq=None):
        if seq is None:
            self.seq += 1
            seq = self.seq
        return self.proctor(browser, client=client_id, events=[
            {"seq": seq, "kind": kind, "duration_ms": duration_ms, "confidence": confidence, "age_ms": age_ms},
        ])

    def age_violations(self, attempt, seconds=5):
        Violation.objects.filter(attempt=attempt).update(created_at=timezone.now() - timedelta(seconds=seconds))

    def faculty_client(self, user=None):
        c = Client()
        c.force_login(user or self.faculty)
        return c


class MobileSettingsTests(MobileExamTestCase):
    def test_exam_form_saves_mobile_settings(self):
        c = self.faculty_client()
        res = c.post("/staff/exams/new/", {
            "title": "Phone quiz", "classes": [self.group.pk], "topics": [self.topic.pk], "num_questions": 10,
            "duration_minutes": 20, "starts_at": "2030-01-01T10:00", "ends_at": "2030-01-01T11:00",
            "mobile_proctored": "on", "mobile_any_network": "on", "snapshot_retention_days": "90",
        })
        self.assertEqual(res.status_code, 302, res.content)
        exam = Exam.objects.get(title="Phone quiz")
        self.assertTrue(exam.mobile_proctored)
        self.assertTrue(exam.mobile_any_network)
        self.assertEqual(exam.snapshot_retention_days, 90)

    def test_retention_must_be_a_listed_choice(self):
        c = self.faculty_client()
        res = c.post("/staff/exams/new/", {
            "title": "Bad retention", "classes": [self.group.pk], "num_questions": 10, "duration_minutes": 20,
            "starts_at": "2030-01-01T10:00", "ends_at": "2030-01-01T11:00", "mobile_proctored": "on", "snapshot_retention_days": "45",
        })
        self.assertEqual(res.status_code, 200)
        self.assertFalse(Exam.objects.filter(title="Bad retention").exists())

    def test_edit_page_is_honest_about_limits(self):
        res = self.faculty_client().get("/staff/exams/new/")
        self.assertContains(res, "Mobile exam (camera proctored)")
        self.assertContains(res, "cannot stop a second device from photographing the screen")


class MobileSigninTests(MobileExamTestCase):
    def test_camera_replaces_lab_pc_attestation(self):
        self.college.axondesk_tenant_ids = TENANT
        self.college.save()
        res = self.signin(ack=False, HTTP_USER_AGENT="Mozilla/5.0 (Linux; Android 14; Pixel 7) AppleWebKit/537.36 Chrome/131.0 Mobile Safari/537.36")
        body = res.json()
        self.assertTrue(body["ok"])
        self.assertNotIn("attest", body)  # no AxonDesk round trip on a phone
        attempt = self.attempt_for()
        self.assertEqual(attempt.pc_host, "Android · Chrome")
        self.assertFalse(attempt.device_verified)
        state = self.client.get("/exam/api/state/").json()
        self.assertFalse(state["attestation"])
        self.assertTrue(state["mobile"])
        # The server never asks a phone to attest mid-exam either.
        self.camera_on()
        self.ack()
        Attempt.objects.filter(pk=attempt.pk).update(last_attested_at=timezone.now() - timedelta(hours=1))
        attempt.refresh_from_db()
        self.assertIsNone(services.enforce_attestation(attempt))

    def test_lab_exam_in_same_college_still_needs_attestation(self):
        self.college.axondesk_tenant_ids = TENANT
        self.college.save()
        lab = self.make_exam(title="Lab exam")
        res = self.signin(exam=lab, ack=False)
        self.assertTrue(res.json().get("attest"))

    def test_mobile_data_allowed_only_when_the_exam_says_so(self):
        self.college.allowed_networks = "10.0.0.0/8"
        self.college.save()
        res = self.signin(ack=False, REMOTE_ADDR="203.0.113.7")
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(self.client.get("/exam/api/state/", REMOTE_ADDR="203.0.113.7").status_code, 200)
        self.exam.mobile_any_network = False
        self.exam.save()
        other = Client()
        res = self.signin(other, student=self.students[1], ack=False, REMOTE_ADDR="203.0.113.8")
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.json()["error"], "network")


class CameraGateTests(MobileExamTestCase):
    def test_cannot_start_without_camera_and_consent(self):
        self.signin(ack=False)
        res = self.ack()
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.json()["error"], "camera_required")
        # Camera on but no consent: still refused.
        self.proctor()
        self.assertEqual(self.ack().json()["error"], "camera_required")
        res = self.camera_on()
        self.assertTrue(res.json()["camera_ready"])
        self.assertEqual(self.ack().status_code, 200)
        attempt = self.attempt_for()
        self.assertIsNotNone(attempt.proctor_consent_at)
        self.assertIsNotNone(attempt.camera_check_at)
        kinds = set(attempt.events.values_list("kind", flat=True))
        self.assertTrue({StudentEvent.Kind.CAMERA_CONSENT, StudentEvent.Kind.CAMERA_CHECK} <= kinds)

    def test_questions_pause_without_a_recent_camera_report(self):
        attempt = self.start()
        self.assertEqual(self.client.get("/exam/api/q/1/").status_code, 200)
        Attempt.objects.filter(pk=attempt.pk).update(camera_on_at=timezone.now() - timedelta(minutes=5))
        res = self.client.get("/exam/api/q/1/")
        self.assertEqual(res.status_code, 428)
        self.assertEqual(res.json()["error"], "camera_required")
        # A stale camera is never a violation by itself (mobile data drops).
        self.assertEqual(Violation.objects.filter(attempt=attempt).count(), 0)
        self.proctor()
        self.assertEqual(self.client.get("/exam/api/q/1/").status_code, 200)

    def test_camera_reported_off_pauses_and_is_logged(self):
        attempt = self.start()
        self.proctor(camera="off")
        self.assertEqual(self.client.get("/exam/api/q/1/").status_code, 428)
        self.assertTrue(attempt.events.filter(kind=StudentEvent.Kind.CAMERA_LOST).exists())

    def test_lab_exam_questions_need_no_camera(self):
        self.exam.mobile_proctored = False
        self.exam.save()
        self.signin()
        self.assertEqual(self.client.get("/exam/api/q/1/").status_code, 200)


class ProctorEventValidationTests(MobileExamTestCase):
    def setUp(self):
        super().setUp()
        self.attempt = self.start()

    def test_unknown_or_malformed_events_are_refused(self):
        bad = [
            {"seq": 1, "kind": "teleported", "duration_ms": 0, "confidence": 1},
            {"seq": 1, "kind": "no_face", "duration_ms": 0, "confidence": 1.5},
            {"seq": True, "kind": "no_face", "duration_ms": 0, "confidence": 1},
            {"seq": 1, "kind": "no_face", "duration_ms": -5, "confidence": 1},
            {"seq": 1, "kind": "no_face", "duration_ms": "lots", "confidence": 1},
            "no_face",
        ]
        for ev in bad:
            res = self.proctor(client_id="pageAAAA1111", events=[ev])
            self.assertEqual(res.status_code, 400, ev)
        self.assertEqual(self.proctor(camera="sideways").status_code, 400)
        self.assertEqual(self.proctor(client="no", events=[{"seq": 1, "kind": "no_face"}]).status_code, 400)
        self.assertEqual(ProctorEvent.objects.count(), 0)

    def test_batch_size_is_limited(self):
        events = [{"seq": i, "kind": "long_press", "duration_ms": 700, "confidence": 1} for i in range(41)]
        self.assertEqual(self.proctor(client="pageAAAA1111", events=events).status_code, 413)

    @override_settings(PROCTOR_EVENT_RATE=(5, 60))
    def test_event_rate_is_limited(self):
        cache.clear()
        events = [{"seq": i, "kind": "face_too_far", "duration_ms": 4000, "confidence": 1} for i in range(4)]
        self.assertEqual(self.proctor(client="pageAAAA1111", events=events).status_code, 200)
        more = [{"seq": 10 + i, "kind": "face_too_far", "duration_ms": 4000, "confidence": 1} for i in range(4)]
        res = self.proctor(client="pageAAAA1111", events=more)
        self.assertEqual(res.status_code, 429)

    def test_lab_exam_refuses_proctoring(self):
        self.exam.mobile_proctored = False
        self.exam.save()
        self.assertEqual(self.event("no_face", 9000).status_code, 404)
        self.assertEqual(self.client.post("/exam/api/snapshot/", {"image": SimpleUploadedFile("s.jpg", jpeg(), "image/jpeg")}).status_code, 404)

    def test_camera_kinds_cannot_be_posted_as_browser_violations(self):
        res = self.post_json("/exam/api/violation/", {"kind": "no_face", "detail": "x"})
        self.assertEqual(res.status_code, 400)
        self.assertEqual(Violation.objects.filter(attempt=self.attempt).count(), 0)

    def test_retry_of_the_same_event_counts_once(self):
        first = self.event("looking_away", 7000, 0.9, seq=7).json()
        self.assertEqual(first["accepted"], [7])
        self.assertEqual(first["status"], "locked")
        self.age_violations(self.attempt)
        Attempt.objects.filter(pk=self.attempt.pk).update(status=Attempt.Status.IN_PROGRESS)
        again = self.event("looking_away", 7000, 0.9, seq=7).json()
        self.assertEqual(again["accepted"], [7])
        self.assertEqual(again["status"], "in_progress")
        self.assertEqual(ProctorEvent.objects.filter(attempt=self.attempt).count(), 1)
        self.assertEqual(Violation.objects.filter(attempt=self.attempt, counted=True).count(), 1)

    def test_event_time_comes_from_its_age(self):
        self.event("face_too_close", 4000, 1, age_ms=90_000)
        ev = ProctorEvent.objects.get()
        self.assertAlmostEqual((timezone.now() - ev.occurred_at).total_seconds(), 90, delta=5)


class ProctorThresholdTests(MobileExamTestCase):
    def setUp(self):
        super().setUp()
        self.attempt = self.start()

    def counted(self):
        return list(Violation.objects.filter(attempt=self.attempt, counted=True).values_list("kind", flat=True))

    def test_a_glance_is_not_a_violation(self):
        res = self.event("looking_away", 2000, 0.9).json()
        self.assertEqual(res["status"], "in_progress")
        self.assertEqual(self.counted(), [])
        self.assertTrue(ProctorEvent.objects.filter(kind="looking_away").exists())

    def test_sustained_looking_away_locks(self):
        res = self.event("looking_away", 6500, 0.9).json()
        self.assertEqual(res["status"], "locked")
        self.assertEqual(res["violations"], 1)
        self.assertEqual(self.counted(), [Violation.Kind.LOOKING_AWAY])
        v = Violation.objects.get(attempt=self.attempt)
        self.assertIn("6.5 s", v.detail)
        self.assertIn("90%", v.detail)
        self.assertTrue(ProctorEvent.objects.get().escalated)
        ev = self.attempt.events.filter(kind=StudentEvent.Kind.VIOLATION).first()
        self.assertEqual(ev.subkind, "looking_away")
        self.assertIn("triggered a violation: looking away from the screen", describe_student(ev, None, {"answered": {}})["sentence"])

    def test_low_confidence_never_counts(self):
        res = self.event("looking_away", 9000, 0.4).json()
        self.assertEqual(res["status"], "in_progress")
        self.assertEqual(self.counted(), [])

    def test_repeated_short_looks_count_once(self):
        for _ in range(3):
            self.assertEqual(self.event("looking_away", 1600, 0.9).json()["status"], "in_progress")
        res = self.event("looking_away", 1600, 0.9).json()
        self.assertEqual(res["status"], "locked")
        self.assertEqual(self.counted(), [Violation.Kind.LOOKING_AWAY])
        self.assertIn("4 times within 120 s", Violation.objects.get(attempt=self.attempt).detail)
        self.assertEqual(ProctorEvent.objects.filter(escalated=True).count(), 4)

    def test_repeats_spread_over_time_do_not_count(self):
        for age in (400_000, 300_000, 200_000, 0):
            self.event("looking_away", 1600, 0.9, age_ms=age)
        self.assertEqual(self.counted(), [])

    def test_second_face_and_no_face(self):
        self.assertEqual(self.event("multiple_faces", 1500, 0.9).json()["status"], "in_progress")
        self.assertEqual(self.event("no_face", 4000, 1).json()["status"], "in_progress")
        self.assertEqual(self.event("multiple_faces", 2500, 0.9).json()["status"], "locked")
        self.assertEqual(self.counted(), [Violation.Kind.MULTIPLE_FACES])

    def test_camera_stopping_is_immediate(self):
        res = self.event("camera_ended", 0, 1).json()
        self.assertEqual(res["status"], "locked")
        self.assertEqual(self.counted(), [Violation.Kind.CAMERA_OFF])

    def test_distance_and_light_are_only_logged(self):
        for kind in ("face_too_far", "face_too_close", "poor_light", "tracking_unavailable"):
            self.event(kind, 600_000, 1)
        self.assertEqual(self.counted(), [])
        self.assertEqual(ProctorEvent.objects.count(), 4)

    def test_touch_attempts_count_only_when_repeated(self):
        self.event("long_press", 700, 1)
        self.event("selection", 0, 1)
        self.assertEqual(self.counted(), [])
        res = self.event("context_menu", 0, 1).json()
        self.assertEqual(res["status"], "locked")
        self.assertEqual(self.counted(), [Violation.Kind.LONG_PRESS])

    def test_events_before_the_start_are_not_counted(self):
        exam = self.make_exam(title="Later", starts_at=timezone.now() + timedelta(minutes=3))
        exam.mobile_proctored = True
        exam.save()
        c = Client()
        self.signin(c, exam=exam, ack=False)
        self.camera_on(c)
        res = self.event("multiple_faces", 9000, 1, browser=c).json()
        self.assertEqual(res["status"], "in_progress")
        attempt = exam.attempts.get(student=self.student)
        self.assertEqual(attempt.violation_count, 0)
        self.assertEqual(Violation.objects.get(attempt=attempt).action, Violation.Action.PRE_EXAM)


class ProctorLockoutTests(MobileExamTestCase):
    def unlock(self):
        res = self.faculty_client().post(f"/staff/exams/{self.exam.pk}/students/{self.student.pk}/action/", {"action": "unlock"})
        self.assertEqual(res.status_code, 200, res.content)

    def test_lock_then_submit(self):
        attempt = self.start()
        self.assertEqual(self.event("no_face", 6000, 1).json()["status"], "locked")
        # Locked: further camera flags are recorded, not counted.
        self.event("multiple_faces", 3000, 1)
        attempt.refresh_from_db()
        self.assertEqual(attempt.violation_count, 1)
        self.age_violations(attempt)
        self.unlock()
        res = self.event("looking_away", 8000, 0.95).json()
        self.assertEqual(res["status"], "submitted")
        attempt.refresh_from_db()
        self.assertEqual(attempt.submit_reason, Attempt.SubmitReason.VIOLATIONS)
        # Submitted: the page may not send more.
        self.assertEqual(self.event("no_face", 9000, 1).status_code, 409)

    def test_lock_lock_submit_policy(self):
        self.college.violation_policy = ViolationPolicy.LOCK_LOCK_SUBMIT
        self.college.save()
        attempt = self.start()
        self.assertEqual(self.event("orientation", 2500, 1).json()["status"], "locked")
        self.age_violations(attempt)
        self.unlock()
        self.assertEqual(self.event("camera_muted", 3500, 1).json()["status"], "locked")
        self.age_violations(attempt)
        self.unlock()
        self.assertEqual(self.post_json("/exam/api/violation/", {"kind": "tab_switch", "detail": "app switch"}).json()["status"], "submitted")

    def test_recovery_then_any_camera_violation_is_final(self):
        attempt = self.start()
        self.event("no_face", 6000, 1)
        code, _ = services.issue_recovery_code(attempt, actor=self.faculty, reason="camera bumped, confirmed")
        self.assertEqual(self.post_json("/exam/api/recover/", {"code": code}).status_code, 200)
        self.camera_on()
        self.ack()
        self.age_violations(attempt)
        res = self.event("multiple_faces", 2500, 0.9).json()
        self.assertEqual(res["status"], "submitted")
        attempt.refresh_from_db()
        self.assertEqual(attempt.submit_reason, Attempt.SubmitReason.FINAL_WARNING)


class SnapshotTests(MobileExamTestCase):
    def setUp(self):
        super().setUp()
        self.attempt = self.start()

    def upload(self, data=None, content_type="image/jpeg", client=None, **fields):
        return (client or self.client).post("/exam/api/snapshot/", {
            "image": SimpleUploadedFile("snap.jpg", jpeg() if data is None else data, content_type), "reason": "periodic", **fields,
        })

    def test_valid_snapshot_is_kept_until_retention(self):
        self.exam.snapshot_retention_days = 7
        self.exam.save()
        res = self.upload(reason="violation", kind="no_face")
        self.assertEqual(res.status_code, 200, res.content)
        snap = ProctorSnapshot.objects.get()
        self.assertEqual((snap.width, snap.height), (320, 240))
        self.assertEqual(snap.reason, "violation")
        self.assertEqual(snap.kind, "no_face")
        self.assertAlmostEqual((snap.expires_at - timezone.now()).total_seconds(), 7 * 86400, delta=60)

    def test_only_small_jpegs(self):
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 200
        self.assertEqual(self.upload(png).status_code, 415)  # labelled JPEG, is not
        self.assertEqual(self.upload(jpeg(), content_type="image/png").status_code, 415)
        self.assertEqual(self.upload(jpeg(pad=200 * 1024)).status_code, 413)
        self.assertEqual(self.upload(jpeg(width=1920, height=1080)).status_code, 413)
        self.assertEqual(self.upload(jpeg()[:-2]).status_code, 415)  # truncated
        self.assertEqual(self.client.post("/exam/api/snapshot/", {}).status_code, 400)
        self.assertEqual(ProctorSnapshot.objects.count(), 0)

    @override_settings(PROCTOR_SNAPSHOT_RATE=(2, 60))
    def test_upload_rate_is_limited(self):
        cache.clear()
        self.assertEqual(self.upload().status_code, 200)
        self.assertEqual(self.upload().status_code, 200)
        self.assertEqual(self.upload().status_code, 429)

    def test_no_uploads_after_submit(self):
        services.finalize(self.attempt, Attempt.SubmitReason.STUDENT)
        self.assertEqual(self.upload().status_code, 409)

    def test_faculty_of_the_college_can_view(self):
        self.upload()
        snap = ProctorSnapshot.objects.get()
        url = f"/staff/exams/{self.exam.pk}/snapshots/{snap.pk}/"
        res = self.faculty_client().get(url)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res["Content-Type"], "image/jpeg")
        self.assertEqual(res.content, jpeg())
        self.assertIn("no-store", res["Cache-Control"])
        self.assertEqual(self.faculty_client(self.admin).get(url).status_code, 200)

    def test_nobody_else_can_view(self):
        self.upload()
        snap = ProctorSnapshot.objects.get()
        url = f"/staff/exams/{self.exam.pk}/snapshots/{snap.pk}/"
        # Anonymous, and the student's own browser: sent to the staff login.
        self.assertEqual(Client().get(url).status_code, 302)
        self.assertEqual(self.client.get(url).status_code, 302)
        # Another college's faculty: not found.
        other = College.objects.create(name="Beta College")
        outsider = User.objects.create_user("beta_fac", password=TEST_PASSWORD, college=other, role=Role.FACULTY)
        self.assertEqual(self.faculty_client(outsider).get(url).status_code, 404)
        # Through another exam's URL (even one this faculty may run): not found.
        lab = self.make_exam(title="Other exam")
        self.assertEqual(self.faculty_client().get(f"/staff/exams/{lab.pk}/snapshots/{snap.pk}/").status_code, 404)
        # Faculty without a run grant when permissions are enforced: forbidden.
        self.college.enforce_exam_permissions = True
        self.college.save()
        self.assertEqual(self.faculty_client().get(url).status_code, 403)
        other_class = ClassGroup.objects.create(college=self.college, name="EE-B")
        ExamPermission.objects.create(college=self.college, user=self.faculty, class_group=other_class, can_run=True)
        self.assertEqual(self.faculty_client().get(url).status_code, 403)
        ExamPermission.objects.create(college=self.college, user=self.faculty, class_group=self.group, can_run=True)
        self.assertEqual(self.faculty_client().get(url).status_code, 200)

    def test_retention_purge(self):
        self.upload()
        self.upload()
        old, fresh = ProctorSnapshot.objects.order_by("id")
        ProctorSnapshot.objects.filter(pk=old.pk).update(expires_at=timezone.now() - timedelta(minutes=1))
        url = f"/staff/exams/{self.exam.pk}/snapshots/{old.pk}/"
        self.assertEqual(self.faculty_client().get(url).status_code, 404)  # expired: never served, even before the purge
        out = StringIO()
        call_command("close_expired_attempts", stdout=out)
        self.assertIn("deleted 1 expired camera snapshot", out.getvalue())
        self.assertEqual(list(ProctorSnapshot.objects.values_list("pk", flat=True)), [fresh.pk])
        self.assertEqual(services.purge_expired_snapshots(timezone.now() + timedelta(days=31)), 1)
        self.assertFalse(ProctorSnapshot.objects.exists())

    def test_proctoring_panel_is_audited(self):
        self.upload()
        self.event("looking_away", 7000, 0.9)
        url = f"/staff/exams/{self.exam.pk}/students/{self.student.pk}/proctoring/"
        data = self.faculty_client().get(url).json()
        self.assertEqual(len(data["snapshots"]), 1)
        labels = [t["label"] for t in data["timeline"]]
        self.assertIn("Looking away from the screen", labels)
        self.assertIn("Looking away (head turned or eyes off the screen)", labels)
        self.assertIn("Agreed to camera proctoring", labels)
        entry = AuditLog.objects.get(action="attempt.proctoring_view")
        self.assertEqual(entry.detail["roll_no"], self.student.roll_no)
        audit = self.faculty_client(self.admin).get("/college/audit/")
        self.assertContains(audit, f"viewed the camera snapshots of {self.student.name} ({self.student.roll_no})")
        # Not a mobile exam: no panel.
        lab = self.make_exam(title="Lab exam")
        self.assertEqual(self.faculty_client().get(f"/staff/exams/{lab.pk}/students/{self.student.pk}/proctoring/").status_code, 404)

    def test_attempt_page_shows_camera_record(self):
        self.upload()
        res = self.faculty_client().get(f"/staff/exams/{self.exam.pk}/students/{self.student.pk}/")
        self.assertContains(res, "Camera timeline")
        self.assertContains(res, f"/staff/exams/{self.exam.pk}/snapshots/")


class MonitorAndAuditTests(MobileExamTestCase):
    def test_monitor_rows_carry_camera_and_snapshot(self):
        attempt = self.start()
        self.client.post("/exam/api/snapshot/", {"image": SimpleUploadedFile("s.jpg", jpeg(), "image/jpeg")})
        self.event("face_too_far", 4000, 1)
        data = self.faculty_client().get(f"/staff/exams/{self.exam.pk}/monitor/data/").json()
        self.assertTrue(data["mobile"])
        row = next(r for r in data["rows"] if r["student"] == self.student.pk)
        self.assertTrue(row["mobile"])
        self.assertEqual(row["camera"], "on")
        self.assertEqual(row["proctor_flags"], 1)
        snap = ProctorSnapshot.objects.get()
        self.assertEqual(row["snapshot"]["url"], f"/staff/exams/{self.exam.pk}/snapshots/{snap.pk}/")
        self.assertFalse(row["attestation"])
        # Silent camera shows as such (never a violation).
        Attempt.objects.filter(pk=attempt.pk).update(camera_seen_at=timezone.now() - timedelta(minutes=3))
        row = services.row_for(self.exam, self.student, Attempt.objects.get(pk=attempt.pk))
        self.assertEqual(row["camera"], "silent")
        other = next(r for r in data["rows"] if r["student"] == self.students[1].pk)
        self.assertIsNone(other["snapshot"])

    def test_student_activity_sentences(self):
        self.start()
        self.proctor(camera="off")
        events = list(StudentEvent.objects.filter(exam=self.exam))
        sentences = " | ".join(r["sentence"] for r in student_rows(events, self.college))
        self.assertIn(f"{self.student.name} agreed to camera proctoring and turned on the front camera", sentences)
        self.assertIn(f"{self.student.name} passed the camera face check", sentences)
        self.assertIn(f"{self.student.name}'s camera stopped sending video", sentences)
        signin = StudentEvent.objects.get(exam=self.exam, kind=StudentEvent.Kind.SIGNIN)
        self.assertIn("on a phone", signin.detail)


class MobileCspTests(MobileExamTestCase):
    def test_only_the_mobile_exam_page_gets_camera_and_wasm(self):
        self.start()
        res = self.client.get("/exam/write/")
        self.assertEqual(res.status_code, 200)
        csp = res["Content-Security-Policy"]
        self.assertIn("script-src 'self' 'wasm-unsafe-eval';", csp)
        self.assertNotIn("'unsafe-eval'", csp.replace("'wasm-unsafe-eval'", ""))
        self.assertNotIn("unsafe-inline", csp)
        self.assertIn("camera=(self)", res["Permissions-Policy"])
        self.assertContains(res, "vendor/mediapipe/vision_bundle.js")
        self.assertContains(res, "face_landmarker.task")
        self.assertContains(res, f"deleted automatically {self.exam.snapshot_retention_days} days")
        # Any other page, including the lab exam page: unchanged.
        for res in (self.client.get("/exam/home/"), self.faculty_client().get(f"/staff/exams/{self.exam.pk}/monitor/")):
            self.assertIn("script-src 'self';", res["Content-Security-Policy"])
            self.assertIn("camera=()", res["Permissions-Policy"])
        lab = self.make_exam(title="Lab exam")
        lab_student = Student.objects.create(college=self.college, roll_no="R900", name="Lab Student", class_group=self.group)
        c = Client()
        self.signin(c, student=lab_student, exam=lab)
        res = c.get("/exam/write/")
        self.assertEqual(res.status_code, 200)
        self.assertIn("script-src 'self';", res["Content-Security-Policy"])
        self.assertIn("camera=()", res["Permissions-Policy"])
        self.assertNotContains(res, "vision_bundle.js")
