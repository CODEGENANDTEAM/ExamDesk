"""Departments and subjects, lab-PC registry, examination permissions, mark for review,
the student dashboard and history, marks per question, receipts, command search and alerts."""
import csv
import io
import json
from datetime import timedelta

from django.test import Client
from django.utils import timezone

from academics.models import ClassGroup, Department, Question, Student, Subject
from accounts.models import AuditLog, College, Role, User
from exams import permissions, services
from exams.consumers import MonitorConsumer
from exams.models import Attempt, Exam, ExamPermission, LabComputer, SignInLog

from .helpers import TENANT, TEST_PASSWORD, AttestationSigner, ExamDeskTestCase


def staff_client(user):
    c = Client()
    c.force_login(user)
    return c


# ---------------------------------------------------------------------- departments and subjects
class DepartmentSubjectTests(ExamDeskTestCase):
    def setUp(self):
        super().setUp()
        self.adm = staff_client(self.admin)

    def test_admin_creates_edits_and_deletes(self):
        res = self.adm.post("/college/departments/", {"name": "Computer Science", "code": "cs"})
        self.assertEqual(res.status_code, 302)
        dept = Department.objects.get(college=self.college, name="Computer Science")
        self.assertEqual(dept.code, "CS")
        res = self.adm.post("/college/subjects/", {"name": "DBMS", "code": "cs-204", "department": dept.pk})
        self.assertEqual(res.status_code, 302)
        subj = Subject.objects.get(college=self.college, name="DBMS")
        self.assertEqual((subj.department, subj.code), (dept, "CS-204"))
        self.adm.post(f"/college/classes/{self.group.pk}/", {"name": self.group.name, "department": dept.pk})
        self.group.refresh_from_db()
        self.assertEqual(self.group.department, dept)
        self.assertTrue(AuditLog.objects.filter(action="department.create").exists())
        self.assertTrue(AuditLog.objects.filter(action="subject.create").exists())
        # Deleting the department keeps subjects and classes (SET_NULL).
        self.adm.post(f"/college/departments/{dept.pk}/", {"delete": "1"})
        subj.refresh_from_db()
        self.group.refresh_from_db()
        self.assertIsNone(subj.department)
        self.assertIsNone(self.group.department)

    def test_inline_validation(self):
        Department.objects.create(college=self.college, name="Physics")
        res = self.adm.post("/college/departments/", {"name": "physics"})
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "A department with that name exists.")
        res = self.adm.post("/college/subjects/", {"name": ""})
        self.assertContains(res, "This field is required.")

    def test_admin_only_and_tenant_isolation(self):
        fac = staff_client(self.faculty)
        for url in ("/college/departments/", "/college/subjects/"):
            self.assertEqual(fac.get(url).status_code, 403)
        beta = College.objects.create(name="Beta")
        foreign = Department.objects.create(college=beta, name="Beta dept")
        foreign_subj = Subject.objects.create(college=beta, name="Beta subj")
        self.assertEqual(self.adm.get(f"/college/departments/{foreign.pk}/").status_code, 404)
        self.assertEqual(self.adm.get(f"/college/subjects/{foreign_subj.pk}/").status_code, 404)
        res = self.adm.post("/college/subjects/", {"name": "X", "department": foreign.pk})
        self.assertEqual(res.status_code, 200)  # not a valid choice
        self.assertFalse(Subject.objects.filter(name="X").exists())

    def test_question_subject_and_exam_pool(self):
        subj = Subject.objects.create(college=self.college, name="Networks")
        fac = staff_client(self.faculty)
        data = {"text": "What is TCP?", "subject": subj.pk, "correct": 1}
        data.update({f"option_{i}": f"opt {i}" for i in range(1, 5)})
        self.assertEqual(fac.post("/staff/questions/new/", data).status_code, 302)
        q = Question.objects.get(text="What is TCP?")
        self.assertEqual(q.subject, subj)
        self.assertEqual(q.options.count(), 4)
        exam = self.make_exam(publish=False, n=1)
        exam.subject = subj
        exam.save()
        self.assertEqual(list(exam.question_pool()), [q])
        exam.num_questions = 2
        exam.save()
        with self.assertRaises(services.ExamError):
            services.publish_exam(exam)

    def test_question_import_subject_column(self):
        from academics import imports

        Subject.objects.create(college=self.college, name="Operating Systems", code="CS-301")
        rows = [["question", "option_a", "option_b", "option_c", "option_d", "correct", "subject"],
                ["Q1", "a", "b", "c", "d", "A", "cs-301"], ["Q2", "a", "b", "c", "d", "B", "Unknown subject"]]
        parsed = imports.parse_questions(rows, self.college)
        self.assertFalse(parsed[0]["errors"])
        self.assertIn("unknown subject", parsed[1]["errors"][0])
        imports.commit_questions(self.college, self.faculty, parsed)
        self.assertEqual(Question.objects.get(text="Q1").subject.code, "CS-301")


