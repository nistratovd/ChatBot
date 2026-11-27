import time
from concurrent.futures import ThreadPoolExecutor

from django.conf import settings
from django.contrib.sessions.models import Session
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connections
from django.test import override_settings
from django.utils import timezone
from django_otp import DEVICE_ID_SESSION_KEY

from app.web import quiz
from app.web.protection import take_request_slot
from tests.web_support import PASSWORD, WebTestCase


class PanelSecurity(WebTestCase):
    def test_anonymous_and_password_only_and_revoked_staff_are_denied(self):
        for url in (
            "/",
            "/questions/",
            "/questions/42/",
            "/access/42/",
            "/reports/answers/export/",
            "/maintenance/all/",
        ):
            self.assertRedirects(self.get(url), "/login/", fetch_redirect_response=False)
        self.client.force_login(self.admin)
        self.assertEqual(self.get("/questions/").status_code, 403)
        self.log_in()
        self.admin.is_staff = False
        self.admin.save(update_fields=["is_staff"])
        self.assertEqual(self.get("/reports/winners/export/").status_code, 403)
        self.admin.is_staff = True
        self.admin.save(update_fields=["is_staff"])
        self.device.refresh_from_db()
        self.device.last_t = -1
        self.device.save(update_fields=["last_t"])
        self.log_in()
        self.device.confirmed = False
        self.device.save(update_fields=["confirmed"])
        self.assertEqual(self.get("/questions/").status_code, 403)

    def test_login_requires_valid_otp_rotates_session_and_denies_replay(self):
        self.get("/login/")
        session = self.client.session
        session["pre_login"] = True
        session.save()
        old_cookie = session.session_key
        wrong_code = "888888" if self.code() != "888888" else "777777"
        code = self.code()
        payload = {"username": self.admin.username, "password": PASSWORD, "code": wrong_code}
        response = self.post("/login/", payload)
        self.assertContains(response, "Проверьте логин, пароль и одноразовый код.")
        self.assertNotContains(response, PASSWORD)
        self.assertNotIn(DEVICE_ID_SESSION_KEY, self.client.session)
        self.device.refresh_from_db()
        self.device.throttling_failure_count = 0
        self.device.save(update_fields=["throttling_failure_count"])
        response = self.post("/login/", {**payload, "code": code})
        self.assertRedirects(response, "/", fetch_redirect_response=False)
        cookie = response.cookies[settings.SESSION_COOKIE_NAME]
        self.assertNotEqual(cookie.value, old_cookie)
        self.assertEqual(
            (cookie["secure"], cookie["httponly"], cookie["samesite"]), (True, True, "Strict")
        )
        self.assertEqual(self.get("/logout/").status_code, 405)
        self.assertRedirects(self.post("/logout/", {}), "/login/", fetch_redirect_response=False)
        self.get("/login/")
        self.assertContains(self.post("/login/", {**payload, "code": code}), "Проверьте логин")
        self.assertRedirects(self.get("/"), "/login/", fetch_redirect_response=False)

    def test_absolute_session_expiry(self):
        self.log_in()
        session = self.client.session
        session["authenticated_at"] = time.time() - settings.SESSION_ABSOLUTE_AGE - 1
        session.save()
        self.assertRedirects(self.get("/"), "/login/", fetch_redirect_response=False)

    def test_csrf_origin_bounds_and_methods(self):
        self.log_in()
        data = self.question_data()
        without = self.client.post(
            "/questions/new/", data, secure=True, HTTP_ORIGIN="https://testserver"
        )
        self.assertEqual(without.status_code, 403)
        self.assertEqual(
            self.post("/questions/new/", data, HTTP_ORIGIN="https://other.example").status_code, 403
        )
        self.assertEqual(self.get("/maintenance/all/").status_code, 403)
        huge = self.client.post(
            "/questions/import/",
            "a",
            content_type="text/plain",
            secure=True,
            CONTENT_LENGTH=str(settings.MAX_REQUEST_BYTES + 1),
        )
        self.assertEqual(huge.status_code, 413)
        self.assertEqual(self.sql("SELECT count(*) FROM questions"), [(0,)])
        self.assertEqual(self.client.put("/questions/new/", secure=True).status_code, 403)
        self.assertEqual(self.client.options("/questions/new/", secure=True).status_code, 405)

    def test_html_escape_photo_url_and_sql_data(self):
        self.log_in()
        text = '<script>alert("test")</script> \' ; --'
        response = self.post(
            "/questions/new/", self.question_data(text=text, photo_url="http://127.0.0.1/")
        )
        self.assertContains(response, "разрешённый хост")
        self.assertEqual(self.sql("SELECT count(*) FROM questions"), [(0,)])
        self.assertRedirects(
            self.post("/questions/new/", self.question_data(text=text)),
            "/questions/",
            fetch_redirect_response=False,
        )
        self.assertEqual(self.sql("SELECT text FROM questions"), [(text,)])
        self.assertContains(self.get("/questions/"), "&lt;script&gt;")
        self.assertNotContains(self.get("/questions/"), text)
        self.assertEqual(self.get("/questions/9223372036854775808/").status_code, 404)

    def test_invalid_import_is_atomic_and_csv_is_safe(self):
        self.log_in()
        for content in (
            b'{"text":"bad"}',
            b"[[[",
            b'[{"sort_order":1,"sort_order":2}]',
            b" " * 250001,
        ):
            file = SimpleUploadedFile(
                "../../../upload.json", content, content_type="application/json"
            )
            self.assertEqual(self.post("/questions/import/", {"document": file}).status_code, 200)
        self.assertEqual(self.sql("SELECT count(*) FROM questions"), [(0,)])
        self.post("/questions/new/", self.question_data(text="=2+2"))
        self.sql("INSERT INTO quiz_attempts (telegram_user_id,total_questions) VALUES (22,1)")
        self.sql(
            "INSERT INTO user_answers (attempt_id,telegram_user_id,question_id,option_id,is_correct) VALUES (1,22,1,1,true)"
        )
        response = self.get("/reports/answers/export/?page=1")
        self.assertIn("'=2+2", response.content.decode("utf-8-sig"))
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertIn("attachment;", response.headers["Content-Disposition"])
        self.assertEqual(self.get("/reports/unknown/export/").status_code, 404)
        self.assertContains(
            self.post("/questions/new/", self.question_data(sort_order=2)), "Вопросы используются"
        )
        self.assertEqual(self.sql("SELECT count(*) FROM questions"), [(1,)])

    @override_settings(WEB_ALLOW_RESET=True)
    def test_destructive_confirmation_is_scoped_and_single_use(self):
        self.log_in()
        self.sql("INSERT INTO quiz_attempts (telegram_user_id,total_questions) VALUES (42,0)")
        self.assertEqual(self.get("/maintenance/results/").status_code, 403)
        self.create_draw_result("pending", None)
        for state in ("draft", "pending", "sending", "failed", "uncertain", "published"):
            self.sql("UPDATE quiz_draw_result SET publication_state=%s", (state,))
            self.assertEqual(self.get("/maintenance/all/").status_code, 403)
            self.assertEqual(self.post("/maintenance/results/", {}).status_code, 403)
        self.sql("UPDATE quiz_draw_result SET telegram_message_id=123")
        token = self.get("/maintenance/results/").context["form"].initial["token"]
        self.assertEqual(self.sql("SELECT count(*) FROM quiz_attempts"), [(1,)])
        self.assertContains(
            self.post("/maintenance/results/", {"token": token, "confirmation": "НЕВЕРНО"}),
            "Введите указанную фразу",
        )
        self.assertRedirects(
            self.post("/maintenance/all/", {"token": token, "confirmation": "ОЧИСТИТЬ"}),
            "/maintenance/all/",
            fetch_redirect_response=False,
        )
        self.assertEqual(self.sql("SELECT count(*) FROM quiz_attempts"), [(1,)])
        self.assertRedirects(
            self.post("/maintenance/results/", {"token": token, "confirmation": "РЕЗУЛЬТАТЫ"}),
            "/maintenance/",
            fetch_redirect_response=False,
        )
        self.sql("INSERT INTO quiz_attempts (telegram_user_id,total_questions) VALUES (43,0)")
        self.create_draw_result()
        self.assertRedirects(
            self.post("/maintenance/results/", {"token": token, "confirmation": "РЕЗУЛЬТАТЫ"}),
            "/maintenance/results/",
            fetch_redirect_response=False,
        )
        self.assertEqual(self.sql("SELECT telegram_user_id FROM quiz_attempts"), [(43,)])

    def test_headers_and_private_paths(self):
        response = self.get("/login/")
        self.assertIn("frame-ancestors 'none'", response.headers["Content-Security-Policy"])
        self.assertNotIn("unsafe", response.headers["Content-Security-Policy"])
        self.assertEqual(response.headers["X-Frame-Options"], "DENY")
        self.assertEqual(response.headers["Referrer-Policy"], "same-origin")
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertIn("max-age=", response.headers["Strict-Transport-Security"])
        self.assertNotIn("Access-Control-Allow-Origin", response.headers)
        for url in (
            "/.env",
            "/.git/config",
            "/manage.py",
            "/assets/../../.env",
            "/assets/SECURITY_REQUIREMENTS.md",
        ):
            self.assertEqual(self.get(url).status_code, 404)
        http = self.client.get("/login/")
        self.assertTrue(http.headers["Location"].startswith("https://"))

    def test_login_burst_is_limited_by_source(self):
        self.get("/login/")
        for _ in range(8):
            self.post("/login/", {"username": "wrong"})
        self.assertEqual(self.post("/login/", {"username": "any"}).status_code, 429)
        self.assertEqual(
            self.post("/login/", {"username": "any"}, REMOTE_ADDR="192.0.2.15").status_code, 200
        )

    def test_rate_counter_is_atomic_across_workers(self):
        def hit(index):
            try:
                return take_request_slot("parallel-test", "same-actor", limit=3, seconds=60)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=6) as workers:
            self.assertEqual(sum(workers.map(hit, range(6))), 3)

    def test_question_edit_conflict_and_lock(self):
        self.log_in()
        self.post("/questions/new/", self.question_data())
        version = self.get("/questions/1/").context["form"].initial["version"]
        self.post(
            "/questions/1/",
            self.question_data(
                version=version, text="Первая правка", **{"options-INITIAL_FORMS": "2"}
            ),
        )
        second = self.post(
            "/questions/1/",
            self.question_data(
                version=version, text="Устаревшая правка", **{"options-INITIAL_FORMS": "2"}
            ),
        )
        self.assertContains(second, "Вопрос уже изменили")
        self.assertEqual(self.sql("SELECT text FROM questions"), [("Первая правка",)])

        def concurrent_writer():
            try:
                with quiz.cursor(lock_quiz=True):
                    return False
            except quiz.QuizBusy:
                return True
            finally:
                connections.close_all()

        with quiz.cursor(lock_quiz=True), ThreadPoolExecutor(max_workers=1) as worker:
            self.assertTrue(worker.submit(concurrent_writer).result(timeout=5))

    def test_expired_idle_session_and_invalid_host(self):
        self.log_in()
        key = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        Session.objects.filter(pk=key).update(expire_date=timezone.now())
        self.assertRedirects(self.get("/"), "/login/", fetch_redirect_response=False)
        self.assertEqual(self.get("/login/", HTTP_HOST="wrong.example").status_code, 400)

    @override_settings(WEB_PHOTO_HOSTS={"images.example.test"})
    def test_only_configured_exact_https_photo_host_is_accepted(self):
        self.log_in()
        for url in (
            "https://images.example.test.evil.test/img",
            "https://name@images.example.test/img",
            "https://images.example.test:80/img",
            "https://127.0.0.1/img",
        ):
            self.assertContains(
                self.post("/questions/new/", self.question_data(photo_url=url)), "разрешённый хост"
            )
        self.assertRedirects(
            self.post(
                "/questions/new/", self.question_data(photo_url="https://images.example.test/img")
            ),
            "/questions/",
            fetch_redirect_response=False,
        )
