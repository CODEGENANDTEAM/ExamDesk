import re

from django.test import Client

from exams import services

from .helpers import ExamDeskTestCase


class PageSmokeTests(ExamDeskTestCase):
    """Every page renders, and none carries inline script, handlers or style attributes (strict CSP)."""

    def assertCspClean(self, body, url):
        for tag in re.findall(r"<script[^>]*>", body):
            self.assertIn("src=", tag, url)
        self.assertNotRegex(body, r"<[^>]+\son[a-z]+=", url)
        self.assertNotRegex(body, r"<[^>]+\sstyle=", url)

    def test_staff_pages(self):
        self.signin()
        services.record_violation(self.attempt_for(), "tab_switch")
        c = Client()
        c.force_login(self.admin)
        draft = self.make_exam(publish=False, title="Draft one")
        urls = [
            "/", "/staff/", "/staff/exams/new/", f"/staff/exams/{self.exam.pk}/", f"/staff/exams/{draft.pk}/",
            f"/staff/exams/{draft.pk}/edit/", f"/staff/exams/{self.exam.pk}/projector/", f"/staff/exams/{self.exam.pk}/monitor/",
            f"/staff/exams/{self.exam.pk}/results/", f"/staff/exams/{self.exam.pk}/students/{self.student.pk}/",
            f"/staff/exams/{self.exam.pk}/students/{self.students[1].pk}/",
            "/staff/questions/", "/staff/questions/new/", f"/staff/questions/{self.questions[0].pk}/", "/staff/questions/import/",
            "/college/settings/", "/college/staff/", f"/college/staff/{self.faculty.pk}/password/", "/college/audit/", "/college/audit/students/",
            "/college/classes/", f"/college/classes/{self.group.pk}/", "/college/students/", "/college/students/new/",
            f"/college/students/{self.student.pk}/", "/college/students/import/",
        ]
        for url in urls:
            res = c.get(url, follow=url == "/")
            self.assertEqual(res.status_code, 200, url)
            self.assertCspClean(res.content.decode(), url)

    def test_student_pages(self):
        for url in ("/", "/exam/", "/login/"):
            res = Client().get(url)
            self.assertEqual(res.status_code, 200, url)
            self.assertCspClean(res.content.decode(), url)
        self.signin()
        res = self.client.get("/exam/write/")
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, self.student.roll_no)  # watermark source
        self.assertCspClean(res.content.decode(), "/exam/write/")
        self.post_json("/exam/api/submit/")
        self.assertEqual(self.client.get("/exam/write/").status_code, 302)
        self.assertCspClean(self.client.get("/exam/done/").content.decode(), "/exam/done/")
        self.assertEqual(self.client.get("/exam/done/").status_code, 200)

    def test_error_pages_render_clean(self):
        from django.template.loader import render_to_string
        from django.test import override_settings

        request = Client().get("/").wsgi_request
        for name in ("403.html", "404.html"):
            body = render_to_string(name, request=request)
            self.assertIn("error-page", body, name)
            self.assertCspClean(body, name)
        body = render_to_string("500.html")  # rendered without a request or context processors
        self.assertIn("Something went wrong", body)
        self.assertCspClean(body, "500.html")
        with override_settings(DEBUG=False):
            res = Client().get("/no-such-page/")
        self.assertEqual(res.status_code, 404)
        self.assertContains(res, "Page not found", status_code=404)

    def test_staff_nav_drawer_markup(self):
        c = Client()
        c.force_login(self.admin)
        body = c.get("/staff/").content.decode()
        self.assertIn('aria-controls="sidebar"', body)
        self.assertIn('aria-expanded="false"', body)
        self.assertIn("data-drawer-open", body)
        self.assertNotIn("data-drawer-open", Client().get("/exam/").content.decode())  # students get no menu