# ---------------------------------------------------------------------- lab-PC registry
class LabComputerRegistryTests(ExamDeskTestCase):
    def setUp(self):
        super().setUp()
        self.college.axondesk_tenant_ids = TENANT
        self.college.save()
        self.signer = AttestationSigner()
        self.signer.install()

    def attest(self, client=None, student=None, sub="2b0a6a8e-1111-4c1e-9a11-1234567890ab", host="LAB1-PC07"):
        client = client or self.client
        res = self.signin(client=client, student=student)
        nonce = res.json()["nonce"]
        return self.post_json("/exam/api/signin/attest/", {"token": self.signer.token(nonce, sub=sub, host=host)}, client=client)

    def test_verified_pcs_are_recorded(self):
        res = self.attest()
        self.assertEqual(res.status_code, 200)
        pc = LabComputer.objects.get(college=self.college)
        self.assertEqual((pc.hostname, pc.device_id, pc.status, pc.seen_count), ("LAB1-PC07", "2b0a6a8e-1111-4c1e-9a11-1234567890ab", "pending", 1))
        self.attest(client=Client(), student=self.students[1])
        pc.refresh_from_db()
        self.assertEqual(pc.seen_count, 2)
        self.assertGreaterEqual(pc.last_seen_at, pc.first_seen_at)

    def test_enforcement_refuses_unknown_pending_and_revoked(self):
        self.college.require_authorised_pcs = True
        self.college.save()
        res = self.attest()
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.json()["error"], "device_unauthorised")
        self.assertIn("LAB1-PC07", res.json()["message"])
        self.assertIn("authorised examination computers", res.json()["message"])
        self.assertFalse(Attempt.objects.exists())
        self.assertTrue(SignInLog.objects.filter(reason="device_unauthorised").exists())
        pc = LabComputer.objects.get()
        pc.status = LabComputer.Status.AUTHORISED
        pc.save()
        self.assertEqual(self.attest(client=Client()).status_code, 200)
        pc.status = LabComputer.Status.REVOKED
        pc.save()
        self.assertEqual(self.attest(client=Client(), student=self.students[1]).status_code, 403)

    def test_setting_off_admits_unregistered(self):
        self.assertEqual(self.attest().status_code, 200)

    def test_invigilator_override_still_works_and_is_audited(self):
        self.college.require_authorised_pcs = True
        self.college.save()
        self.assertEqual(self.attest().status_code, 403)
        fac = staff_client(self.faculty)
        fac.post(f"/staff/exams/{self.exam.pk}/students/{self.student.pk}/action/", {"action": "allow_unverified"})
        res = self.signin()
        self.assertEqual(res.json()["next"], "/exam/home/")
        self.assertTrue(AuditLog.objects.filter(action="attempt.allow_unverified").exists())
        ev = self.attempt_for().events.get(kind="signin")
        self.assertIn("waived by the invigilator", ev.detail)

    def test_admin_authorise_revoke_label_and_bulk(self):
        self.attest()
        self.attest(client=Client(), student=self.students[1], sub="3c0a6a8e-1111-4c1e-9a11-1234567890ab", host="LAB1-PC08")
        adm = staff_client(self.admin)
        pc = LabComputer.objects.get(hostname="LAB1-PC07")
        adm.post(f"/college/lab-pcs/{pc.pk}/", {"action": "authorise"})
        pc.refresh_from_db()
        self.assertEqual((pc.status, pc.decided_by), ("authorised", self.admin))
        adm.post(f"/college/lab-pcs/{pc.pk}/", {"action": "label", "label": "Lab 1"})
        adm.post(f"/college/lab-pcs/{pc.pk}/", {"action": "revoke"})
        pc.refresh_from_db()
        self.assertEqual((pc.status, pc.label), ("revoked", "Lab 1"))
        adm.post("/college/lab-pcs/authorise-pending/")
        self.assertEqual(LabComputer.objects.get(hostname="LAB1-PC08").status, "authorised")
        self.assertEqual(LabComputer.objects.get(hostname="LAB1-PC07").status, "revoked")  # only pending ones
        for action in ("labpc.authorise", "labpc.revoke", "labpc.update"):
            self.assertTrue(AuditLog.objects.filter(action=action).exists(), action)
        res = adm.get("/college/lab-pcs/", {"view": "authorised"})
        self.assertEqual([pc.hostname for pc in res.context["page"]], ["LAB1-PC08"])

    def test_admin_only_and_tenant_isolation(self):
        self.attest()
        pc = LabComputer.objects.get()
        fac = staff_client(self.faculty)
        self.assertEqual(fac.get("/college/lab-pcs/").status_code, 403)
        self.assertEqual(fac.post(f"/college/lab-pcs/{pc.pk}/", {"action": "authorise"}).status_code, 403)
        beta = College.objects.create(name="Beta")
        beta_admin = User.objects.create_user("beta_admin", password=TEST_PASSWORD, college=beta, role=Role.ADMIN)
        c = staff_client(beta_admin)
        self.assertEqual(c.post(f"/college/lab-pcs/{pc.pk}/", {"action": "authorise"}).status_code, 404)
        self.assertNotContains(c.get("/college/lab-pcs/"), "LAB1-PC07")

    def test_settings_toggle_is_audited(self):
        adm = staff_client(self.admin)
        res = adm.post("/college/settings/", {
            "allowed_networks": "", "axondesk_tenant_ids": TENANT, "require_authorised_pcs": "on",
            "violation_policy": "lock_then_submit",
        })
        self.assertEqual(res.status_code, 302)
        self.college.refresh_from_db()
        self.assertTrue(self.college.require_authorised_pcs)
        entry = AuditLog.objects.filter(action="college.settings").latest("created_at")
        self.assertIn("require_authorised_pcs", entry.detail["changes"])


