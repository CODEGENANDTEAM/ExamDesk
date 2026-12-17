"""ExamDesk settings.

Local development needs no environment at all (SQLite, in-memory channel
layer, local-memory cache, DEBUG on). Production is configured entirely from
environment variables; see README.md and deploy/install.sh.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent.parent


def env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def env_list(name: str, default: str = "") -> list[str]:
    return [item.strip() for item in os.getenv(name, default).split(",") if item.strip()]


DEBUG = env_bool("DJANGO_DEBUG", True)
SECRET_KEY = os.getenv("DJANGO_SECRET_KEY", "")
if not SECRET_KEY:
    if not DEBUG:
        raise ImproperlyConfigured("DJANGO_SECRET_KEY is required when DJANGO_DEBUG is false")
    SECRET_KEY = "dev-only-insecure-key-do-not-use-in-production"  # noqa: S105

ALLOWED_HOSTS = env_list("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1,testserver")
CSRF_TRUSTED_ORIGINS = env_list("DJANGO_CSRF_TRUSTED_ORIGINS")

INSTALLED_APPS = [
    "daphne",
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "channels",
    "accounts",
    "academics",
    "exams",
    "uploaddesk",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "accounts.middleware.SecurityHeadersMiddleware",
    # Before CommonMiddleware: picks the URLconf for uploaddesk.<domain>.
    "uploaddesk.middleware.UploadDeskHostMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

if not DEBUG:
    # Static files come from the image (collectstatic at build time), compressed and cache-busted.
    MIDDLEWARE.insert(1, "whitenoise.middleware.WhiteNoiseMiddleware")

ROOT_URLCONF = "examdesk.urls"
ASGI_APPLICATION = "examdesk.asgi.application"
WSGI_APPLICATION = "examdesk.wsgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "accounts.context_processors.examdesk",
            ],
        },
    },
]

if os.getenv("POSTGRES_HOST"):
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": os.getenv("POSTGRES_DB", "examdesk"),
            "USER": os.getenv("POSTGRES_USER", "examdesk"),
            "PASSWORD": os.getenv("POSTGRES_PASSWORD", ""),
            "HOST": os.getenv("POSTGRES_HOST"),
            "PORT": os.getenv("POSTGRES_PORT", "5432"),
            "CONN_MAX_AGE": 60,
            "CONN_HEALTH_CHECKS": True,
        }
    }
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "db.sqlite3",
            # Local dev only: wait for the write lock instead of failing parallel requests.
            "OPTIONS": {"timeout": 20, "transaction_mode": "IMMEDIATE"},
        }
    }

REDIS_URL = os.getenv("REDIS_URL", "").strip()
if REDIS_URL:
    CHANNEL_LAYERS = {
        "default": {
            "BACKEND": "channels_redis.core.RedisChannelLayer",
            # redis-py 8 defaults socket_timeout to 5 s, which is the same as the
            # channels-redis blocking pop; raise it so websockets are not dropped.
            "CONFIG": {"hosts": [{"address": REDIS_URL, "socket_timeout": 30}]},
        }
    }
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": os.getenv("EXAMDESK_CACHE_URL", REDIS_URL),
            "KEY_PREFIX": "examdesk",
            "TIMEOUT": 300,
        }
    }
else:
    CHANNEL_LAYERS = {"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}}
    CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}

AUTH_USER_MODEL = "accounts.User"
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 10}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]
LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "home"
LOGOUT_REDIRECT_URL = "login"

LANGUAGE_CODE = "en-in"
# Stored in UTC (USE_TZ), displayed and entered in India time.
TIME_ZONE = "Asia/Kolkata"
USE_I18N = False
USE_TZ = True

STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "static"]
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {
        "BACKEND": (
            "django.contrib.staticfiles.storage.StaticFilesStorage"
            if DEBUG
            else "whitenoise.storage.CompressedManifestStaticFilesStorage"
        ),
        # World-readable on purpose: FILE_UPLOAD_PERMISSIONS (0o640, for uploaded student
        # documents) would otherwise also apply to collectstatic, which runs as root at image
        # build time, and the web process (user examdesk) could not read staticfiles.json.
        "OPTIONS": {"file_permissions_mode": 0o644, "directory_permissions_mode": 0o755},
    },
}
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Uploads: student/question sheets are small; keep the ceiling low.
DATA_UPLOAD_MAX_MEMORY_SIZE = 2 * 1024 * 1024
FILE_UPLOAD_MAX_MEMORY_SIZE = 2 * 1024 * 1024
DATA_UPLOAD_MAX_NUMBER_FIELDS = 2000
IMPORT_MAX_BYTES = 2 * 1024 * 1024
IMPORT_MAX_ROWS = 5000

# ------------------------------------------------------------------ security
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_AGE = 12 * 3600
CSRF_COOKIE_HTTPONLY = True  # pages read the token from <meta name="csrf-token">
CSRF_COOKIE_SAMESITE = "Lax"
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "same-origin"
SECURE_CROSS_ORIGIN_OPENER_POLICY = "same-origin"
X_FRAME_OPTIONS = "DENY"

# Real client IP comes only from the X-Forwarded-For hop our own Caddy adds.
TRUST_PROXY = env_bool("EXAMDESK_TRUST_PROXY", False)
if TRUST_PROXY:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

if not DEBUG:
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SESSION_COOKIE_NAME = "__Host-examdesk-session"
    CSRF_COOKIE_NAME = "__Host-examdesk-csrf"
    SECURE_SSL_REDIRECT = env_bool("DJANGO_SECURE_SSL_REDIRECT", True)
    SECURE_REDIRECT_EXEMPT = [r"^healthz/"]
    SECURE_HSTS_SECONDS = int(os.getenv("DJANGO_SECURE_HSTS_SECONDS", "31536000"))
    SECURE_HSTS_INCLUDE_SUBDOMAINS = False
    if not ALLOWED_HOSTS:
        raise ImproperlyConfigured("DJANGO_ALLOWED_HOSTS is required in production")

# ------------------------------------------------------------------ ExamDesk
# AxonDesk lab-PC attestation (see exams/attestation.py for the contract).
AXONDESK_ISSUER = os.getenv("AXONDESK_ISSUER", "https://axondesk.codexonic.cloud").rstrip("/")
AXONDESK_JWKS_URL = os.getenv(
    "AXONDESK_JWKS_URL", f"{AXONDESK_ISSUER}/.well-known/axondesk-attestation.json"
)
AXONDESK_AGENT_URL = os.getenv("AXONDESK_AGENT_URL", "http://127.0.0.1:47853")
AXONDESK_JWKS_CACHE_SECONDS = int(os.getenv("AXONDESK_JWKS_CACHE_SECONDS", "3600"))
ATTESTATION_INTERVAL_SECONDS = 60
# A mid-exam attestation older than this (two missed rounds plus slack) is a
# violation even if the browser stopped reporting.
ATTESTATION_STALE_SECONDS = int(os.getenv("ATTESTATION_STALE_SECONDS", "150"))

# The exam page polls state every 15 s; silence longer than this is flagged on the monitor.
SILENT_BROWSER_SECONDS = int(os.getenv("SILENT_BROWSER_SECONDS", "60"))

# Two reports closer than this (blur + visibilitychange from one switch) count once.
VIOLATION_DEDUPE_SECONDS = 2

# Exam timeline relative to the scheduled start T0 (Exam.starts_at):
#   T0 - EXAM_WAITING_ROOM_SECONDS  sign-in opens; students wait in the waiting room
#   T0 - EXAM_WARNING_SECONDS       the mandatory warning screen (acknowledge + full screen)
#   T0                              every waiting student's exam starts at the same moment
EXAM_WAITING_ROOM_SECONDS = 5 * 60
EXAM_WARNING_SECONDS = 60

# Faculty-issued one-time recovery codes (see exams/services.py, "recovery").
RECOVERY_CODE_LENGTH = 8
RECOVERY_CODE_TTL_SECONDS = 10 * 60
RECOVERY_CODE_MAX_TRIES = 5  # wrong entries before the code is invalidated
RECOVERY_RATE_PER_ATTEMPT = (20, 300)  # code entries per attempt per 5 minutes

# ------------------------------------------------------------------ mobile exams (camera proctored)
# Exam.mobile_proctored replaces the AxonDesk lab-PC check with the phone's front camera.
# Face tracking (MediaPipe Face Landmarker) runs in the student's browser; the browser
# reports proctoring events and the server alone decides which of them are violations.
#
# Per event kind:
#   violation_ms   one continuous episode at least this long is a violation (None: never)
#   min_confidence episodes below this detector confidence never count
#   repeat         (n, seconds): n episodes of at least report_ms within this window count as one violation
#   report_ms      the browser reports an episode once it lasted this long (shorter ones are noise)
# Tuned so a glance down at the phone, a blink, a head tilt or a moment out of frame is not a
# violation: looking away needs 6 s without a break (or 4 separate looks of 1.5 s within 2 minutes),
# and head/eye angles are measured from the student's own baseline taken at the face check.
PROCTOR_RULES = {
    "no_face": {"violation_ms": 5000, "min_confidence": 0.5, "repeat": (3, 120), "report_ms": 1500},
    "multiple_faces": {"violation_ms": 2000, "min_confidence": 0.6, "repeat": (2, 120), "report_ms": 1000},
    "looking_away": {"violation_ms": 6000, "min_confidence": 0.6, "repeat": (4, 120), "report_ms": 1500},
    "camera_muted": {"violation_ms": 3000, "min_confidence": 0.0, "repeat": None, "report_ms": 1000},
    "camera_ended": {"violation_ms": 0, "min_confidence": 0.0, "repeat": None, "report_ms": 0},
    "orientation": {"violation_ms": 2000, "min_confidence": 0.0, "repeat": (3, 120), "report_ms": 1000},
    "long_press": {"violation_ms": None, "min_confidence": 0.0, "repeat": (3, 60), "report_ms": 600},
    "selection": {"violation_ms": None, "min_confidence": 0.0, "repeat": (3, 60), "report_ms": 0},
    "context_menu": {"violation_ms": None, "min_confidence": 0.0, "repeat": (3, 60), "report_ms": 0},
    "face_too_far": {"violation_ms": None, "min_confidence": 0.0, "repeat": None, "report_ms": 3000},
    "face_too_close": {"violation_ms": None, "min_confidence": 0.0, "repeat": None, "report_ms": 3000},
    "poor_light": {"violation_ms": None, "min_confidence": 0.0, "repeat": None, "report_ms": 3000},
    "tracking_unavailable": {"violation_ms": None, "min_confidence": 0.0, "repeat": None, "report_ms": 0},
}
# Face tracking frame rate on the phone (frames analysed per second).
PROCTOR_FPS = 5
# The browser sends a camera heartbeat every PROCTOR_HEARTBEAT_SECONDS; questions are only
# served while the last one is fresher than PROCTOR_CAMERA_STALE_SECONDS. A stale heartbeat
# is never a violation by itself (mobile data drops), it only pauses the paper until the
# browser reports the camera again.
PROCTOR_HEARTBEAT_SECONDS = 10
PROCTOR_CAMERA_STALE_SECONDS = 60
PROCTOR_MAX_EVENTS_PER_BATCH = 40
PROCTOR_EVENT_RATE = (240, 60)  # events per attempt per minute
PROCTOR_MAX_EVENT_AGE_SECONDS = 30 * 60  # a queued event older than this is dated "now - 30 min"
# Snapshots: small JPEGs from the front camera, every PROCTOR_SNAPSHOT_SECONDS and on violations.
PROCTOR_SNAPSHOT_SECONDS = 30
PROCTOR_SNAPSHOT_MAX_BYTES = 150 * 1024
PROCTOR_SNAPSHOT_MAX_SIDE = 640
PROCTOR_SNAPSHOT_RATE = (8, 60)  # uploads per attempt per minute
PROCTOR_RETENTION_CHOICES = (7, 30, 90, 180)  # days; Exam.snapshot_retention_days

SIGNIN_RATE_PER_IP = (30, 300)  # 30 attempts per 5 minutes per IP
SIGNIN_RATE_PER_ROLL = (8, 300)  # 8 attempts per 5 minutes per college roll number
LOGIN_RATE_PER_IP = (20, 300)

# ------------------------------------------------------------------ UploadDesk
# Document submissions with copy detection (uploaddesk/). Students use their own
# host (e.g. uploaddesk.codexonic.cloud), served by this same app: requests for a
# host in UPLOADDESK_HOSTS get uploaddesk/urls_public.py. Every host must also be in
# DJANGO_ALLOWED_HOSTS. Empty (local development): the student pages are at /upload/.
UPLOADDESK_HOSTS = [h.lower() for h in env_list("UPLOADDESK_HOSTS")]
# Uploaded files: outside the (read-only) image, on the uploads volume in production.
MEDIA_ROOT = Path(os.getenv("UPLOADDESK_MEDIA_ROOT", str(BASE_DIR / "media")))
# No MEDIA_URL route: files are only served through permission-checked views.
FILE_UPLOAD_TEMP_DIR = os.getenv("UPLOADDESK_TEMP_DIR") or None
FILE_UPLOAD_PERMISSIONS = 0o640
UPLOADDESK_MAX_BYTES = int(os.getenv("UPLOADDESK_MAX_BYTES", str(20 * 1024 * 1024)))
UPLOADDESK_PARSE_TIMEOUT = int(os.getenv("UPLOADDESK_PARSE_TIMEOUT", "30"))  # seconds per file
UPLOADDESK_PARSE_ISOLATE = env_bool("UPLOADDESK_PARSE_ISOLATE", True)  # parse in a child process
# Embeddings for reworded-copy detection: "auto" (ONNX model when present, else
# lexical), "onnx" (required) or "lexical". See uploaddesk/embeddings.py.
UPLOADDESK_EMBEDDING = os.getenv("UPLOADDESK_EMBEDDING", "auto").strip().lower()
UPLOADDESK_MODEL_DIR = os.getenv("UPLOADDESK_MODEL_DIR", str(BASE_DIR / ".model-cache"))
UPLOADDESK_EMBED_THREADS = int(os.getenv("UPLOADDESK_EMBED_THREADS", "2"))
UPLOADDESK_LEXICAL_THRESHOLD = 0.6
UPLOADDESK_SIGNIN_RATE_PER_IP = (40, 300)
UPLOADDESK_SIGNIN_RATE_PER_ROLL = (8, 300)
# AxonDesk "barred from submissions" lookup (see uploaddesk/integrity.py).
AXONDESK_INTEGRITY_URL = os.getenv("AXONDESK_INTEGRITY_URL", f"{AXONDESK_ISSUER}/api/v1/integrity/barred/")
AXONDESK_INTEGRITY_TOKEN = os.getenv("AXONDESK_INTEGRITY_TOKEN", "")
UPLOADDESK_INTEGRITY_FAIL_MODE = os.getenv("UPLOADDESK_INTEGRITY_FAIL_MODE", "closed").strip().lower()
UPLOADDESK_INTEGRITY_CACHE_SECONDS = int(os.getenv("UPLOADDESK_INTEGRITY_CACHE_SECONDS", "60"))
UPLOADDESK_INTEGRITY_DOWN_CACHE_SECONDS = int(os.getenv("UPLOADDESK_INTEGRITY_DOWN_CACHE_SECONDS", "20"))
if UPLOADDESK_INTEGRITY_FAIL_MODE not in ("open", "closed"):
    raise ImproperlyConfigured("UPLOADDESK_INTEGRITY_FAIL_MODE must be 'open' or 'closed'")

LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    "loggers": {
        "examdesk": {"handlers": ["console"], "level": LOG_LEVEL, "propagate": False},
        "django.request": {"handlers": ["console"], "level": "WARNING", "propagate": False},
        "django.security": {"handlers": ["console"], "level": "WARNING", "propagate": False},
    },
}

TESTING = len(sys.argv) > 1 and sys.argv[1] == "test"
if TESTING:
    PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
    LOGGING["loggers"]["django.request"]["level"] = "CRITICAL"
    LOGGING["loggers"]["examdesk"]["level"] = "CRITICAL"
    # Parse uploads in-process (fast); the child-process path has its own tests.
    UPLOADDESK_PARSE_ISOLATE = False
