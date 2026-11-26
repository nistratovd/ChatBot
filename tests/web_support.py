from pathlib import Path

from django.contrib.auth import get_user_model
from django.db import connections
from django.test import Client, TransactionTestCase
from django_otp.oath import totp
from django_otp.plugins.otp_totp.models import TOTPDevice

from app.web.models import RequestWindow

PASSWORD = "synthetic-test-password-381!"


class WebTestCase(TransactionTestCase):
    databases = {"default", "quiz"}

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        with connections["quiz"].cursor() as db:
            db.execute(Path("app/sql/001_init.sql").read_text(encoding="utf-8"))

    def setUp(self):
        with connections["quiz"].cursor() as db:
            db.execute("""
                TRUNCATE quiz_allowed_users, bot_chat_messages, successful_users, user_answers,
                         quiz_attempts, answer_options, questions RESTART IDENTITY
            """)
        RequestWindow.objects.all().delete()
        self.client = Client(enforce_csrf_checks=True)
        self.admin = get_user_model().objects.create_user(
            "test-admin", password=PASSWORD, is_staff=True
        )
        self.device = TOTPDevice.objects.create(user=self.admin, name="Test device")

    def get(self, url, **kwargs):
        return self.client.get(url, secure=True, **kwargs)

    def post(self, url, data, **kwargs):
        token = self.client.cookies.get("__Host-quiz-csrf")
        kwargs.setdefault("HTTP_ORIGIN", "https://testserver")
        return self.client.post(
            url, data, secure=True, HTTP_X_CSRFTOKEN=token.value if token else "", **kwargs
        )

    def log_in(self):
        self.get("/login/")
        self.assertRedirects(
            self.post(
                "/login/",
                {
                    "username": self.admin.username,
                    "password": PASSWORD,
                    "code": self.code(),
                },
            ),
            "/",
            fetch_redirect_response=False,
        )

    def code(self):
        return f"{totp(self.device.bin_key):06d}"

    def sql(self, query, params=None):
        with connections["quiz"].cursor() as db:
            db.execute(query, params)
            return db.fetchall() if db.description else []

    def question_data(self, **kwargs):
        return {
            "sort_order": 1,
            "text": "Синтетический вопрос",
            "is_active": "on",
            "options-TOTAL_FORMS": "2",
            "options-INITIAL_FORMS": "0",
            "options-0-text": "Да",
            "options-0-is_correct": "on",
            "options-1-text": "Нет",
            **kwargs,
        }