# ---------------------------------------------------------------------- examination permissions
class ExamPermissionTests(ExamDeskTestCase):
    def setUp(self):
        super().setUp()
        self.dept = Department.objects.create(college=self.college, name="CS")
        self.subject = Subject.objects.create(college=self.college, name="Python", department=self.dept)
        self.other_group = ClassGroup.objects.create(college=self.college, name="EE-A")
        self.fac = staff_client(self.faculty)

    def enforce(self):
        self.college.enforce_exam_permissions = True
        self.college.save()
        self.faculty.refresh_from_db()

    def grant(self, **kw):
        return ExamPermission.objects.create(college=self.college, user=self.faculty, **kw)

    def exam_post(self, classes, subject=None):
        data = {"title": "Perm exam", "classes": classes, "num_questions": 5, "duration_minutes": 20,
                "starts_at": "2030-01-01T10:00", "ends_at": "2030-01-01T11:00"}
        if subject:
            data["subject"] = subject
        return self.fac.post("/staff/exams/new/", data)

    def test_not_enforced_keeps_old_behaviour(self):
        self.assertEqual(self.fac.get(f"/staff/exams/{self.exam.pk}/monitor/").status_code, 200)
        self.assertEqual(self.exam_post([self.group.pk]).status_code, 302)

    def test_enforced_without_grants_blocks_everything(self):
        self.enforce()
        for url in (f"/staff/exams/{self.exam.pk}/", f"/staff/exams/{self.exam.pk}/monitor/", f"/staff/exams/{self.exam.pk}/monitor/data/",
                    f"/staff/exams/{self.exam.pk}/results/", f"/staff/exams/{self.exam.pk}/results.csv", f"/staff/exams/{self.exam.pk}/projector/"):
            self.assertEqual(self.fac.get(url).status_code, 403, url)
        res = self.fac.post(f"/staff/exams/{self.exam.pk}/students/{self.student.pk}/action/", {"action": "allow_move"})
        self.assertEqual(res.status_code, 403)
        res = self.exam_post([self.group.pk])
        self.assertEqual(res.status_code, 200)
        self.assertFalse(Exam.objects.filter(title="Perm exam").exists())
        self.assertNotContains(self.fac.get("/staff/exams/"), "Unit test")
        # The admin is never restricted.
        self.assertEqual(staff_client(self.admin).get(f"/staff/exams/{self.exam.pk}/monitor/").status_code, 200)

    def test_class_grant_covers_its_classes_only(self):
        self.enforce()
        self.grant(class_group=self.group)
        self.assertEqual(self.fac.get(f"/staff/exams/{self.exam.pk}/monitor/").status_code, 200)
        self.assertEqual(self.exam_post([self.group.pk]).status_code, 302)
        res = self.exam_post([self.group.pk, self.other_group.pk])
        self.assertEqual(res.status_code, 200)  # other_group is not even offered
        self.assertEqual(Exam.objects.filter(title="Perm exam").count(), 1)
        # A subject outside the grants is refused too.
        res = self.exam_post([self.group.pk], subject=self.subject.pk)
        self.assertEqual(res.status_code, 200)

    def test_department_grant_covers_subjects_and_classes(self):
        self.enforce()
        self.group.department = self.dept
        self.group.save()
        self.grant(department=self.dept)
        Question.objects.filter(college=self.college).update(subject=self.subject)
        self.assertEqual(self.exam_post([self.group.pk], subject=self.subject.pk).status_code, 302)
        exam = Exam.objects.get(title="Perm exam")
        self.assertTrue(permissions.exam_allowed(self.faculty, exam, permissions.RUN))

    def test_run_only_grant_cannot_edit_or_publish(self):
        draft = self.make_exam(publish=False, title="Draft")
        self.enforce()
        self.grant(class_group=self.group, can_create=False, can_run=True)
        self.assertEqual(self.fac.get(f"/staff/exams/{self.exam.pk}/monitor/").status_code, 200)
        self.assertEqual(self.fac.get(f"/staff/exams/{draft.pk}/edit/").status_code, 403)
        self.assertEqual(self.fac.post(f"/staff/exams/{draft.pk}/publish/").status_code, 403)
        draft.refresh_from_db()
        self.assertEqual(draft.status, Exam.Status.DRAFT)
        self.assertEqual(self.fac.get(f"/staff/exams/{draft.pk}/").status_code, 200)  # visible, read-only

    def test_create_only_grant_cannot_run(self):
        self.enforce()
        self.grant(class_group=self.group, can_create=True, can_run=False)
        self.assertEqual(self.fac.get(f"/staff/exams/{self.exam.pk}/monitor/").status_code, 403)
        self.assertEqual(self.fac.post(f"/staff/exams/{self.exam.pk}/close/").status_code, 403)

    def test_websocket_consumer_checks_run_permission(self):
        from asgiref.sync import async_to_sync

        self.enforce()
        consumer = MonitorConsumer()
        consumer.exam_id = self.exam.pk
        consumer.scope = {"user": self.faculty}
        self.assertFalse(async_to_sync(consumer._allowed)())
        self.grant(class_group=self.group)
        self.assertTrue(async_to_sync(consumer._allowed)())

    def test_admin_manages_grants_with_audit(self):
        adm = staff_client(self.admin)
        res = adm.post("/college/permissions/", {"user": self.faculty.pk, "scope": "subject", "subject": self.subject.pk, "can_create": "on", "can_run": "on"})
        self.assertEqual(res.status_code, 302)
        grant = ExamPermission.objects.get()
        self.assertEqual((grant.subject, grant.department, grant.class_group), (self.subject, None, None))
        self.assertTrue(AuditLog.objects.filter(action="permission.grant").exists())
        # Missing scope object, duplicate, neither flag: inline errors.
        self.assertContains(adm.post("/college/permissions/", {"user": self.faculty.pk, "scope": "class", "can_run": "on"}), "Choose the class")
        self.assertContains(adm.post("/college/permissions/", {"user": self.faculty.pk, "scope": "subject", "subject": self.subject.pk, "can_run": "on"}), "already has a grant")
        self.assertContains(adm.post("/college/permissions/", {"user": self.faculty.pk, "scope": "department", "department": self.dept.pk}), "at least one")
        adm.post(f"/college/permissions/{grant.pk}/delete/")
        self.assertFalse(ExamPermission.objects.exists())
        self.assertTrue(AuditLog.objects.filter(action="permission.revoke").exists())
        self.assertEqual(self.fac.get("/college/permissions/").status_code, 403)

    def test_cannot_grant_foreign_objects(self):
        beta = College.objects.create(name="Beta")
        beta_fac = User.objects.create_user("beta_fac", password=TEST_PASSWORD, college=beta, role=Role.FACULTY)
        foreign = ClassGroup.objects.create(college=beta, name="Beta class")
        adm = staff_client(self.admin)
        adm.post("/college/permissions/", {"user": beta_fac.pk, "scope": "class", "class_group": self.group.pk, "can_run": "on"})
        adm.post("/college/permissions/", {"user": self.faculty.pk, "scope": "class", "class_group": foreign.pk, "can_run": "on"})
        self.assertFalse(ExamPermission.objects.exists())


