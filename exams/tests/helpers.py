"""Shared fixtures for ExamDesk tests, plus a test AxonDesk attestation signer."""
from __future__ import annotations

import base64
import json
import time
from datetime import timedelta

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from academics.models import ClassGroup, Option, Question, Student, Topic
from accounts.models import College, Role, User
from exams import attestation
from exams.models import Exam
from exams.services import publish_exam

TEST_PASSWORD = "correct-horse-battery-staple"  # noqa: S105 (test fixture)
TENANT = "6f1c1a52-2f43-4f7e-9d5e-0d3b7f1e2a11"
OTHER_TENANT = "0b7f7a9e-58a5-4f4e-a3ee-2f0b4a5c9d22"
ISSUER = "https://axondesk.codexonic.cloud"


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class AttestationSigner:
    """Signs AxonDesk-style attestation tokens with a throwaway Ed25519 key."""

    def __init__(self, kid: str = "test-key-1"):
        self.kid = kid
        self.key = Ed25519PrivateKey.generate()

    @property
    def public_x(self) -> str:
        return b64url(self.key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))

    def jwks(self) -> dict:
        return {"keys": [{"kty": "OKP", "crv": "Ed25519", "x": self.public_x, "kid": self.kid, "use": "sig", "alg": "EdDSA"}]}

    def install(self):
        """Put this key into the JWKS cache, as if fetched from AxonDesk."""
        cache.set(attestation.JWKS_CACHE_KEY, attestation._parse_jwks(self.jwks()), 3600)

    def token(self, nonce: str, *, tid: str = TENANT, aud: str = "examdesk", iss: str = ISSUER, iat: float | None = None,
              host: str = "LAB1-PC07", sub: str = "2b0a6a8e-1111-4c1e-9a11-1234567890ab", kid: str | None = None,
              alg: str = "EdDSA", **extra) -> str:
        iat = int(time.time() if iat is None else iat)
        header = {"alg": alg, "kid": kid or self.kid, "typ": "JWT"}
        payload = {"iss": iss, "aud": aud, "sub": sub, "tid": tid, "host": host, "nonce": nonce, "iat": iat, "exp": iat + 120, **extra}
        signing_input = b64url(json.dumps(header).encode()) + "." + b64url(json.dumps(payload).encode())
        return signing_input + "." + b64url(self.key.sign(signing_input.encode()))


@override_settings(AXONDESK_ISSUER=ISSUER)
class ExamDeskTestCase(TestCase):
    """A college with a class, students, a question bank and a published, open exam."""

    n_questions = 30
    exam_questions = 10

    def setUp(self):
        cache.clear()
        self.college = College.objects.create(name="Alpha College")
        self.admin = User.objects.create_user("alpha_admin", password=TEST_PASSWORD, college=self.college, role=Role.ADMIN)
        self.faculty = User.objects.create_user("alpha_fac", password=TEST_PASSWORD, college=self.college, role=Role.FACULTY)
        self.group = ClassGroup.objects.create(college=self.college, name="CS-A")
        self.students = [
            Student.objects.create(college=self.college, roll_no=f"R{i:03d}", name=f"Student {i}", class_group=self.group)
            for i in range(1, 6)
        ]
        self.student = self.students[0]
        self.topic = Topic.objects.create(college=self.college, name="Python")
        self.questions = [self.make_question(i) for i in range(self.n_questions)]
        self.exam = self.make_exam()

    def make_question(self, i, college=None, n_options=4):
        college = college or self.college
        q = Question.objects.create(college=college, text=f"Question number {i} SECRETTEXT{i}")
        for k in range(n_options):
            Option.objects.create(question=q, text=f"q{i}-opt{k}", is_correct=(k == i % n_options), position=k)
        if college == self.college:
            q.topics.add(self.topic)
        return q

    def make_exam(self, college=None, group=None, minutes=30, publish=True, n=None, **kwargs):
        now = timezone.now()
        exam = Exam.objects.create(
            college=college or self.college,
            title=kwargs.pop("title", "Unit test"),
            num_questions=n or self.exam_questions,
            duration_minutes=minutes,
            starts_at=kwargs.pop("starts_at", now - timedelta(minutes=5)),
            ends_at=kwargs.pop("ends_at", now + timedelta(hours=2)),
        )
        exam.classes.add(group or self.group)
        if publish:
            publish_exam(exam)
        return exam

    # --------------------------------------------------------------- student helpers
    def signin(self, client=None, student=None, exam=None, student_id="", ack=True, **extra):
        """Sign in; once admitted to a running exam, also acknowledge the pre-exam warning
        (as the exam page does) unless ack=False."""
        client = client or self.client
        student = student or self.student
        exam = exam or self.exam
        res = client.post(
            "/exam/api/signin/",
            data=json.dumps({"code": exam.code, "roll_no": student.roll_no, "student_id": student_id}),
            content_type="application/json",
            **extra,
        )
        if ack and res.status_code == 200 and res.json().get("next") in ("/exam/write/", "/exam/home/"):
            self.ack(client, **extra)
        return res

    def ack(self, client=None, **extra):
        return self.post_json("/exam/api/ack/", {"understood": True}, client=client, **extra)

    def post_json(self, url, data=None, client=None, **extra):
        return (client or self.client).post(url, data=json.dumps(data or {}), content_type="application/json", **extra)

    def attempt_for(self, student=None, exam=None):
        return (exam or self.exam).attempts.get(student=student or self.student)
