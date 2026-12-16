import json
import time
from datetime import timedelta
from unittest import mock

from django.core.cache import cache
from django.test import Client, override_settings
from django.utils import timezone

from exams import attestation
from exams.attestation import AttestationError, issue_nonce, verify_token
from exams.models import Attempt, AttestationNonce, SignInLog, Violation

from .helpers import ISSUER, OTHER_TENANT, TENANT, AttestationSigner, ExamDeskTestCase


class VerifyTokenTests(ExamDeskTestCase):
    def setUp(self):
        super().setUp()
        self.college.axondesk_tenant_ids = TENANT
        self.college.save()
        self.signer = AttestationSigner()
        self.signer.install()
        self.session = "s" * 32

    def nonce(self, session=None):
        return issue_nonce(session_key=session or self.session, exam=self.exam, student=self.student)

    def verify(self, token, session=None):
        return verify_token(token, session_key=session or self.session, exam=self.exam, college=self.college)

    def assertFails(self, code, token, session=None):
        with self.assertRaises(AttestationError) as ctx:
            self.verify(token, session)
        self.assertEqual(ctx.exception.code, code)

    def test_valid_token(self):
        claims = self.verify(self.signer.token(self.nonce()))
        self.assertEqual(claims["host"], "LAB1-PC07")
        self.assertEqual(claims["tid"], TENANT)

    def test_nonce_format(self):
        n = self.nonce()
        self.assertGreaterEqual(len(attestation.b64url_decode(n)), 16)
        self.assertNotIn("=", n)

    def test_bad_signature(self):
        token = self.signer.token(self.nonce())
        head, payload, sig = token.split(".")
        forged_payload = json.loads(attestation.b64url_decode(payload))
        forged_payload["tid"] = OTHER_TENANT
        forged = head + "." + attestation.b64url_encode(json.dumps(forged_payload).encode()) + "." + sig
        self.assertFails("bad_signature", forged)

    def test_signed_by_another_key(self):
        rogue = AttestationSigner(kid="test-key-1")  # same kid, different key
        self.assertFails("bad_signature", rogue.token(self.nonce()))

    def test_wrong_audience(self):
        self.assertFails("wrong_audience", self.signer.token(self.nonce(), aud="axondesk-console"))

    def test_wrong_issuer(self):
        self.assertFails("wrong_issuer", self.signer.token(self.nonce(), iss="https://evil.example"))

    def test_expired(self):
        self.assertFails("expired", self.signer.token(self.nonce(), iat=time.time() - 400))

    def test_issued_in_future(self):
        self.assertFails("bad_iat", self.signer.token(self.nonce(), iat=time.time() + 300))

    def test_skew_within_60s_accepted(self):
        self.verify(self.signer.token(self.nonce(), iat=time.time() + 45))

    def test_replayed_nonce(self):
        n = self.nonce()
        self.verify(self.signer.token(n))
        self.assertFails("nonce_replayed", self.signer.token(n))

    def test_unknown_nonce(self):
        self.assertFails("nonce_unknown", self.signer.token("made-up-nonce-value"))

    def test_nonce_from_other_session(self):
        n = self.nonce(session="other" * 6)
        self.assertFails("nonce_mismatch", self.signer.token(n))

    def test_nonce_expired(self):
        n = self.nonce()
        AttestationNonce.objects.filter(nonce=n).update(created_at=timezone.now() - timedelta(minutes=3))
        self.assertFails("nonce_expired", self.signer.token(n))

    def test_wrong_tenant(self):
        self.assertFails("wrong_tenant", self.signer.token(self.nonce(), tid=OTHER_TENANT))

    def test_wrong_tenant_does_not_burn_nonce(self):
        n = self.nonce()
        self.assertFails("wrong_tenant", self.signer.token(n, tid=OTHER_TENANT))
        self.verify(self.signer.token(n))

    def test_alg_none_rejected(self):
        self.assertFails("bad_alg", self.signer.token(self.nonce(), alg="none"))

    def test_malformed(self):
        for bad in ("", "abc", "a.b", "a.b.c.d", "!!!.###.$$$"):
            with self.assertRaises(AttestationError):
                self.verify(bad)

    def test_unknown_kid_refetches_jwks(self):
        new = AttestationSigner(kid="rotated-key")
        response = mock.Mock(status_code=200)
        response.raise_for_status = mock.Mock()
        response.raw.read.return_value = json.dumps(new.jwks()).encode()
        with mock.patch("exams.attestation.requests.get", return_value=response) as get:
            self.verify(new.token(self.nonce()))
        get.assert_called_once()

    def test_jwks_unavailable(self):
        cache.clear()
        with mock.patch("exams.attestation.requests.get", side_effect=OSError("down")):
            self.assertFails("jwks_unavailable", self.signer.token(self.nonce()))

    def test_jwks_parse_ignores_wrong_key_types(self):
        keys = attestation._parse_jwks({"keys": [
            {"kty": "RSA", "kid": "r", "n": "x", "e": "AQAB"},
            {"kty": "OKP", "crv": "X25519", "kid": "x", "x": "abc"},
            {"kty": "OKP", "crv": "Ed25519", "kid": "ok", "x": self.signer.public_x},
        ]})
        self.assertEqual(list(keys), ["ok"])