# ---------------------------------------------------------------------- mark for review
class MarkForReviewTests(ExamDeskTestCase):
    def test_mark_is_persisted_and_reported(self):
        self.signin()
        res = self.post_json("/exam/api/mark/", {"position": 3, "marked": True})
        self.assertEqual(res.status_code, 200)
        self.assertTrue(self.attempt_for().items.get(position=3).marked_for_review)
        state = self.client.get("/exam/api/state/").json()
        self.assertEqual(state["marked"], [3])
        self.assertTrue(self.client.get("/exam/api/q/3/").json()["question"]["marked"])
        self.post_json("/exam/api/mark/", {"position": 3, "marked": False})
        self.assertEqual(self.client.get("/exam/api/state/").json()["marked"], [])

    def test_bad_requests(self):
        self.signin()
        self.assertEqual(self.post_json("/exam/api/mark/", {"position": "3", "marked": True}).status_code, 400)
        self.assertEqual(self.post_json("/exam/api/mark/", {"position": 3, "marked": 1}).status_code, 400)
        self.assertEqual(self.post_json("/exam/api/mark/", {"position": 99, "marked": True}).status_code, 404)
        self.assertEqual(self.post_json("/exam/api/mark/", {"position": 1, "marked": True}, client=Client()).status_code, 401)

    def test_refused_before_ack_while_locked_and_after_submit(self):
        self.signin(ack=False)
        self.assertEqual(self.post_json("/exam/api/mark/", {"position": 1, "marked": True}).status_code, 425)
        self.ack()
        services.record_violation(self.attempt_for(), "tab_switch")
        self.assertEqual(self.post_json("/exam/api/mark/", {"position": 1, "marked": True}).status_code, 423)
        services.finalize(self.attempt_for(), Attempt.SubmitReason.FACULTY)
        self.assertEqual(self.post_json("/exam/api/mark/", {"position": 1, "marked": True}).status_code, 409)
        self.assertFalse(self.attempt_for().items.filter(marked_for_review=True).exists())

    def test_staff_attempt_page_shows_marked_count(self):
        self.signin()
        self.post_json("/exam/api/mark/", {"position": 2, "marked": True})
        res = staff_client(self.faculty).get(f"/staff/exams/{self.exam.pk}/students/{self.student.pk}/")
        self.assertEqual(res.context["marked"], 1)


