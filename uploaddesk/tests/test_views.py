"""Host routing, the student upload flow, barred students, and the faculty pages."""
from datetime import timedelta
from unittest import mock

import requests
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import AuditLog, College, Role, User
from exams.models import Attempt, Exam
from uploaddesk import jobs
from uploaddesk.models import Assignment, Match, Submission

from .helpers import ESSAY_A, ESSAY_B, TEST_PASSWORD, UploadDeskTestCase, make_docx, make_pdf, upload

UP = "uploaddesk.example.test"
ED = "examdesk.example.test"
TENANT = "6f1c1a52-2f43-4f7e-9d5e-0d3b7f1e2a11"
HOSTS = dict(UPLOADDESK_HOSTS=[UP], ALLOWED_HOSTS=[UP, ED, "testserver"])


@override_settings(**HOSTS)
class HostRoutingTests(UploadDeskTestCase):
    def test_upload_host_serves_the_student_page_at_root(self):
        r = self.client.get("/", HTTP_HOST=UP)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Submit your work")
        self.assertContains(r, "· UploadDesk</title>")
        self.assertEqual(r["Cache-Control"], "no-store")

    def test_examdesk_host_is_unchanged(self):
        r = self.client.get("/", HTTP_HOST=ED)
        self.assertEqual(r.status_code, 200)
        self.assertNotContains(r, "Submit your work")
        self.assertContains(r, "Start my examination")

    def test_staff_and_exam_pages_do_not_exist_on_the_upload_host(self):
        for path in ("/staff/", "/staff/uploads/", "/college/settings/", "/exam/", "/django-admin/", "/login/"):
            self.assertEqual(self.client.get(path, HTTP_HOST=UP).status_code, 404, path)
        self.assertEqual(self.client.get("/healthz/live/", HTTP_HOST=UP).status_code, 200)

    def test_student_pages_on_the_examdesk_host_redirect_to_the_upload_host(self):
        r = self.client.get("/upload/", HTTP_HOST=ED)
        self.assertRedirects(r, f"https://{UP}/", fetch_redirect_response=False)

    def test_unknown_host_is_refused(self):
        self.assertEqual(self.client.get("/", HTTP_HOST="evil.example").status_code, 400)

    def test_session_cookie_is_host_only(self):
        a = self.make_assignment()
        r = self.client.post("/", {"code": a.code, "roll_no": "R001", "student_id": "SID1"}, HTTP_HOST=UP)
        self.assertEqual(r.status_code, 302)
        cookie = r.cookies["sessionid"]
        self.assertEqual(cookie["domain"], "")
        # The upload-host session is not a staff session on the ExamDesk host.
        self.assertEqual(self.client.get("/staff/uploads/", HTTP_HOST=ED).status_code, 302)


