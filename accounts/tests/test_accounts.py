from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.test import Client, RequestFactory, TestCase, override_settings

from accounts.models import AuditLog, College, Role, User, parse_networks
from accounts.utils import client_ip

PASSWORD = "correct-horse-battery-staple"  # noqa: S105


class NetworkTests(TestCase):
    def test_parse_and_match(self):
        c = College(name="x", allowed_networks="10.0.0.0/8\n# lab 2\n192.168.1.0/24, 2001:db8::/32")
        self.assertTrue(c.ip_allowed("10.4.5.6"))
        self.assertTrue(c.ip_allowed("192.168.1.200"))
        self.assertTrue(c.ip_allowed("2001:db8::1"))
        self.assertFalse(c.ip_allowed("192.168.2.1"))
        self.assertFalse(c.ip_allowed(None))
        self.assertFalse(c.ip_allowed("garbage"))

    def test_empty_allows_all(self):
        self.assertTrue(College(name="x").ip_allowed("8.8.8.8"))

    def test_invalid_cidr(self):
        with self.assertRaises(ValidationError):
            parse_networks("10.0.0.0/99")

    def test_settings_form_rejects_bad_values(self):
        college = College.objects.create(name="C")
        admin = User.objects.create_user("a", password=PASSWORD, college=college, role=Role.ADMIN)
        c = Client()
        c.force_login(admin)
        res = c.post("/college/settings/", {"allowed_networks": "not-a-cidr", "axondesk_tenant_ids": "", "violation_policy": "lock_then_submit"})
        self.assertContains(res, "not a valid IP range")
        res = c.post("/college/settings/", {"allowed_networks": "", "axondesk_tenant_ids": "nope", "violation_policy": "lock_then_submit"})
        self.assertContains(res, "not an AxonDesk tenant id")
        res = c.post("/college/settings/", {"allowed_networks": "", "axondesk_tenant_ids": "", "violation_policy": "never_submit"})
        self.assertEqual(res.status_code, 200)
        college.refresh_from_db()
        self.assertEqual(college.violation_policy, "lock_then_submit")


class ClientIpTests(TestCase):
    def setUp(self):
        self.rf = RequestFactory()

    @override_settings(TRUST_PROXY=True)
    def test_rightmost_hop(self):
        r = self.rf.get("/", REMOTE_ADDR="172.17.0.1", HTTP_X_FORWARDED_FOR="1.1.1.1, 10.0.0.5")
        self.assertEqual(client_ip(r), "10.0.0.5")

    @override_settings(TRUST_PROXY=True)
    def test_garbage_forwarded(self):
        r = self.rf.get("/", REMOTE_ADDR="172.17.0.1", HTTP_X_FORWARDED_FOR="evil")
        self.assertIsNone(client_ip(r))

    @override_settings(TRUST_PROXY=False)
    def test_without_proxy(self):
        r = self.rf.get("/", REMOTE_ADDR="10.0.0.9", HTTP_X_FORWARDED_FOR="1.1.1.1")
        self.assertEqual(client_ip(r), "10.0.0.9")


class StaffAndAdminTests(TestCase):
    def setUp(self):
        cache.clear()
        self.college = College.objects.create(name="C")
        self.admin = User.objects.create_user("adm", password=PASSWORD, college=self.college, role=Role.ADMIN)
        self.fac = User.objects.create_user("fac", password=PASSWORD, college=self.college, role=Role.FACULTY)

    def test_django_admin_is_superuser_only(self):
        c = Client()
        c.force_login(self.admin)
        self.assertEqual(c.get("/django-admin/").status_code, 302)
        su = User.objects.create_superuser("root", password=PASSWORD)
        c.force_login(su)
        self.assertEqual(c.get("/django-admin/").status_code, 200)

    def test_admin_creates_faculty_audited(self):
        c = Client()
        c.force_login(self.admin)
        res = c.post("/college/staff/", {"username": "newfac", "first_name": "New", "role": "faculty", "password": "a-long-enough-pass-123"})
        self.assertEqual(res.status_code, 302)
        u = User.objects.get(username="newfac")
        self.assertEqual(u.college, self.college)
        self.assertTrue(AuditLog.objects.filter(action="staff.create", target="newfac", actor=self.admin).exists())

    def test_weak_password_rejected(self):
        c = Client()
        c.force_login(self.admin)
        c.post("/college/staff/", {"username": "weak", "first_name": "W", "role": "faculty", "password": "12345"})
        self.assertFalse(User.objects.filter(username="weak").exists())

    def test_deactivate(self):
        c = Client()
        c.force_login(self.admin)
        c.post(f"/college/staff/{self.fac.pk}/toggle/")
        self.fac.refresh_from_db()
        self.assertFalse(self.fac.is_active)
        self.assertFalse(Client().login(username="fac", password=PASSWORD))

    def test_login_and_logout(self):
        c = Client()
        res = c.post("/login/", {"username": "fac", "password": PASSWORD})
        self.assertRedirects(res, "/", fetch_redirect_response=False)
        self.assertEqual(c.get("/").status_code, 302)
        self.assertTrue(AuditLog.objects.filter(action="staff.login").exists())
        c.post("/logout/")
        self.assertEqual(c.get("/staff/").status_code, 302)

    @override_settings(LOGIN_RATE_PER_IP=(3, 300))
    def test_login_rate_limited(self):
        c = Client()
        for _ in range(3):
            c.post("/login/", {"username": "fac", "password": "wrong"})
        res = c.post("/login/", {"username": "fac", "password": PASSWORD})
        self.assertEqual(res.status_code, 429)

    def test_user_without_college_cannot_use_staff_pages(self):
        orphan = User.objects.create_user("orphan", password=PASSWORD)
        c = Client()
        c.force_login(orphan)
        self.assertEqual(c.get("/staff/").status_code, 403)


class SecurityHeaderTests(TestCase):
    def test_csp_and_headers(self):
        res = Client().get("/exam/")
        csp = res["Content-Security-Policy"]
        self.assertIn("script-src 'self'", csp)
        self.assertNotIn("unsafe-inline", csp)
        self.assertIn("http://127.0.0.1:47853", csp)
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertEqual(res["X-Frame-Options"], "DENY")
        self.assertEqual(res["Cache-Control"], "no-store")

    def test_no_inline_scripts_in_pages(self):
        import re

        body = Client().get("/exam/").content.decode()
        for tag in re.findall(r"<script[^>]*>", body):
            self.assertIn("src=", tag)
        self.assertNotRegex(body, r"\son[a-z]+=")
        self.assertNotIn("style=", body)

    def test_health(self):
        self.assertEqual(Client().get("/healthz/live/").status_code, 200)
        self.assertEqual(Client().get("/healthz/ready/").json()["status"], "ready")