# ---------------------------------------------------------------------- student dashboard and history
class StudentDashboardTests(ExamDeskTestCase):
    def past_attempt(self, student, title, published=True):
        exam = self.make_exam(title=title, starts_at=timezone.now() - timedelta(days=3, hours=1), ends_at=timezone.now() - timedelta(days=3))
        attempt = services.create_attempt(exam, student, token_hash="x" * 64, ip=None)
        services.finalize(attempt, Attempt.SubmitReason.STUDENT)
        services.close_exam(exam)
        Exam.objects.filter(pk=exam.pk).update(results_published=published)
        return attempt

    def test_needs_proven_credentials(self):
        self.assertRedirects(Client().get("/exam/home/"), "/exam/", fetch_redirect_response=False)
        stranger = Client()
        self.post_json("/exam/api/signin/", {"code": self.exam.code, "roll_no": "NOPE"}, client=stranger)
        self.assertRedirects(stranger.get("/exam/home/"), "/exam/", fetch_redirect_response=False)

    def test_shows_this_exam_and_only_own_history(self):
        mine = self.past_attempt(self.student, "Old quiz mine")
        theirs = self.past_attempt(self.students[1], "Old quiz theirs")
        hidden = self.past_attempt(self.student, "Unreleased quiz", published=False)
        self.signin()
        page = self.client.get("/exam/home/")
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Unit test")
        self.assertContains(page, "Old quiz mine")
        self.assertContains(page, "Unreleased quiz")
        self.assertContains(page, "Not released")
        self.assertNotContains(page, "Old quiz theirs")
        self.assertNotContains(page, "SECRETTEXT")
        # Released result of my own attempt: visible. Someone else's, or unreleased: 404.
        self.assertContains(self.client.get(f"/exam/home/results/{mine.pk}/"), "SECRETTEXT")
        self.assertEqual(self.client.get(f"/exam/home/results/{theirs.pk}/").status_code, 404)
        self.assertEqual(self.client.get(f"/exam/home/results/{hidden.pk}/").status_code, 404)
        self.assertRedirects(Client().get(f"/exam/home/results/{mine.pk}/"), "/exam/", fetch_redirect_response=False)

    def test_history_is_scoped_to_the_college(self):
        beta = College.objects.create(name="Beta")
        twin = Student.objects.create(college=beta, roll_no=self.student.roll_no, name="Twin")
        group = ClassGroup.objects.create(college=beta, name="B")
        twin.class_group = group
        twin.save()
        self.make_question(1, college=beta)
        beta_exam = self.make_exam(college=beta, group=group, n=1, title="Beta exam")
        services.create_attempt(beta_exam, twin, token_hash="y" * 64, ip=None)
        self.signin()
        self.assertNotContains(self.client.get("/exam/home/"), "Beta exam")

    def test_states_and_flows_reachable(self):
        self.signin()
        page = self.client.get("/exam/home/")
        self.assertEqual(page.context["card"]["state"], "available")
        self.assertContains(page, "/exam/write/")
        self.post_json("/exam/api/submit/")
        page = self.client.get("/exam/home/")
        self.assertEqual(page.context["card"]["state"], "completed")
        self.assertContains(page, services.receipt_code(self.attempt_for()))
        # Submitted elsewhere: signing in again shows the done page, which links back here.
        other = Client()
        self.assertEqual(self.signin(client=other).json()["next"], "/exam/done/")
        self.assertEqual(other.get("/exam/home/").status_code, 200)

    def test_upcoming_waiting_room(self):
        start = timezone.now() + timedelta(minutes=3)
        exam = self.make_exam(starts_at=start, ends_at=start + timedelta(hours=1), title="Soon")
        self.signin(exam=exam, ack=False)
        page = self.client.get("/exam/home/")
        self.assertEqual(page.context["card"]["state"], "upcoming")
        self.assertTrue(150 <= page.context["starts_in"] <= 180)

    def test_signout_clears_dashboard(self):
        self.signin()
        self.client.post("/exam/signout/")
        self.assertRedirects(self.client.get("/exam/home/"), "/exam/", fetch_redirect_response=False)