@override_settings(**HOSTS)
class StudentFlowTests(UploadDeskTestCase):
    def signin(self, a, roll="R001", sid="SID1"):
        return self.client.post("/", {"code": a.code.lower(), "roll_no": roll, "student_id": sid}, HTTP_HOST=UP)

    def post_file(self, data, name):
        return self.client.post("/submission/upload/", {"file": upload(data, name)}, HTTP_HOST=UP)

    def test_signin_upload_receipt_and_resubmission(self):
        a = self.make_assignment()
        self.assertRedirects(self.signin(a), "/submission/", fetch_redirect_response=False)
        page = self.client.get("/submission/", HTTP_HOST=UP)
        self.assertContains(page, "Biology essay")
        self.assertContains(page, 'enctype="multipart/form-data"')
        with self.captureOnCommitCallbacks(execute=True):
            r = self.post_file(make_docx(ESSAY_A), "essay.docx")
        sub = Submission.objects.get()
        self.assertRedirects(r, f"/submission/receipt/{sub.pk}/", fetch_redirect_response=False)
        receipt = self.client.get(r["Location"], HTTP_HOST=UP)
        self.assertContains(receipt, sub.sha256)
        self.assertEqual(len(sub.sha256), 64)
        self.assertEqual(sub.original_name, "essay.docx")
        self.assertNotIn("essay", sub.file.name)  # stored under a random name
        entry = AuditLog.objects.get(action="upload.submit")
        self.assertEqual(entry.detail["roll_no"], "R001")
        self.assertIsNone(entry.actor)
        self.client.login(username="alpha_admin", password=TEST_PASSWORD)
        log = self.client.get("/college/audit/", HTTP_HOST=ED)
        self.assertContains(log, "Student 1 submitted a document to Biology essay (ACDEFG)")
        self.assertContains(log, "Version 1 received: DOCX")
        with self.captureOnCommitCallbacks(execute=True):
            self.post_file(make_pdf(ESSAY_B), "essay-v2.pdf")
        self.assertEqual(Submission.objects.filter(is_current=True).get().version, 2)
        self.assertEqual(Submission.objects.count(), 2)

    def test_resubmission_refused_when_not_allowed(self):
        a = self.make_assignment(allow_resubmission=False)
        self.signin(a)
        self.post_file(make_docx(ESSAY_A), "essay.docx")
        r = self.post_file(make_docx(ESSAY_B), "essay.docx")
        self.assertEqual(r.status_code, 403)
        self.assertContains(r, "does not accept a second upload", status_code=403)
        self.assertEqual(Submission.objects.count(), 1)

    def test_closed_window_refuses_uploads(self):
        a = self.make_assignment()
        self.signin(a)
        Assignment.objects.filter(pk=a.pk).update(closes_at=timezone.now() - timedelta(minutes=1))
        r = self.post_file(make_docx(ESSAY_A), "essay.docx")
        self.assertEqual(r.status_code, 403)
        self.assertEqual(Submission.objects.count(), 0)

    def test_bad_files_are_refused_with_a_message(self):
        a = self.make_assignment(accept_pdf=False)
        self.signin(a)
        r = self.post_file(make_pdf(ESSAY_A), "essay.pdf")
        self.assertContains(r, "accepts Word (.docx) only", status_code=400)
        r = self.post_file(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 600, "essay.doc")
        self.assertContains(r, "old Word .doc", status_code=400)
        self.assertEqual(Submission.objects.count(), 0)

    def test_wrong_credentials_and_other_class(self):
        a = self.make_assignment()
        self.assertEqual(self.signin(a, sid="WRONG").status_code, 400)
        self.assertEqual(self.signin(a, roll="NOPE").status_code, 400)
        Assignment.objects.filter(pk=a.pk).update(status=Assignment.Status.DRAFT)
        self.assertEqual(self.signin(a).status_code, 400)
        self.assertEqual(self.client.get("/submission/", HTTP_HOST=UP).status_code, 302)

    def test_template_download_for_signed_in_student(self):
        from uploaddesk import services

        a = self.make_assignment()
        f = upload(make_docx(["Starter text."]), "starter.docx")
        data, ex, sha = services.read_upload(f, ["docx", "pdf"])
        tpl = services.save_template(a, f, data, ex, sha, self.faculty)
        self.signin(a)
        r = self.client.get(f"/submission/template/{tpl.pk}/", HTTP_HOST=UP)
        self.assertEqual(r.status_code, 200)
        self.assertIn("attachment", r["Content-Disposition"])
        self.assertEqual(b"".join(r.streaming_content), data)


