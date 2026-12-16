import io
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from openpyxl import Workbook

from academics import imports
from academics.models import ClassGroup, Question, Student
from accounts.models import AuditLog, College, Role, User

PASSWORD = "correct-horse-battery-staple"  # noqa: S105

STUDENT_CSV = (
    "Roll No,Name,Class,Student ID\n"
    "CS001,Asha Rao,BSc CS A,S-1\n"
    "CS002,Vikram N,BSc CS B,\n"
    ",No Roll,BSc CS A,\n"
    "CS004,,BSc CS A,\n"
    "CS001,Duplicate,BSc CS A,\n"
    "CS 5,Bad Roll,BSc CS A,\n"
).encode()


def xlsx_bytes(rows):
    wb = Workbook()
    ws = wb.active
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


class ParsingTests(TestCase):
    def setUp(self):
        self.college = College.objects.create(name="C")

    def test_csv_preview_with_row_errors(self):
        rows = imports.parse_students(imports.read_table(STUDENT_CSV, "s.csv"), self.college)
        self.assertEqual(len(rows), 6)
        ok = [r for r in rows if not r["errors"]]
        self.assertEqual([r["roll_no"] for r in ok], ["CS001", "CS002"])
        errors = {r["row"]: r["errors"] for r in rows if r["errors"]}
        self.assertIn("roll_no is empty", errors[4])
        self.assertIn("name is empty", errors[5])
        self.assertIn("duplicate roll_no in this file", errors[6])
        self.assertIn("roll_no has invalid characters", errors[7])
        self.assertFalse(Student.objects.exists(), "preview must not write")

    def test_missing_required_columns(self):
        with self.assertRaises(imports.ImportProblem):
            imports.parse_students(imports.read_table(b"name,class\nA,B\n", "s.csv"), self.college)

    def test_xlsx(self):
        data = xlsx_bytes([["roll_no", "name", "batch", "student_id"], ["X1", "Excel One", "Batch 9", 12345], [None, None, None, None], ["X2", "Excel Two", "", None]])
        rows = imports.parse_students(imports.read_table(data, "s.xlsx"), self.college)
        self.assertEqual([(r["roll_no"], r["class"], r["student_id"]) for r in rows], [("X1", "Batch 9", "12345"), ("X2", "", "")])

    def test_bad_extension_and_size(self):
        with self.assertRaises(imports.ImportProblem):
            imports.read_table(b"x", "students.pdf")
        with override_settings(IMPORT_MAX_BYTES=10):
            with self.assertRaises(imports.ImportProblem):
                imports.read_table(b"roll_no,name\n" * 5, "s.csv")

    def test_corrupt_xlsx(self):
        with self.assertRaises(imports.ImportProblem):
            imports.read_table(b"not a zip", "s.xlsx")

    def test_commit_creates_classes_and_updates_existing(self):
        group = ClassGroup.objects.create(college=self.college, name="BSc CS A")
        Student.objects.create(college=self.college, roll_no="cs002", name="Old Name")
        rows = imports.parse_students(imports.read_table(STUDENT_CSV, "s.csv"), self.college)
        self.assertEqual(rows[1]["action"], "update")
        result = imports.commit_students(self.college, rows)
        self.assertEqual(result, {"created": 1, "updated": 1, "skipped": 4})
        a = Student.objects.get(roll_no="CS001")
        self.assertEqual(a.class_group, group)
        self.assertEqual(a.student_id, "S-1")
        self.assertEqual(Student.objects.get(roll_no__iexact="cs002").name, "Vikram N")
        self.assertTrue(ClassGroup.objects.filter(name="BSc CS B").exists())

    def test_questions(self):
        csv_data = (
            "question,option_a,option_b,option_c,option_d,option_e,correct,topics\n"
            "2+2?,3,4,5,6,,B,Maths; Basics\n"
            "Capital of India?,Delhi,Mumbai,Pune,Chennai,Kolkata,1,GK\n"
            "Three options?,a,b,c,,,A,\n"
            "Bad correct?,a,b,c,d,,Z,\n"
            "By text?,red,green,blue,black,,green,\n"
        ).encode()
        rows = imports.parse_questions(imports.read_table(csv_data, "q.csv"), self.college)
        self.assertEqual([bool(r["errors"]) for r in rows], [False, False, True, True, False])
        self.assertEqual(rows[0]["correct"], 1)
        self.assertEqual(rows[4]["correct"], 1)
        user = User.objects.create_user("f", password=PASSWORD, college=self.college)
        result = imports.commit_questions(self.college, user, rows)
        self.assertEqual(result, {"created": 3, "skipped": 2})
        q = Question.objects.get(text="2+2?")
        self.assertEqual(q.options.get(is_correct=True).text, "4")
        self.assertEqual(sorted(q.topics.values_list("name", flat=True)), ["Basics", "Maths"])
        q.validate_options()
        self.assertEqual(Question.objects.get(text="Capital of India?").options.count(), 5)


