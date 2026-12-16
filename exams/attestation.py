"""AxonDesk lab-PC attestation.

Contract (shared with the AxonDesk agent):

* ExamDesk issues a single-use base64url nonce (16+ random bytes, 2 minute life)
  bound to the browser session and exam.
* The exam page asks the local agent:
  GET http://127.0.0.1:47853/attest?nonce=<nonce>&aud=examdesk -> {"token": "<JWS>"}
* Token: compact JWS, header {"alg":"EdDSA","kid":..,"typ":"JWT"}, payload
  {"iss","aud":"examdesk","sub":<device uuid>,"tid":<tenant uuid>,"host",
   "nonce","iat","exp"}, Ed25519 signature.
* Keys: JWKS at AXONDESK_JWKS_URL, cached for an hour, refetched on unknown kid.
"""
from __future__ import annotations

import base64
import binascii
import json
import logging
import secrets
import time
import uuid

import requests
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

from .models import AttestationNonce

logger = logging.getLogger("examdesk")

AUDIENCE = "examdesk"
CLOCK_SKEW_SECONDS = 60
JWKS_CACHE_KEY = "axondesk:jwks"
JWKS_REFETCH_KEY = "axondesk:jwks:refetch"
# Last good key set, kept for a week so an AxonDesk outage (or a DoS against it)
# does not turn into "every lab PC is unverified" for every running exam.
JWKS_LAST_GOOD_KEY = "axondesk:jwks:last-good"
JWKS_LAST_GOOD_SECONDS = 7 * 24 * 3600
JWKS_MAX_BYTES = 64 * 1024


class AttestationError(Exception):
    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


def b64url_decode(data: str) -> bytes:
    if not isinstance(data, str) or any(c in data for c in "+/= \n"):
        raise AttestationError("malformed", "not base64url")
    try:
        return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
    except (binascii.Error, ValueError) as exc:
        raise AttestationError("malformed", "not base64url") from exc


def b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


# ------------------------------------------------------------------ nonces
def issue_nonce(*, session_key: str, exam, student=None) -> str:
    nonce = b64url_encode(secrets.token_bytes(24))
    AttestationNonce.objects.create(nonce=nonce, session_key=session_key, exam=exam, student=student)
    # Housekeeping: drop long-dead nonces opportunistically.
    AttestationNonce.objects.filter(created_at__lt=timezone.now() - AttestationNonce.LIFETIME * 30).delete()
    return nonce


def _consume_nonce(nonce: str, *, session_key: str, exam) -> None:
    now = timezone.now()
    try:
        row = AttestationNonce.objects.get(nonce=nonce)
    except AttestationNonce.DoesNotExist as exc:
        raise AttestationError("nonce_unknown", "nonce was not issued by ExamDesk") from exc
    if row.session_key != session_key or row.exam_id != exam.id:
        raise AttestationError("nonce_mismatch", "nonce was issued to another session")
    if row.used_at is not None:
        raise AttestationError("nonce_replayed", "nonce already used")
    if now - row.created_at > AttestationNonce.LIFETIME:
        raise AttestationError("nonce_expired", "nonce expired")
    # Atomic single use even under concurrent requests.
    updated = AttestationNonce.objects.filter(pk=row.pk, used_at__isnull=True).update(used_at=now)
    if updated != 1:
        raise AttestationError("nonce_replayed", "nonce already used")


# ------------------------------------------------------------------ keys
def _parse_jwks(document) -> dict[str, str]:
    keys = {}
    for jwk in (document or {}).get("keys", []):
        if not isinstance(jwk, dict):
            continue
        if jwk.get("kty") != "OKP" or jwk.get("crv") != "Ed25519" or not jwk.get("kid") or not jwk.get("x"):
            continue
        if jwk.get("use", "sig") != "sig" or jwk.get("alg", "EdDSA") != "EdDSA":
            continue
        keys[str(jwk["kid"])] = str(jwk["x"])
    return keys


