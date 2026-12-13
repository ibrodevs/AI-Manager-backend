import json, os, sys
from pathlib import Path
import dj_database_url
from dotenv import load_dotenv
from corsheaders.defaults import default_headers

BASE_DIR = Path(__file__).resolve().parent.parent
# WSGI, management commands and the background runner share one configuration.
# Explicit process environment always takes precedence over the local file.
load_dotenv(BASE_DIR / ".env", override=False)


def env_list(name, default=""):
    return [value.strip() for value in os.getenv(name, default).split(",") if value.strip()]


DEBUG = os.getenv("DJANGO_DEBUG", "0") == "1"
PYTHONANYWHERE_FREE = os.getenv("PYTHONANYWHERE_FREE", "0") == "1"
REQUIRE_RESTRICTED_RUNTIME_DB = os.getenv("REQUIRE_RESTRICTED_RUNTIME_DB", "0") == "1"
ALLOW_OUTBOUND_EMAIL = os.getenv("ALLOW_OUTBOUND_EMAIL", "0") == "1"
SECRET_KEY = os.getenv("DJANGO_SECRET_KEY", "")
if not SECRET_KEY:
    if not DEBUG and "test" not in sys.argv:
        raise RuntimeError(
            "Set DJANGO_SECRET_KEY (or DJANGO_DEBUG=1 for local development)"
        )
    SECRET_KEY = "local-development-only-never-use-in-production"
ALLOWED_HOSTS = env_list("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1,testserver")
INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "drf_spectacular",
    "corsheaders",
    "core",
]
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "core.middleware.TenantMiddleware",
    "core.errors.VersionedApiErrorMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ]
        },
    }
]
DATABASES = {
    "default": dj_database_url.config(
        default=f"sqlite:///{BASE_DIR / 'db.sqlite3'}", conn_max_age=60
    )
}
if (
    not DEBUG
    and "test" not in sys.argv
    and DATABASES["default"]["ENGINE"].endswith("sqlite3")
    and not PYTHONANYWHERE_FREE
):
    raise RuntimeError("Production requires PostgreSQL with RLS; set DATABASE_URL")
if PYTHONANYWHERE_FREE:
    if not DATABASES["default"]["ENGINE"].endswith("sqlite3"):
        raise RuntimeError("PYTHONANYWHERE_FREE requires a local SQLite database")
    DATABASES["default"].setdefault("OPTIONS", {})["timeout"] = 20

AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"
    },
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]
LANGUAGE_CODE = "ru"
TIME_ZONE = "UTC"
USE_TZ = True
STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": ["core.auth.BearerAuthentication"],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "DEFAULT_PAGINATION_CLASS": "core.pagination.CorePagination",
    "PAGE_SIZE": 100,
    "DEFAULT_THROTTLE_CLASSES": [
        "rest_framework.throttling.AnonRateThrottle",
        "core.throttles.ReadWriteThrottle",
    ],
    "DEFAULT_THROTTLE_RATES": {
        "anon": os.getenv("API_ANON_RATE", "30/minute"),
        "read": os.getenv("API_READ_RATE", "600/minute"),
        "write": "120/minute",
    },
    "EXCEPTION_HANDLER": "core.errors.exception_handler",
}
SPECTACULAR_SETTINGS = {
    "TITLE": "ALL-менеджер API",
    "VERSION": "1.0.0",
    "SERVE_INCLUDE_SCHEMA": False,
    "ENUM_NAME_OVERRIDES": {"InternalDepartmentEnum": "core.platform_access.DEPARTMENTS", "NotificationAudienceRoleEnum": "core.communications.notifications.ROLES", "BusinessAssistantLanguageEnum": "core.business_onboarding.LANGUAGES", "NotificationChannelEnum": "core.communications.notifications.CHANNELS", "NotificationEventEnum": "core.communications.notifications.EVENTS", "PhoneLifecycleEventEnum": "core.communications.phone.OUTCOME", "DemoActionEnum": "core.demonstration.services.ACTIONS", "DemoRoleEnum": "core.demonstration.templates.ROLES", "DemoModeEnum": ["template", "your_business"], "DemoReviewModeEnum": ["your_business"], "RoleEnum": ["admin", "staff", "accountant"]},
    "POSTPROCESSING_HOOKS": [
        "drf_spectacular.hooks.postprocess_schema_enums",
        "core.schema.document_error_envelope",
    ],
}
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_SECURE = not DEBUG
CSRF_TRUSTED_ORIGINS = env_list("DJANGO_CSRF_TRUSTED_ORIGINS")
# Same-origin Next proxy traffic does not need CORS. Explicitly list any
# trusted browser origins for a deployed API; credentials remain disabled.
# Legacy installations can opt into the documented compatibility switch.
CORS_ALLOW_ALL_ORIGINS = os.getenv("CORS_ALLOW_ALL_ORIGINS", "1" if DEBUG else "0") == "1"
CORS_ALLOWED_ORIGINS = env_list("CORS_ALLOWED_ORIGINS")
CORS_ALLOW_CREDENTIALS = False
CORS_URLS_REGEX = r"^/api/.*$"
CORS_ALLOW_HEADERS = (*default_headers, "x-company-id", "x-webhook-timestamp", "x-webhook-signature")
# Enable only behind a proxy that sets/strips this header (PythonAnywhere).
if os.getenv("DJANGO_TRUST_PROXY", "0") == "1":
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    REST_FRAMEWORK["NUM_PROXIES"] = 1
SECURE_SSL_REDIRECT = os.getenv("DJANGO_SECURE_SSL_REDIRECT", "0") == "1"
SECURE_HSTS_SECONDS = int(os.getenv("DJANGO_SECURE_HSTS_SECONDS", "0"))
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = "DENY"
EMAIL_BACKEND = os.getenv(
    "EMAIL_BACKEND", "django.core.mail.backends.locmem.EmailBackend"
)
DEFAULT_FROM_EMAIL = os.getenv("DEFAULT_FROM_EMAIL", "noreply@localhost")
EMAIL_HOST = os.getenv("EMAIL_HOST", "")
EMAIL_PORT = int(os.getenv("EMAIL_PORT", "587"))
EMAIL_HOST_USER = os.getenv("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.getenv("EMAIL_HOST_PASSWORD", "")
EMAIL_USE_TLS = os.getenv("EMAIL_USE_TLS", "1") == "1"
EMAIL_TIMEOUT = float(os.getenv("EMAIL_TIMEOUT", "10"))
CELERY_BROKER_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")
CELERY_BEAT_SCHEDULE = {
    "outbox": {"task": "core.tasks.deliver_outbox", "schedule": 5.0},
    "waitlist": {"task": "core.tasks.expire_offers", "schedule": 30.0},
    "voice_leases": {"task": "core.tasks.expire_voice_leases", "schedule": 60.0},
}
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "")

# AI orchestration (core/assistant.py, core/llm.py). Keys stay on the server.
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
AI_PRIMARY_PROVIDER = os.getenv("AI_PRIMARY_PROVIDER", "anthropic")
AI_FALLBACK_PROVIDER = os.getenv("AI_FALLBACK_PROVIDER", "")
AI_MODEL = os.getenv("AI_MODEL", "claude-haiku-5-5")
AI_LLM_TIMEOUT_S = float(os.getenv("AI_LLM_TIMEOUT_S", "12"))
AI_MAX_TOOL_ROUNDS = int(os.getenv("AI_MAX_TOOL_ROUNDS", "4"))
AI_MAX_OUTPUT_TOKENS = int(os.getenv("AI_MAX_OUTPUT_TOKENS", "600"))
AI_RATE_LIMIT_PER_MINUTE = int(os.getenv("AI_RATE_LIMIT_PER_MINUTE", "20"))
AI_DAILY_TOKEN_BUDGET = int(os.getenv("AI_DAILY_TOKEN_BUDGET", "300000"))
# Deterministic test engine: labelled `offline` in replies. Must stay 0 in production.
AI_OFFLINE_TEST_MODE = os.getenv("AI_OFFLINE_TEST_MODE", "0") == "1"
# Seconds the gateway waits for a staff member to answer (TEL 17, default 20 s from the source spec).
VOICE_TRANSFER_TIMEOUT_S = int(os.getenv("VOICE_TRANSFER_TIMEOUT_S", "20"))

