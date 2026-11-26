import os
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.validators import DomainNameValidator
from psycopg import Error as PostgreSQLConnectionError
from psycopg.conninfo import conninfo_to_dict

BASE_DIR = Path(__file__).resolve().parent
DEBUG = False
SECRET_KEY = os.environ.get("WEB_SECRET_KEY", "")
if len(SECRET_KEY) < 50:
    raise ImproperlyConfigured("WEB_SECRET_KEY must contain at least 50 characters.")

ALLOWED_HOSTS = os.environ.get("WEB_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",")
if any(not host or "*" in host for host in ALLOWED_HOSTS):
    raise ImproperlyConfigured("Specify explicit WEB_ALLOWED_HOSTS.")

ROOT_URLCONF = "app.web.urls"
WSGI_APPLICATION = "app.web.wsgi.application"
INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django_otp",
    "django_otp.plugins.otp_totp",
    "app.web",
]
MIDDLEWARE = [
    "app.web.protection.ResponseProtection",
    "django.middleware.security.SecurityMiddleware",
    "app.web.protection.RequestBounds",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django_otp.middleware.OTPMiddleware",
    "app.web.protection.StaffAccess",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": False,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    }
]


def postgres(variable):
    try:
        options = conninfo_to_dict(os.environ[variable])
        host = options.pop("host", "")
        destinations = (host + "," + options.get("hostaddr", "")).split(",")
        local = all(
            address in ("", "localhost", "127.0.0.1", "::1") or address.startswith("/")
            for address in destinations
        )
        if not local and options.get("sslmode") != "verify-full":
            raise ImproperlyConfigured(f"Use sslmode=verify-full for a remote {variable}.")
        return {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": options.pop("dbname"),
            "USER": options.pop("user"),
            "PASSWORD": options.pop("password", ""),
            "HOST": host,
            "PORT": options.pop("port", ""),
            "OPTIONS": {"connect_timeout": 5, **options},
        }
    except (KeyError, ValueError, PostgreSQLConnectionError):
        raise ImproperlyConfigured(f"Set {variable} to a PostgreSQL DSN.") from None


DATABASES = {"default": postgres("WEB_AUTH_DSN"), "quiz": postgres("WEB_QUIZ_DSN")}
DATABASE_ROUTERS = ["app.web.protection.DatabaseRouting"]
PASSWORD_HASHERS = [
    "django.contrib.auth.hashers.Argon2PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2PasswordHasher",
]
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
        "OPTIONS": {"min_length": 14},
    },
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

USE_TZ = True
LANGUAGE_CODE = "ru"
TIME_ZONE = os.environ.get("WEB_TIME_ZONE", "Europe/Moscow")
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
LOGIN_URL = "/login/"
SESSION_COOKIE_NAME = "__Host-quiz-session"
SESSION_COOKIE_SECURE = True
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Strict"
SESSION_COOKIE_AGE = 1800
SESSION_ABSOLUTE_AGE = 8 * 60 * 60
SESSION_SAVE_EVERY_REQUEST = True
MESSAGE_STORAGE = "django.contrib.messages.storage.session.SessionStorage"
CSRF_COOKIE_NAME = "__Host-quiz-csrf"
CSRF_COOKIE_SECURE = True
CSRF_COOKIE_HTTPONLY = True
CSRF_COOKIE_SAMESITE = "Strict"
CSRF_FAILURE_VIEW = "app.web.views.csrf_failure"
SECURE_SSL_REDIRECT = True
SECURE_HSTS_SECONDS = 31536000
SECURE_REFERRER_POLICY = "same-origin"
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = "DENY"
WEB_TRUST_PROXY = os.environ.get("WEB_TRUST_PROXY") == "1"
if WEB_TRUST_PROXY:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

WEB_ALLOW_RESET = os.environ.get("WEB_ALLOW_RESET") == "1"
WEB_PHOTO_HOSTS = frozenset(
    host.strip()
    for host in os.environ.get("WEB_PHOTO_HOSTS", "").lower().split(",")
    if host.strip()
)
for host in WEB_PHOTO_HOSTS:
    try:
        DomainNameValidator(accept_idna=False)(host)
    except ValidationError:
        raise ImproperlyConfigured("Specify exact public DNS photo hosts.") from None
    if host.endswith((".localhost", ".local", ".internal", ".")):
        raise ImproperlyConfigured("Specify exact public DNS photo hosts.")
MAX_REQUEST_BYTES = 270_000
MAX_IMPORT_BYTES = 250_000
DATA_UPLOAD_MAX_MEMORY_SIZE = MAX_REQUEST_BYTES
DATA_UPLOAD_MAX_NUMBER_FIELDS = 140
DATA_UPLOAD_MAX_NUMBER_FILES = 1
FILE_UPLOAD_MAX_MEMORY_SIZE = MAX_REQUEST_BYTES
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"audit": {"format": "%(asctime)s %(levelname)s %(message)s"}},
    "handlers": {
        "audit": {"class": "logging.StreamHandler", "formatter": "audit"},
        "discard": {"class": "logging.NullHandler"},
    },
    "loggers": {
        "quiz.audit": {"handlers": ["audit"], "level": "INFO", "propagate": False},
        "django.request": {"handlers": ["discard"], "propagate": False},
        "django.security": {"handlers": ["discard"], "propagate": False},
    },
}
