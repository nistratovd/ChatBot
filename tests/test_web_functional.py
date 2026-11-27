import csv
import json
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import CommandError, call_command
from django.test import override_settings
from django_otp.plugins.otp_totp.models import TOTPDevice

from tests.web_support import PASSWORD, WebTestCase


class PanelWorkflow(WebTestCase):
    def test_questions_create_edit_and_json_import(self):
        self.log_in()
        self.assertContains(self.get("/"), "Пока нет попыток")
        self.assertRedirects(
            self.post("/questions/new/", self.question_data()),
            "/questions/",
            fetch_redirect_response=False,
        )
        self.assertEqual(self.sql("SELECT text FROM questions"), [("Синтетический вопрос",)])
        self.assertEqual(
            self.sql("SELECT is_correct FROM answer_options ORDER BY id"), [(True,), (False,)]
        )
        form = self.get("/questions/1/").context["form"]
        self.assertRedirects(
            self.post(
                "/questions/1/",
                self.question_data(
                    version=form.initial["version"],
                    **{"options-INITIAL_FORMS": "2"},
                    text="Обновлённый вопрос",
                    sort_order=3,
                ),
            ),
            "/questions/",
            fetch_redirect_response=False,
        )
        sample = SimpleUploadedFile(
            "sample.json",
            Path("app/data/questions.example.json").read_bytes(),
            content_type="application/json",
        )
        self.assertRedirects(
            self.post("/questions/import/", {"document": sample}),
            "/questions/",
            fetch_redirect_response=False,
        )
        self.assertEqual(
            self.sql("SELECT sort_order FROM questions ORDER BY sort_order"), [(1,), (2,), (3,)]
        )
        self.assertContains(self.get("/questions/"), "Обновлённый вопрос")

    def test_access_and_confirmation(self):
        self.log_in()
        self.assertContains(self.get("/access/"), "Доступ открыт для всех")
        self.assertRedirects(
            self.post("/access/new/", {"user_id": 50123, "username": "@PanelTester"}),
            "/access/",
            fetch_redirect_response=False,
        )
        self.assertContains(self.get("/access/"), "@PanelTester")
        self.assertRedirects(
            self.post("/access/50123/", {"user_id": 7, "note": "Тестовая группа"}),
            "/access/",
            fetch_redirect_response=False,
        )
        self.assertEqual(
            self.sql("SELECT telegram_user_id, note FROM quiz_allowed_users"),
            [(50123, "Тестовая группа")],
        )
        remove_token = self.get("/access/50123/remove/").context["form"].initial["token"]
        response = self.post(
            "/access/50123/remove/", {"token": remove_token, "confirmation": "УБРАТЬ"}, follow=True
        )
        self.assertContains(response, "Последнего участника")
        open_token = self.get("/access/open/").context["form"].initial["token"]
        self.assertRedirects(
            self.post("/access/open/", {"token": open_token, "confirmation": "ДОСТУП"}),
            "/access/",
            fetch_redirect_response=False,
        )
        self.assertEqual(self.sql("SELECT telegram_user_id FROM quiz_allowed_users"), [])

    def test_find_and_remove_participant_from_access_list(self):
        self.log_in()
        self.sql("""
            INSERT INTO quiz_allowed_users (telegram_user_id, username)
            SELECT n, 'fixture_' || n FROM generate_series(1, 30) AS n
        """)
        self.assertNotContains(self.get("/access/"), "@fixture_30")
        filtered = self.get("/access/", data={"user_id": "30"})
        self.assertContains(filtered, "@fixture_30")
        self.assertNotContains(filtered, "@fixture_29")
        self.assertContains(filtered, 'href="/access/30/remove/"')
        self.assertContains(
            self.get("/access/", data={"user_id": "31"}), "Участник с таким Telegram ID не найден"
        )
        invalid = self.get("/access/", data={"user_id": "9223372036854775808"})
        self.assertIn("user_id", invalid.context["lookup"].errors)
        token = self.get("/access/30/remove/").context["form"].initial["token"]
        self.assertRedirects(
            self.post("/access/30/remove/", {"token": token, "confirmation": "УБРАТЬ"}),
            "/access/",
            fetch_redirect_response=False,
        )
        self.assertEqual(self.sql("SELECT count(*) FROM quiz_allowed_users"), [(29,)])

    def test_web_reports_include_participant_attempt_and_answer_details(self):
        self.log_in()
        self.post("/questions/new/", self.question_data(sort_order=7))
        self.sql("""
            INSERT INTO quiz_attempts (id, telegram_user_id, username, first_name, last_name,
                                       completed_at, total_questions, correct_answers, is_all_correct)
            VALUES (81, 50123, 'example_nick', '<Участник>', '=1+1', NOW(), 1, 1, true);
            INSERT INTO user_answers (attempt_id, telegram_user_id, question_id, option_id, is_correct)
            VALUES (81, 50123, 1, 1, true);
            INSERT INTO successful_users (telegram_user_id, attempt_id, username, first_name, last_name)
            VALUES (50123, 81, 'example_nick', '<Участник>', '=1+1')
        """)
        for kind in ("attempts", "answers", "winners"):
            with self.subTest(report=kind):
                url = f"/reports/{kind}/"
                response = self.get(url)
                self.assertContains(response, "example_nick")
                self.assertContains(response, "&lt;Участник&gt;")
                self.assertContains(response, "ID попытки")
                page_csv = self.get(f"{url}export/")
                full_csv = self.get(f"{url}export/?all=1")
                data = page_csv.content.decode("utf-8-sig")
                self.assertEqual(data, b"".join(full_csv.streaming_content).decode("utf-8-sig"))
                record = next(csv.DictReader(StringIO(data)))
                self.assertEqual(record["ID попытки"], "81")
                self.assertEqual(record["Фамилия"], "'=1+1")
                if kind == "attempts":
                    self.assertEqual(record["Ответов дано"], "1")
                    self.assertEqual(record["Всего вопросов"], "1")
                    self.assertTrue(record["Завершение"])
                elif kind == "answers":
                    self.assertEqual(record["Порядок вопроса"], "7")
                    self.assertContains(response, "<td>Да</td>", html=True)
                    self.assertEqual(record["Верно"], "да")

    @override_settings(WEB_ALLOW_RESET=True)
    def test_reports_and_reset_keep_questions(self):
        self.log_in()
        self.post("/questions/new/", self.question_data())
        attempt = self.sql("""
            INSERT INTO quiz_attempts (telegram_user_id, total_questions, correct_answers, completed_at)
            VALUES (50123, 1, 1, NOW()) RETURNING id
        """)[0][0]
        self.sql(
            "INSERT INTO user_answers (attempt_id,telegram_user_id,question_id,option_id,is_correct) VALUES (%s,50123,1,1,true)",
            (attempt,),
        )
        self.sql(
            "INSERT INTO successful_users (telegram_user_id, attempt_id) VALUES (50123,%s)",
            (attempt,),
        )
        self.assertContains(self.get("/"), "100% завершили")
        self.assertContains(self.get("/reports/attempts/"), "Завершена")
        self.assertContains(self.get("/reports/answers/"), "Синтетический вопрос")
        self.assertContains(self.get("/reports/winners/"), "50123")
        self.assertIn("50123", self.get("/reports/winners/export/").content.decode("utf-8-sig"))
        self.create_draw_result()
        token = self.get("/maintenance/archive/").context["form"].initial["token"]
        self.assertRedirects(
            self.post("/maintenance/archive/", {"token": token, "confirmation": "АРХИВ"}),
            "/maintenance/",
            fetch_redirect_response=False,
        )
        archive_id = self.sql("SELECT id FROM quiz_round_archive")[0][0]
        self.assertEqual(self.sql("SELECT count(*) FROM quiz_attempts"), [(1,)])
        token = self.get("/maintenance/results/").context["form"].initial["token"]
        self.assertRedirects(
            self.post("/maintenance/results/", {"token": token, "confirmation": "РЕЗУЛЬТАТЫ"}),
            "/maintenance/",
            fetch_redirect_response=False,
        )
        self.assertEqual(self.sql("SELECT count(*) FROM questions"), [(1,)])
        self.assertEqual(self.sql("SELECT count(*) FROM quiz_attempts"), [(0,)])
        self.assertEqual(self.sql("SELECT count(*) FROM successful_users"), [(0,)])
        self.assertEqual(self.sql("SELECT id FROM quiz_round_archive"), [(archive_id,)])
        self.assertContains(self.get("/archives/"), str(archive_id))
        snapshot = json.loads(b"".join(self.get(f"/archives/{archive_id}/").streaming_content))
        self.assertEqual(snapshot["round"]["result"]["telegram_message_id"], 123)
        self.assertEqual(
            sorted(e["kind"] for e in snapshot["entries"]),
            [
                "answer",
                "attempt",
                "option",
                "option",
                "question",
                "successful_user",
            ],
        )

    def test_report_cursor_and_streaming_csv(self):
        self.log_in()
        self.sql("""
            INSERT INTO quiz_attempts (telegram_user_id, started_at, total_questions)
            SELECT n, NOW(), 1 FROM generate_series(1, 27) AS n
        """)
        first = self.get("/reports/attempts/")
        before = first.context["next_cursor"]
        self.assertEqual(len(first.context["rows"]), 25)
        following = self.get("/reports/attempts/", data={"before": before})
        self.assertEqual(len(following.context["rows"]), 2)
        self.assertFalse(
            set(map(tuple, first.context["rows"])) & set(map(tuple, following.context["rows"]))
        )
        self.assertEqual(self.get("/reports/answers/", data={"before": before}).status_code, 404)
        export = self.get("/reports/attempts/export/?all=1")
        self.assertTrue(export.streaming)
        self.assertEqual(
            len(b"".join(export.streaming_content).decode("utf-8-sig").splitlines()), 28
        )

    def test_staff_enrollment_uses_private_file_and_revokes_old_device(self):
        with TemporaryDirectory() as private_dir:
            path = Path(private_dir) / "enrollment"
            with patch(
                "app.web.management.commands.enroll_web_admin.getpass", return_value=PASSWORD
            ):
                call_command(
                    "enroll_web_admin", "new-staff", create=True, output=path, stdout=StringIO()
                )
            user = get_user_model().objects.get(username="new-staff")
            self.assertTrue(user.is_staff)
            self.assertFalse(user.is_superuser)
            self.assertTrue(user.password.startswith("argon2$argon2id$"))
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertTrue(path.read_text().startswith("otpauth://totp/"))
            old_device = TOTPDevice.objects.get(user=user)
            call_command(
                "enroll_web_admin", "new-staff", output=path.with_suffix(".new"), stdout=StringIO()
            )
            self.assertFalse(TOTPDevice.objects.filter(pk=old_device.pk).exists())

    def test_enrollment_from_private_password_file(self):
        with TemporaryDirectory() as directory:
            password = Path(directory) / "password"
            output = Path(directory) / "enrollment"
            password.write_text(PASSWORD + "\n", encoding="utf-8")
            password.chmod(0o644)
            with self.assertRaisesMessage(CommandError, "Use a private password file"):
                call_command(
                    "enroll_web_admin",
                    "automated-staff",
                    create=True,
                    output=output,
                    password_file=password,
                    stdout=StringIO(),
                )
            self.assertFalse(output.exists())
            password.chmod(0o600)
            call_command(
                "enroll_web_admin",
                "automated-staff",
                create=True,
                output=output,
                password_file=password,
                stdout=StringIO(),
            )
            user = get_user_model().objects.get(username="automated-staff")
            self.assertTrue(user.check_password(PASSWORD))
            self.assertTrue(TOTPDevice.objects.filter(user=user, confirmed=True).exists())
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)