# Voice gateway service keys: {"key_id": "secret"}. Active key ids are also stored in
# ServiceCredential, so a key can be revoked without a deploy (TEL 10).
VOICE_SERVICE_KEYS = json.loads(os.getenv("VOICE_SERVICE_KEYS_JSON", "{}") or "{}")
AUDIO_STORAGE_ENABLED = os.getenv("AUDIO_STORAGE_ENABLED", "0") == "1"
S3_ENDPOINT_URL = os.getenv("S3_ENDPOINT_URL", "")
S3_REGION = os.getenv("S3_REGION", "us-east-1")
S3_BUCKET = os.getenv("S3_BUCKET", "allmanager-recordings")
S3_ACCESS_KEY_ID = os.getenv("S3_ACCESS_KEY_ID", "")
S3_SECRET_ACCESS_KEY = os.getenv("S3_SECRET_ACCESS_KEY", "")
S3_PRESIGN_TTL_SECONDS = int(os.getenv("S3_PRESIGN_TTL_SECONDS", "300"))
RECORDING_RETENTION_DAYS = int(os.getenv("RECORDING_RETENTION_DAYS", "30"))
if AUDIO_STORAGE_ENABLED and "test" not in sys.argv:
    missing_storage = [
        name
        for name, value in {
            "S3_ENDPOINT_URL": S3_ENDPOINT_URL,
            "S3_BUCKET": S3_BUCKET,
            "S3_ACCESS_KEY_ID": S3_ACCESS_KEY_ID,
            "S3_SECRET_ACCESS_KEY": S3_SECRET_ACCESS_KEY,
        }.items()
        if not value
    ]
    if missing_storage:
        raise RuntimeError(
            "Audio storage is enabled but required settings are missing: "
            + ", ".join(missing_storage)
        )
if not 60 <= S3_PRESIGN_TTL_SECONDS <= 900:
    raise RuntimeError("S3_PRESIGN_TTL_SECONDS must be between 60 and 900")
if RECORDING_RETENTION_DAYS < 1:
    raise RuntimeError("RECORDING_RETENTION_DAYS must be positive")

# Share rate-limit counters across API workers when Redis is configured.
if os.getenv("CACHE_URL"):
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": os.environ["CACHE_URL"],
            "KEY_PREFIX": os.getenv("CACHE_KEY_PREFIX", "allmanager"),
        }
    }
elif not DEBUG and not PYTHONANYWHERE_FREE and "test" not in sys.argv:
    # Shared throttling across WSGI workers without requiring a Redis service.
    # PostgreSQL deployments create this with manage.py createcachetable.
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.db.DatabaseCache",
            "LOCATION": "allmanager_cache",
            "KEY_PREFIX": os.getenv("CACHE_KEY_PREFIX", "allmanager"),
        }
    }

# Trusted public frontend origin used only by opted-in transactional delivery.
PUBLIC_APP_ORIGIN = os.getenv("PUBLIC_APP_ORIGIN", "").strip()

IDENTITY_EMAIL_ENABLED = os.getenv("IDENTITY_EMAIL_ENABLED", "0") == "1"
IDENTITY_SMS_SENDER = os.getenv("IDENTITY_SMS_SENDER", "")
ALLOW_DEMO_PASSWORD_LOGIN = DEBUG and os.getenv("ALLOW_DEMO_PASSWORD_LOGIN", "0") == "1"
GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "")
GOOGLE_REDIRECT_URI = os.getenv("GOOGLE_REDIRECT_URI", "")

# Explicit default-off gates. A configured credential is not consent to send.
COMMUNICATIONS_OUTBOUND_ENABLED = os.environ.get("COMMUNICATIONS_OUTBOUND_ENABLED", "0") == "1"

# Dedicated isolated, deny-by-default, provider-free gateway. No transport credentials.
GATEWAY6_SYNTHETIC_ENABLED = os.environ.get("GATEWAY6_SYNTHETIC_ENABLED") == "1"

# Provider-free Stage 7 demonstration. Synthetic-only is the safe default for any public staging.
DEMONSTRATION_ENABLED = os.getenv("DEMONSTRATION_ENABLED", "0") == "1"
DEMONSTRATION_SYNTHETIC_ONLY = os.getenv("DEMONSTRATION_SYNTHETIC_ONLY", "1") == "1"
DEMONSTRATION_TTL_MINUTES = min(30, max(5, int(os.getenv("DEMONSTRATION_TTL_MINUTES", "20"))))
DEMONSTRATION_HOURLY_LIMIT = min(200, max(1, int(os.getenv("DEMONSTRATION_HOURLY_LIMIT", "60"))))