@override_settings(**HOSTS, AXONDESK_INTEGRITY_TOKEN="test-integrity-token", AXONDESK_INTEGRITY_URL="https://axon.example/api/v1/integrity/barred/")
class BarredStudentTests(UploadDeskTestCase):
    def setUp(self):
        super().setUp()
        self.college.axondesk_tenant_ids = TENANT
        self.college.save()

    def answer(self, barred=False, status=200):
        resp = mock.Mock(status_code=status)
        resp.json.return_value = {"tenant": TENANT, "roll": "R001", "known": True, "barred": barred,
                                  "reason": "Caught with a phone in Lab 2" if barred else "", "since": "2026-12-01T10:00:00+05:30" if barred else None}
        return resp

    def signin(self, a):
        return self.client.post("/", {"code": a.code, "roll_no": "R001", "student_id": "SID1"}, HTTP_HOST=UP)

    def test_barred_in_axondesk_cannot_sign_in(self):
        a = self.make_assignment()
        with mock.patch("uploaddesk.integrity.requests.post", return_value=self.answer(barred=True)) as post:
            r = self.signin(a)
        self.assertEqual(r.status_code, 403)
        self.assertContains(r, "barred you from submissions", status_code=403)
        kwargs = post.call_args.kwargs
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer test-integrity-token")
        self.assertEqual(kwargs["json"], {"tenant": TENANT, "roll": "R001"})
        entry = AuditLog.objects.get(action="upload.refused")
        self.assertIn("Caught with a phone", entry.detail["reason"])
        self.assertNotIn("upload_seat", self.client.session)

    def test_barred_after_sign_in_cannot_upload(self):
        a = self.make_assignment()
        with mock.patch("uploaddesk.integrity.requests.post", return_value=self.answer(barred=False)):
            self.assertEqual(self.signin(a).status_code, 302)
        from django.core.cache import cache

        cache.clear()  # the bar is set in AxonDesk; the short cache has expired
        with mock.patch("uploaddesk.integrity.requests.post", return_value=self.answer(barred=True)):
            r = self.client.post("/submission/upload/", {"file": upload(make_docx(ESSAY_A), "a.docx")}, HTTP_HOST=UP)
        self.assertEqual(r.status_code, 403)
        self.assertEqual(Submission.objects.count(), 0)

    def test_not_barred_may_upload_and_answer_is_cached(self):
        a = self.make_assignment()
        with mock.patch("uploaddesk.integrity.requests.post", return_value=self.answer(barred=False)) as post:
            self.signin(a)
            self.client.post("/submission/upload/", {"file": upload(make_docx(ESSAY_A), "a.docx")}, HTTP_HOST=UP)
        self.assertEqual(Submission.objects.count(), 1)
        self.assertEqual(post.call_count, 1)

    def test_unreachable_fails_closed_by_default(self):
        a = self.make_assignment()
        with mock.patch("uploaddesk.integrity.requests.post", side_effect=requests.ConnectionError("down")):
            r = self.signin(a)
        self.assertEqual(r.status_code, 403)
        self.assertContains(r, "could not be reached", status_code=403)
        with mock.patch("uploaddesk.integrity.requests.post", return_value=self.answer(status=500)):
            from django.core.cache import cache

            cache.clear()
            self.assertEqual(self.signin(a).status_code, 403)

    @override_settings(UPLOADDESK_INTEGRITY_FAIL_MODE="open")
    def test_unreachable_fails_open_when_configured(self):
        a = self.make_assignment()
        with mock.patch("uploaddesk.integrity.requests.post", side_effect=requests.Timeout("slow")):
            self.assertEqual(self.signin(a).status_code, 302)

    def test_not_asked_when_the_assignment_opts_out_or_no_tenant(self):
        a = self.make_assignment(check_axondesk=False)
        with mock.patch("uploaddesk.integrity.requests.post") as post:
            self.assertEqual(self.signin(a).status_code, 302)
        post.assert_not_called()

    def test_examdesk_auto_submitted_cheater_refused_when_enabled(self):
        now = timezone.now()
        exam = Exam.objects.create(college=self.college, title="Mid-term", starts_at=now - timedelta(days=2), ends_at=now - timedelta(days=2) + timedelta(hours=1), status="closed")
        Attempt.objects.create(exam=exam, student=self.students[0], seed=1, deadline=now, session_token_hash="x" * 64,
                               status=Attempt.Status.SUBMITTED, submit_reason=Attempt.SubmitReason.VIOLATIONS)
        a = self.make_assignment(check_axondesk=False, refuse_examdesk_cheaters=True)
        r = self.signin(a)
        self.assertEqual(r.status_code, 403)
        self.assertContains(r, "submitted automatically for cheating", status_code=403)
        b = self.make_assignment(check_axondesk=False, refuse_examdesk_cheaters=False, code="CDEFGH")
        self.assertEqual(self.client.post("/", {"code": b.code, "roll_no": "R001", "student_id": "SID1"}, HTTP_HOST=UP).status_code, 302)