# ---------------------------------------------------------------------- marks, receipts, search, alerts
class MarksReceiptSearchTests(ExamDeskTestCase):
    def test_marks_per_question(self):
        fac = staff_client(self.faculty)
        res = fac.post("/staff/exams/new/", {"title": "Two marks", "classes": [self.group.pk], "num_questions": 25, "marks_per_question": 2,
                                             "duration_minutes": 30, "starts_at": "2030-01-01T10:00", "ends_at": "2030-01-01T11:00"})
        self.assertEqual(res.status_code, 302)
        exam = Exam.objects.get(title="Two marks")
        self.assertEqual(exam.total_marks, 50)
        res = fac.post("/staff/exams/new/", {"title": "Bad", "classes": [self.group.pk], "num_questions": 10, "marks_per_question": 11,
                                             "duration_minutes": 30, "starts_at": "2030-01-01T10:00", "ends_at": "2030-01-01T11:00"})
        self.assertContains(res, "1 to 10 marks per question.")
        # Default 1 mark when not given (older clients).
        Exam.objects.filter(pk=self.exam.pk).update(marks_per_question=3)
        self.signin()
        attempt = self.attempt_for()
        item = attempt.items.first()
        correct = next(i for i, oid in enumerate(item.option_order) if item.question.options.get(pk=oid).is_correct)
        self.post_json("/exam/api/answer/", {"position": item.position, "choice": correct})
        services.finalize(attempt, Attempt.SubmitReason.STUDENT)
        attempt.refresh_from_db()
        self.assertEqual((attempt.score, attempt.marks, attempt.total_marks), (1, 3, 30))
        rows = list(csv.reader(io.StringIO(fac.get(f"/staff/exams/{self.exam.pk}/results.csv").content.decode())))
        header = rows[0]
        mine = next(r for r in rows if r[0] == self.student.roll_no)
        self.assertEqual(mine[header.index("marks")], "3")
        self.assertEqual(mine[header.index("total_marks")], "30")

    def test_receipt_matches_and_contains_no_answers(self):
        self.signin()
        self.post_json("/exam/api/submit/")
        attempt = self.attempt_for()
        code = services.receipt_code(attempt)
        self.assertRegex(code, r"^[A-Z0-9]{5}-[A-Z0-9]{5}$")
        page = self.client.get("/exam/done/")
        self.assertContains(page, code)
        self.assertContains(page, "0 of 10 questions")
        self.assertNotContains(page, "SECRETTEXT")
        staff = staff_client(self.faculty).get(f"/staff/exams/{self.exam.pk}/students/{self.student.pk}/")
        self.assertContains(staff, code)

    def test_command_search_is_scoped(self):
        beta = College.objects.create(name="Beta")
        group = ClassGroup.objects.create(college=beta, name="B")
        self.make_question(1, college=beta)
        self.make_exam(college=beta, group=group, n=1, title="Unit beta")
        adm = staff_client(self.admin)
        data = adm.get("/staff/search/", {"q": "Unit"}).json()
        titles = [r["title"] for r in data["results"]]
        self.assertIn("Unit test", titles)
        self.assertNotIn("Unit beta", titles)
        students = adm.get("/staff/search/", {"q": "R001"}).json()["results"]
        self.assertTrue(any(r["group"] == "Students" for r in students))
        fac = staff_client(self.faculty)
        self.assertFalse(any(r["group"] == "Students" for r in fac.get("/staff/search/", {"q": "R001"}).json()["results"]))
        self.assertFalse(any(r["title"] == "Lab computers" for r in fac.get("/staff/search/", {"q": "lab"}).json()["results"]))
        self.assertEqual(Client().get("/staff/search/").status_code, 302)

    def test_notifications_feed(self):
        self.signin()
        services.record_violation(self.attempt_for(), "tab_switch")
        items = staff_client(self.faculty).get("/staff/notifications/").json()["items"]
        self.assertTrue(any("Exam locked" in i["title"] for i in items))
        self.college.enforce_exam_permissions = True
        self.college.save()
        self.assertEqual(staff_client(User.objects.get(pk=self.faculty.pk)).get("/staff/notifications/").json()["items"], [])

    def test_staff_dashboard_figures(self):
        res = staff_client(self.admin).get("/staff/")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.context["kpi"]["exams"], 1)
        self.assertIn("weeks", res.context["cal"])
        self.assertEqual(staff_client(self.faculty).get("/staff/?month=bad").status_code, 200)


class NewPagesRenderCleanTests(ExamDeskTestCase):
    """Every new page renders for the right role with no inline script or style (strict CSP)."""

    def test_pages(self):
        import re

        dept = Department.objects.create(college=self.college, name="CS")
        subj = Subject.objects.create(college=self.college, name="Py", department=dept)
        self.signin()
        adm = staff_client(self.admin)
        for url in ("/staff/exams/", "/staff/exams/?view=past", "/college/departments/", f"/college/departments/{dept.pk}/",
                    "/college/subjects/", f"/college/subjects/{subj.pk}/", "/college/lab-pcs/", "/college/permissions/"):
            res = adm.get(url)
            self.assertEqual(res.status_code, 200, url)
            body = res.content.decode()
            for tag in re.findall(r"<script[^>]*>", body):
                self.assertIn("src=", tag, url)
            self.assertNotRegex(body, r"<[^>]+\sstyle=", url)
            self.assertNotRegex(body, r"<[^>]+\son[a-z]+=", url)
        body = self.client.get("/exam/home/").content.decode()
        self.assertNotRegex(body, r"<[^>]+\sstyle=")
        self.assertIn('data-theme-lock="light"', body)