class GoogleSheetsTests(TestCase):
    SHEET = "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789abcd"

    def test_url_conversion(self):
        cases = {
            f"https://docs.google.com/spreadsheets/d/{self.SHEET}/edit?usp=sharing": f"https://docs.google.com/spreadsheets/d/{self.SHEET}/export?format=csv",
            f"https://docs.google.com/spreadsheets/d/{self.SHEET}/edit#gid=1234": f"https://docs.google.com/spreadsheets/d/{self.SHEET}/export?format=csv&gid=1234",
            f"https://docs.google.com/spreadsheets/d/{self.SHEET}/edit?gid=55#gid=55": f"https://docs.google.com/spreadsheets/d/{self.SHEET}/export?format=csv&gid=55",
        }
        for url, expected in cases.items():
            self.assertEqual(imports.google_sheet_csv_url(url), expected)

    def test_url_rejections(self):
        for url in (
            f"http://docs.google.com/spreadsheets/d/{self.SHEET}/edit",
            f"https://docs.google.com.evil.com/spreadsheets/d/{self.SHEET}/edit",
            f"https://evil.com/spreadsheets/d/{self.SHEET}/edit",
            f"https://docs.google.com:8443/spreadsheets/d/{self.SHEET}/edit",
            "https://docs.google.com/document/d/abc/edit",
            "file:///etc/passwd",
            "https://169.254.169.254/latest/meta-data",
        ):
            with self.assertRaises(imports.ImportProblem, msg=url):
                imports.google_sheet_csv_url(url)

    def _response(self, status=200, body=b"", headers=None):
        r = mock.Mock()
        r.status_code = status
        r.headers = headers or {"Content-Type": "text/csv"}
        r.iter_content = lambda n: [body[i:i + n] for i in range(0, len(body), n)] or [b""]
        return r

    def test_fetch_follows_google_redirect(self):
        redirect = self._response(307, headers={"Location": "https://doc-0s-sheets.googleusercontent.com/export/abc"})
        final = self._response(200, b"roll_no,name\nA1,Ann\n")
        with mock.patch("academics.imports.requests.get", side_effect=[redirect, final]) as get:
            data = imports.fetch_google_sheet(f"https://docs.google.com/spreadsheets/d/{self.SHEET}/edit")
        self.assertEqual(data, b"roll_no,name\nA1,Ann\n")
        first_call = get.call_args_list[0]
        self.assertEqual(first_call.args[0], f"https://docs.google.com/spreadsheets/d/{self.SHEET}/export?format=csv")
        self.assertEqual(first_call.kwargs["timeout"], 10.0)
        self.assertFalse(first_call.kwargs["allow_redirects"])

    def test_fetch_refuses_redirect_elsewhere(self):
        redirect = self._response(302, headers={"Location": "https://internal.example/secret"})
        with mock.patch("academics.imports.requests.get", side_effect=[redirect]):
            with self.assertRaises(imports.ImportProblem):
                imports.fetch_google_sheet(f"https://docs.google.com/spreadsheets/d/{self.SHEET}/edit")

    def test_fetch_size_limit(self):
        big = self._response(200, b"x" * 5000)
        with override_settings(IMPORT_MAX_BYTES=1000), mock.patch("academics.imports.requests.get", return_value=big):
            with self.assertRaises(imports.ImportProblem):
                imports.fetch_google_sheet(f"https://docs.google.com/spreadsheets/d/{self.SHEET}/edit")

    def test_private_sheet(self):
        html = self._response(200, b"<html>sign in</html>", headers={"Content-Type": "text/html"})
        with mock.patch("academics.imports.requests.get", return_value=html):
            with self.assertRaisesMessage(imports.ImportProblem, "not public"):
                imports.fetch_google_sheet(f"https://docs.google.com/spreadsheets/d/{self.SHEET}/edit")

    def test_network_error(self):
        import requests

        with mock.patch("academics.imports.requests.get", side_effect=requests.Timeout()):
            with self.assertRaises(imports.ImportProblem):
                imports.fetch_google_sheet(f"https://docs.google.com/spreadsheets/d/{self.SHEET}/edit")