@override_settings(AXONDESK_ISSUER=ISSUER)
class AttestedSignInTests(ExamDeskTestCase):
    def setUp(self):
        super().setUp()
        self.college.axondesk_tenant_ids = TENANT
        self.college.save()
        self.signer = AttestationSigner()
        self.signer.install()

    def start(self, client=None):
        res = self.signin(client=client)
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertTrue(body["attest"])
        self.assertEqual(body["agent"], "http://127.0.0.1:47853")
        return body["nonce"]

    def test_signin_requires_attestation(self):
        nonce = self.start()
        self.assertFalse(self.exam.attempts.exists())
        self.assertEqual(self.client.get("/exam/write/").status_code, 302)
        res = self.post_json("/exam/api/signin/attest/", {"token": self.signer.token(nonce, host="LAB2-PC11")})
        self.assertEqual(res.status_code, 200, res.content)
        attempt = self.attempt_for()
        self.assertTrue(attempt.device_verified)
        self.assertEqual(attempt.pc_host, "LAB2-PC11")
        self.assertEqual(attempt.attendance.get().pc_host, "LAB2-PC11")

    def test_agent_unreachable_blocks_signin(self):
        self.start()
        res = self.post_json("/exam/api/signin/attest/", {"error": "Failed to fetch"})
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.json()["error"], "device_unverified")
        self.assertFalse(self.exam.attempts.exists())
        self.assertTrue(SignInLog.objects.filter(student=self.student, reason__startswith="device_unverified").exists())

    def test_wrong_tenant_blocks_signin(self):
        nonce = self.start()
        res = self.post_json("/exam/api/signin/attest/", {"token": self.signer.token(nonce, tid=OTHER_TENANT)})
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.json()["reason"], "wrong_tenant")

    def test_token_for_another_browser_session_rejected(self):
        nonce = self.start()
        other = Client()
        self.start(client=Client())  # unrelated pending sign-in
        res = self.post_json("/exam/api/signin/attest/", {"token": self.signer.token(nonce)}, client=other)
        self.assertEqual(res.status_code, 400)  # other has no pending sign-in

    def test_faculty_allow_unverified_bypasses(self):
        self.start()
        self.post_json("/exam/api/signin/attest/", {"error": "no agent"})
        fac = Client()
        fac.force_login(self.faculty)
        res = fac.post(f"/staff/exams/{self.exam.pk}/students/{self.student.pk}/action/", {"action": "allow_unverified"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["row"]["refusal"], "device_unverified:agent_unreachable")
        res = self.signin()
        self.assertEqual(res.json()["next"], "/exam/write/")
        state = self.client.get("/exam/api/state/").json()
        self.assertFalse(state["attestation"])
        self.assertTrue(self.college.audit_logs.filter(action="attempt.allow_unverified").exists())

    def test_mid_exam_failure_counts_after_one_retry(self):
        nonce = self.start()
        self.post_json("/exam/api/signin/attest/", {"token": self.signer.token(nonce)})
        self.ack()
        # Good periodic attestation.
        n = self.post_json("/exam/api/attest/nonce/").json()["nonce"]
        self.assertTrue(self.post_json("/exam/api/attest/", {"token": self.signer.token(n)}).json()["verified"])
        # Agent stops answering: first failure is a retry, second a violation.
        first = self.post_json("/exam/api/attest/", {"error": "agent down"}).json()
        self.assertTrue(first["retry"])
        self.assertEqual(first["status"], "in_progress")
        second = self.post_json("/exam/api/attest/", {"error": "agent down"}).json()
        self.assertEqual(second["status"], "locked")
        self.assertEqual(self.attempt_for().violations.first().kind, Violation.Kind.DEVICE_UNVERIFIED)

    def test_mid_exam_different_pc_is_violation(self):
        nonce = self.start()
        self.post_json("/exam/api/signin/attest/", {"token": self.signer.token(nonce)})
        self.ack()
        n = self.post_json("/exam/api/attest/nonce/").json()["nonce"]
        res = self.post_json("/exam/api/attest/", {"token": self.signer.token(n, sub="99999999-0000-4000-8000-000000000000")}).json()
        self.assertEqual(res["status"], "locked")

    def test_silent_client_is_caught_server_side(self):
        nonce = self.start()
        self.post_json("/exam/api/signin/attest/", {"token": self.signer.token(nonce)})
        self.ack()
        Attempt.objects.filter(exam=self.exam).update(last_attested_at=timezone.now() - timedelta(minutes=5))
        state = self.client.get("/exam/api/state/").json()
        self.assertEqual(state["status"], "locked")
        self.assertEqual(self.attempt_for().violations.first().detail, "no attestation received")

    def test_no_tenant_configured_skips_attestation(self):
        self.college.axondesk_tenant_ids = ""
        self.college.save()
        res = self.signin()
        self.assertEqual(res.json()["next"], "/exam/write/")