@override_settings(UPLOADDESK_EMBEDDING="lexical")
class StaffPagesTests(UploadDeskTestCase):
    def setUp(self):
        super().setUp()
        self.client.login(username="alpha_fac", password=TEST_PASSWORD)

    def test_create_publish_and_close(self):
        now = timezone.localtime()
        r = self.client.post(reverse("upload_new"), {
            "title": "Lab 4", "kind": "practical", "classes": [self.group.pk], "instructions": "Write the program.",
            "opens_at": (now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M"), "closes_at": (now + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M"),
            "accept_docx": "on", "accept_pdf": "on", "allow_resubmission": "on", "contains_code": "on",
            "exact_threshold": 25, "reworded_threshold": 30, "passage_similarity": 80, "code_threshold": 40, "common_share": 40,
            "check_axondesk": "on",
        })
        a = Assignment.objects.get()
        self.assertRedirects(r, reverse("upload_detail", args=[a.pk]))
        self.assertTrue(a.contains_code)
        self.client.post(reverse("upload_publish", args=[a.pk]))
        a.refresh_from_db()
        self.assertEqual(a.status, "published")
        self.assertEqual(len(a.code), 6)
        self.client.post(reverse("upload_close", args=[a.pk]))
        a.refresh_from_db()
        self.assertEqual(a.status, "closed")
        actions = list(AuditLog.objects.order_by("created_at").values_list("action", flat=True))
        self.assertEqual(actions, ["upload.create", "upload.publish", "upload.close"])

    def test_results_pair_review_csv_and_audit(self):
        from uploaddesk import services

        a = self.make_assignment()
        subs = []
        for st, essay, name in ((self.students[0], ESSAY_A, "a.docx"), (self.students[1], ESSAY_A, "b.docx"), (self.students[2], ESSAY_B, "c.docx")):
            f = upload(make_docx(essay), name)
            data, ex, sha = services.read_upload(f, ["docx", "pdf"])
            with self.captureOnCommitCallbacks(execute=True):
                subs.append(services.save_submission(a, st, f, data, ex, sha, None))
        jobs.run_pending()
        m = Match.objects.get(flagged=True)
        r = self.client.get(reverse("upload_results", args=[a.pk]))
        self.assertContains(r, "Exact copy")
        self.assertContains(r, "Student 1")
        r = self.client.get(reverse("upload_pair", args=[a.pk, m.pk]))
        self.assertContains(r, '<mark class="m-exact">')
        self.assertContains(r, "chloroplasts")
        r = self.client.post(reverse("upload_pair_review", args=[a.pk, m.pk]), {"review": "confirmed", "note": "Identical essays"})
        m.refresh_from_db()
        self.assertEqual((m.review, m.reviewed_by), ("confirmed", self.faculty))
        entry = AuditLog.objects.get(action="upload.review")
        self.assertIn("Confirmed copying", entry.detail["outcome"])
        csv_text = self.client.get(reverse("upload_results_csv", args=[a.pk])).content.decode()
        self.assertIn("Confirmed copying", csv_text)
        self.assertIn(subs[0].sha256, csv_text)
        progress = self.client.get(reverse("upload_progress", args=[a.pk])).json()
        self.assertEqual((progress["busy"], progress["flagged"], progress["submissions"]), (False, 1, 3))
        self.assertEqual(self.client.get(reverse("upload_detail", args=[a.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse("upload_list")).status_code, 200)
        file_resp = self.client.get(reverse("upload_submission_file", args=[a.pk, subs[0].pk]))
        self.assertEqual(file_resp.status_code, 200)
        self.client.login(username="alpha_admin", password=TEST_PASSWORD)
        log = self.client.get(reverse("audit_log"))
        self.assertContains(log, "Not reviewed → Confirmed copying for R002 and R001")

    def test_other_college_cannot_see(self):
        a = self.make_assignment()
        other = College.objects.create(name="Beta College")
        User.objects.create_user("beta_fac", password=TEST_PASSWORD, college=other, role=Role.FACULTY)
        self.client.login(username="beta_fac", password=TEST_PASSWORD)
        self.assertEqual(self.client.get(reverse("upload_detail", args=[a.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse("upload_results_csv", args=[a.pk])).status_code, 404)

    def test_students_cannot_reach_staff_pages(self):
        self.client.logout()
        self.assertEqual(self.client.get(reverse("upload_list")).status_code, 302)
