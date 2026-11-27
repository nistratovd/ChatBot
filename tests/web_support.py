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
            for path in sorted(Path("app/sql").glob("*.sql")):
                db.execute(path.read_text(encoding="utf-8"))

    def setUp(self):
        with connections["quiz"].cursor() as db:
            db.execute("""
                TRUNCATE quiz_allowed_users, bot_chat_messages, successful_users, user_answers,
                         quiz_attempts, answer_options, questions RESTART IDENTITY
            """)
            db.execute(
                "UPDATE quiz_access_settings SET pending_schedule=FALSE, pending_chat_id=NULL, chat_id=NULL, denied_message='', welcome_message=''"
            )
            db.execute("DELETE FROM quiz_round_archive_entries")
            db.execute("DELETE FROM quiz_round_archive")
            db.execute("DELETE FROM quiz_draw_result")
            db.execute("DELETE FROM quiz_run_settings")
            db.execute("DELETE FROM quiz_telegram_chats")
            db.execute("INSERT INTO quiz_run_settings DEFAULT VALUES")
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

    def create_draw_result(self, state="published", message_id=123):
        self.sql("""
            INSERT INTO quiz_telegram_chats
                (chat_id, title, chat_type, bot_status, event_date, update_id, can_post_messages)
            VALUES (-100123, 'Тестовый канал', 'channel', 'administrator', NOW(), 1, true)
            ON CONFLICT DO NOTHING
        """)
        self.sql(
            """
            INSERT INTO quiz_draw_result
                (starts_at, ends_at, min_correct_percent, requested_count, eligible_count, winners,
                 announcement, publication_chat_id, publication_state, telegram_message_id)
            VALUES (NOW() - interval '2 hours', NOW() - interval '1 hour', 100, 1, 0, '[]',
                    'Итог тестового раунда', -100123, %s, %s)
            """,
            (state, message_id),
        )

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