def fetch_jwks() -> dict[str, str]:
    response = requests.get(settings.AXONDESK_JWKS_URL, timeout=5, stream=True, allow_redirects=False)
    response.raise_for_status()
    body = response.raw.read(JWKS_MAX_BYTES + 1, decode_content=True)
    if len(body) > JWKS_MAX_BYTES:
        raise AttestationError("jwks_unavailable", "JWKS too large")
    keys = _parse_jwks(json.loads(body))
    cache.set(JWKS_CACHE_KEY, keys, settings.AXONDESK_JWKS_CACHE_SECONDS)
    if keys:
        cache.set(JWKS_LAST_GOOD_KEY, keys, JWKS_LAST_GOOD_SECONDS)
    return keys


def get_public_key(kid: str) -> Ed25519PublicKey:
    keys = cache.get(JWKS_CACHE_KEY)
    if keys is None or kid not in keys:
        # Unknown kid: refetch, but at most once a minute so a flood of bad
        # tokens cannot hammer AxonDesk.
        if keys is None or cache.add(JWKS_REFETCH_KEY, 1, 60):
            try:
                keys = fetch_jwks()
            except AttestationError:
                raise
            except Exception as exc:  # network, JSON, HTTP status
                logger.warning("AxonDesk JWKS fetch failed: %s", exc)
                if keys is None:
                    keys = cache.get(JWKS_LAST_GOOD_KEY)
                if keys is None:
                    raise AttestationError("jwks_unavailable", "cannot fetch AxonDesk keys") from exc
    if kid not in (keys or {}):
        raise AttestationError("unknown_key", "token signed with an unknown key")
    raw = b64url_decode(keys[kid])
    if len(raw) != 32:
        raise AttestationError("unknown_key", "bad public key")
    return Ed25519PublicKey.from_public_bytes(raw)


# ------------------------------------------------------------------ verify
def verify_token(token: str, *, session_key: str, exam, college, now: float | None = None) -> dict:
    """Return verified claims or raise AttestationError. Consumes the nonce."""
    if not isinstance(token, str) or len(token) > 4096 or token.count(".") != 2:
        raise AttestationError("malformed", "not a compact JWS")
    header_b64, payload_b64, sig_b64 = token.split(".")
    try:
        header = json.loads(b64url_decode(header_b64))
        payload = json.loads(b64url_decode(payload_b64))
    except (ValueError, UnicodeDecodeError) as exc:
        raise AttestationError("malformed", "bad JSON") from exc
    if not isinstance(header, dict) or not isinstance(payload, dict):
        raise AttestationError("malformed", "bad JSON")
    if header.get("alg") != "EdDSA":
        raise AttestationError("bad_alg", "only EdDSA is accepted")
    signature = b64url_decode(sig_b64)

    key = get_public_key(str(header.get("kid", "")))
    try:
        key.verify(signature, f"{header_b64}.{payload_b64}".encode("ascii"))
    except InvalidSignature as exc:
        raise AttestationError("bad_signature", "signature does not verify") from exc

    if payload.get("aud") != AUDIENCE:
        raise AttestationError("wrong_audience", "token is not for ExamDesk")
    if str(payload.get("iss", "")).rstrip("/") != settings.AXONDESK_ISSUER:
        raise AttestationError("wrong_issuer", "token not issued by the configured AxonDesk")
    now = time.time() if now is None else now
    iat, exp = payload.get("iat"), payload.get("exp")
    if not isinstance(iat, (int, float)) or not isinstance(exp, (int, float)):
        raise AttestationError("malformed", "iat/exp missing")
    if exp < now - CLOCK_SKEW_SECONDS:
        raise AttestationError("expired", "token expired")
    if iat > now + CLOCK_SKEW_SECONDS or iat < now - CLOCK_SKEW_SECONDS - 120:
        raise AttestationError("bad_iat", "token issued at an implausible time")

    tid = str(payload.get("tid", ""))
    try:
        tid = str(uuid.UUID(tid))
    except ValueError as exc:
        raise AttestationError("wrong_tenant", "tenant id missing") from exc
    if tid not in college.tenant_ids:
        raise AttestationError("wrong_tenant", "PC belongs to an AxonDesk tenant this college does not trust")

    nonce = payload.get("nonce")
    if not isinstance(nonce, str) or not nonce:
        raise AttestationError("nonce_unknown", "nonce missing")
    _consume_nonce(nonce, session_key=session_key, exam=exam)

    return {
        "sub": str(payload.get("sub", ""))[:64],
        "host": str(payload.get("host", ""))[:255],
        "tid": tid,
    }