class ImportViewTests(TestCase):
    def setUp(self):
        self.college = College.objects.create(name="C")
        self.admin = User.objects.create_user("adm", password=PASSWORD, college=self.college, role=Role.ADMIN)
        self.c = Client()
        self.c.force_login(self.admin)

    def test_preview_then_commit(self):
        upload = SimpleUploadedFile("s.csv", STUDENT_CSV, content_type="text/csv")
        res = self.c.post("/college/students/import/", {"file": upload, "action": "preview"})
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "2 rows ready")
        self.assertContains(res, "duplicate roll_no in this file")
        self.assertFalse(Student.objects.exists())
        res = self.c.post("/college/students/import/", {"action": "commit"})
        self.assertEqual(res.status_code, 302)
        self.assertEqual(Student.objects.filter(college=self.college).count(), 2)
        self.assertTrue(AuditLog.objects.filter(action="students.import").exists())

    def test_google_sheet_via_view(self):
        with mock.patch("academics.imports.fetch_google_sheet", return_value=b"roll_no,name\nG1,Gee\n"):
            res = self.c.post("/college/students/import/", {"sheet_url": f"https://docs.google.com/spreadsheets/d/{GoogleSheetsTests.SHEET}/edit", "action": "preview"})
        self.assertContains(res, "G1")
        self.c.post("/college/students/import/", {"action": "commit"})
        self.assertTrue(Student.objects.filter(roll_no="G1", college=self.college).exists())

    def test_needs_exactly_one_source(self):
        res = self.c.post("/college/students/import/", {"action": "preview"})
        self.assertContains(res, "one of the two")

    def test_question_import_by_faculty(self):
        fac = User.objects.create_user("fac", password=PASSWORD, college=self.college, role=Role.FACULTY)
        c = Client()
        c.force_login(fac)
        data = xlsx_bytes([["question", "a", "b", "c", "d", "correct", "topic"], ["Q one?", "w", "x", "y", "z", "D", "T1"]])
        res = c.post("/staff/questions/import/", {"file": SimpleUploadedFile("q.xlsx", data), "action": "preview"})
        self.assertContains(res, "Q one?")
        c.post("/staff/questions/import/", {"action": "commit"})
        q = Question.objects.get(college=self.college)
        self.assertEqual(q.options.get(is_correct=True).text, "z")


class QuestionFormTests(TestCase):
    def setUp(self):
        self.college = College.objects.create(name="C")
        self.fac = User.objects.create_user("fac", password=PASSWORD, college=self.college, role=Role.FACULTY)
        self.c = Client()
        self.c.force_login(self.fac)

    def post(self, **kw):
        data = {"text": "Q?", "option_1": "a", "option_2": "b", "option_3": "c", "option_4": "d", "correct": "2", "new_topics": "Alpha, Beta"}
        data.update(kw)
        return self.c.post("/staff/questions/new/", data)

    def test_valid(self):
        self.assertEqual(self.post().status_code, 302)
        q = Question.objects.get()
        self.assertEqual(q.options.get(is_correct=True).text, "b")
        self.assertEqual(q.topics.count(), 2)

    def test_three_options_rejected(self):
        self.assertEqual(self.post(option_4="").status_code, 200)
        self.assertFalse(Question.objects.exists())

    def test_six_options_ok_and_correct_must_be_filled(self):
        self.assertEqual(self.post(option_5="e", option_6="f", correct="6").status_code, 302)
        self.assertEqual(self.post(correct="5").status_code, 200)

    def test_duplicate_options_rejected(self):
        self.assertEqual(self.post(option_2="A").status_code, 200)

    def test_edit_used_question_keeps_old_version(self):
        from exams.tests.helpers import ExamDeskTestCase  # noqa: F401 (import check only)

        self.post()
        q = Question.objects.get()
        with mock.patch("academics.views._question_in_use", return_value=True):
            self.c.post(f"/staff/questions/{q.pk}/", {"text": "Q edited?", "option_1": "a", "option_2": "b", "option_3": "c", "option_4": "d", "correct": "1"})
        q.refresh_from_db()
        self.assertFalse(q.is_active)
        self.assertTrue(Question.objects.filter(text="Q edited?", is_active=True).exists())
