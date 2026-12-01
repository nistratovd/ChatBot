import logging
import re
import time
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address

from django.conf import settings
from django.contrib.auth import logout
from django.core import signing
from django.core.exceptions import DisallowedHost
from django.db.models import F
from django.http import HttpResponse, HttpResponseForbidden, HttpResponseRedirect
from django.urls import Resolver404, resolve
from django.utils.crypto import get_random_string, salted_hmac

from app.web.models import RequestWindow, UsedConfirmation
from app.web.question_media import (
    MAX_QUESTION_IMPORT_REQUEST_BYTES,
    MAX_QUESTION_REQUEST_BYTES,
    QUESTION_EDITOR_PATH,
    QUESTION_IMPORT_PATH,
)

audit_logger = logging.getLogger("quiz.audit")
PUBLIC_VIEWS = {"login", "style", "editor-js"}
LOOPBACK = {"127.0.0.1", "::1"}
CSP = (
    "default-src 'none'; style-src 'self'; script-src 'self'; img-src 'self'; "
    "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
)


def audit(event, request=None, *, detail="-"):
    user_id = request.user.pk if request and hasattr(request, "user") else None
    audit_logger.info("event=%s actor=%s detail=%s", event, user_id or "-", detail)


class ResponseProtection:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.META.get("REMOTE_ADDR") not in LOOPBACK:
            request.META.pop("HTTP_X_FORWARDED_PROTO", None)
            request.META.pop("HTTP_X_QUIZ_CLIENT_IP", None)
        response = self.get_response(request)
        response["Content-Security-Policy"] = CSP
        response["Permissions-Policy"] = "camera=(), microphone=(), geolocation=(), payment=()"
        response["Cache-Control"] = "no-store"
        response["Pragma"] = "no-cache"
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        return response


class RequestBounds:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        try:
            request.get_host()
        except DisallowedHost:
            audit("host_rejected")
            return HttpResponse("Некорректный адрес панели.", status=400)
        if request.method == "POST":
            size = request.META.get("CONTENT_LENGTH", "")
            if not size.isascii() or not size.isdecimal() or len(size) > 12:
                return HttpResponse("Укажите размер запроса.", status=411)
            limit = settings.MAX_REQUEST_BYTES
            if request.content_type == "multipart/form-data":
                if request.path_info == QUESTION_IMPORT_PATH:
                    limit = MAX_QUESTION_IMPORT_REQUEST_BYTES
                elif re.fullmatch(QUESTION_EDITOR_PATH, request.path_info):
                    limit = MAX_QUESTION_REQUEST_BYTES
            if int(size) > limit:
                audit("request_too_large")
                return HttpResponse("Превышен допустимый размер запроса.", status=413)
        return self.get_response(request)


class StaffAccess:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        try:
            route = resolve(request.path_info).url_name
        except Resolver404:
            return self.get_response(request)
        if route in PUBLIC_VIEWS:
            return self.get_response(request)
        if not request.user.is_authenticated:
            audit("anonymous_access", request, detail=route)
            return HttpResponseRedirect(settings.LOGIN_URL)
        authenticated_at = request.session.get("authenticated_at", 0)
        if not (
            request.user.is_staff
            and request.user.is_verified()
            and request.user.otp_device.confirmed
        ):
            audit("access_denied", request, detail=route)
            logout(request)
            return HttpResponseForbidden("Недостаточно прав.")
        if time.time() - authenticated_at >= settings.SESSION_ABSOLUTE_AGE:
            audit("session_expired", request)
            logout(request)
            return HttpResponseRedirect(settings.LOGIN_URL)
        if route != "logout":
            scope, limit = ("write", 30) if request.method == "POST" else ("read", 120)
            if route in {"export", "archive-export", "question-export", "question-export-one"}:
                scope, limit = "export", 10
            if not take_request_slot(scope, str(request.user.pk), limit=limit, seconds=60):
                audit("rate_limited", request, detail=scope)
                return rate_limited(60)
        return self.get_response(request)


class DatabaseRouting:
    def allow_migrate(self, db, app_label, model_name=None, **hints):
        return db == "default"


def client_address(request):
    peer = request.META.get("REMOTE_ADDR", "")
    value = (
        request.META.get("HTTP_X_QUIZ_CLIENT_IP", peer)
        if settings.WEB_TRUST_PROXY and peer in LOOPBACK
        else peer
    )
    try:
        address = ip_address(value)
        return str(address)
    except ValueError:
        return "unknown"


def take_request_slot(scope, subject, *, limit, seconds):
    bucket = int(time.time()) // seconds
    key = salted_hmac("quiz-rate", f"{scope}:{subject}:{bucket}", algorithm="sha256").hexdigest()
    expires = datetime.fromtimestamp((bucket + 1) * seconds, tz=UTC)
    RequestWindow.objects.get_or_create(key=key, defaults={"expires_at": expires})
    return bool(RequestWindow.objects.filter(pk=key, hits__lt=limit).update(hits=F("hits") + 1))


def rate_limited(seconds):
    return HttpResponse(
        "Слишком много запросов. Повторите позже.",
        status=429,
        headers={"Retry-After": str(seconds)},
    )


def confirmation_session(request):
    return salted_hmac(
        "quiz-confirm-session", request.session.session_key or "", algorithm="sha256"
    ).hexdigest()


def issue_confirmation(request, action):
    return signing.dumps(
        {"scope": action, "session": confirmation_session(request), "nonce": get_random_string(32)},
        salt="quiz-confirm",
    )


def consume_confirmation(request, token, action):
    try:
        data = signing.loads(token, salt="quiz-confirm", max_age=300)
    except signing.BadSignature:
        return False
    if data["scope"] != action or data["session"] != confirmation_session(request):
        return False
    digest = salted_hmac("quiz-used", token, algorithm="sha256").hexdigest()
    expires = datetime.now(UTC) + timedelta(minutes=5)
    _, created = UsedConfirmation.objects.get_or_create(
        digest=digest, defaults={"expires_at": expires}
    )
    return created
