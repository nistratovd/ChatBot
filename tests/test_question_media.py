import asyncio
import json
import random
from base64 import b64decode
from io import BytesIO
from struct import pack
from unittest.mock import AsyncMock

import asyncpg
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connections
from django.test import Client
from PIL import Image

from app.bot import _send_question
from app.repository import QuizRepository
from app.web import quiz
from app.web.question_media import MAX_MEDIA_BYTES
from tests.web_support import WebTestCase


def box(kind, body):
    return pack(">I4s", len(body) + 8, kind) + body


class QuestionMediaTests(WebTestCase):
    def test_photo_upload_replace_with_video_send_and_remove(self):
        self.log_in()
        stream = BytesIO()
        pixels = random.Random(351).randbytes(400 * 400 * 3)
        Image.frombytes("RGB", (400, 400), pixels).save(stream, format="PNG")
        image = stream.getvalue()
        self.assertGreater(len(image), 270_000)
        self.assertRedirects(
            self.post(
                "/questions/new/",
                self.question_data(media=SimpleUploadedFile("image.png", image)),
            ),
            "/questions/",
            fetch_redirect_response=False,
        )

        database = connections["quiz"].settings_dict

        async def send(mode):
            async with await asyncpg.create_pool(
                host=database["HOST"] or None,
                port=int(database["PORT"] or 5432),
                database=database["NAME"],
                user=database["USER"],
                password=database["PASSWORD"],
                min_size=1,
                max_size=1,
            ) as pool:
                repository = QuizRepository(pool)
                question = await repository.get_next_question(987)
                self.assertEqual(question.media_format, mode)
                options = await repository.get_options(question.id)
                message = AsyncMock()
                await _send_question(message, question, options, repository, None, 987)
                method, field = (
                    (message.answer_video, "video")
                    if mode == "mp4"
                    else (message.answer_photo, "photo")
                )
                method.assert_awaited_once()
                kwargs = method.await_args.kwargs
                self.assertEqual(kwargs[field].data, question.media_data)
                self.assertEqual(kwargs["caption"], "Вопрос 1:\nСинтетический вопрос")
                self.assertEqual(len(kwargs["reply_markup"].inline_keyboard), 2)
                message.answer.assert_not_awaited()

        asyncio.run(send("png"))
        editor = "/questions/1/"
        preview = "/questions/1/photo/"
        page = self.get(editor)
        self.assertContains(page, "Загружен файл PNG")
        self.assertContains(page, f'src="{preview}"')
        self.assertRedirects(
            Client().get(preview, secure=True), "/login/", fetch_redirect_response=False
        )
        response = self.get(preview)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "image/png")
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertEqual(response.content, self.sql("SELECT media_data FROM questions")[0][0])

        def save(**changes):
            form = self.get(editor).context["form"]
            fields = self.question_data(version=form.initial["version"], **changes)
            fields["options-INITIAL_FORMS"] = "2"
            self.assertRedirects(
                self.post(editor, fields), "/questions/", fetch_redirect_response=False
            )

        save()
        self.assertEqual(self.sql("SELECT media_format FROM questions"), [("png",)])
        video = (
            box(b"ftyp", b"isom\0\0\0\0")
            + box(b"mdat", b"sample")
            + box(b"moov", box(b"trak", box(b"mdia", box(b"hdlr", b"\0" * 8 + b"vide"))))
        )
        save(media=SimpleUploadedFile("video.mp4", video, content_type="video/mp4"))
        asyncio.run(send("mp4"))
        self.assertNotContains(self.get(editor), f'src="{preview}"')
        self.assertEqual(self.get(preview).status_code, 404)

        quiz.import_questions(
            [
                (
                    {
                        "sort_order": 1,
                        "text": "Импортированный вопрос",
                        "photo_url": "",
                        "photo_file_id": "",
                        "is_active": True,
                    },
                    [{"text": "Да", "is_correct": True}, {"text": "Нет", "is_correct": False}],
                )
            ]
        )
        self.assertEqual(self.sql("SELECT media_format FROM questions"), [("mp4",)])
        self.create_draw_result()
        quiz.archive_round(quiz.published_draw())
        self.assertEqual(
            self.sql("""
                SELECT data->>'media_format', decode(data->>'media_base64', 'base64')
                FROM quiz_round_archive_entries WHERE kind='question'
            """),
            [("mp4", video)],
        )
        self.sql("DELETE FROM quiz_draw_result")
        save(remove_media="on")
        self.assertEqual(self.sql("SELECT media_format,media_data FROM questions"), [(None, None)])

    def test_export_import_restores_questions_and_attachments(self):
        url = "/questions/export/"
        self.assertRedirects(self.get(url), "/login/", fetch_redirect_response=False)
        self.log_in()
        stream = BytesIO()
        pixels = random.Random(325).randbytes(400 * 400 * 3)
        Image.frombytes("RGB", (400, 400), pixels).save(stream, format="PNG")
        self.assertRedirects(
            self.post(
                "/questions/new/",
                self.question_data(
                    sort_order=7,
                    text="Вопрос с фото",
                    media=SimpleUploadedFile("image.png", stream.getvalue()),
                ),
            ),
            "/questions/",
            fetch_redirect_response=False,
        )
        self.assertRedirects(
            self.post(
                "/questions/new/",
                self.question_data(
                    sort_order=3,
                    text="Скрытый вопрос",
                    is_active="",
                    photo_file_id="example_file_id",
                ),
            ),
            "/questions/",
            fetch_redirect_response=False,
        )
        image_data = self.sql("SELECT media_data FROM questions WHERE sort_order=7")[0][0]
        self.assertContains(self.get("/questions/"), "Экспорт JSON")
        downloaded = self.get(url)
        self.assertEqual(downloaded.status_code, 200)
        self.assertEqual(downloaded["Content-Disposition"], 'attachment; filename="questions.json"')
        self.assertEqual(downloaded["Cache-Control"], "no-store")
        document = json.loads(downloaded.content)
        self.assertEqual([question["sort_order"] for question in document], [3, 7])
        self.assertFalse(document[0]["is_active"])
        self.assertEqual(document[0]["photo_file_id"], "example_file_id")
        self.assertEqual(
            document[1]["options"],
            [
                {"text": "Да", "is_correct": True},
                {"text": "Нет", "is_correct": False},
            ],
        )
        self.assertEqual(b64decode(document[1]["media"]["base64"]), image_data)
        self.assertEqual(self.get("/questions/1/export/").json(), [document[1]])
        self.assertGreater(len(downloaded.content), 270_000)
        self.sql("DELETE FROM questions")
        self.assertRedirects(
            self.post(
                "/questions/import/",
                {"document": SimpleUploadedFile("questions.json", downloaded.content)},
            ),
            "/questions/",
            fetch_redirect_response=False,
        )
        self.assertEqual(
            self.sql(
                "SELECT sort_order,text,is_active,photo_file_id,media_format FROM questions ORDER BY sort_order"
            ),
            [
                (3, "Скрытый вопрос", False, "example_file_id", None),
                (7, "Вопрос с фото", True, None, "png"),
            ],
        )
        self.assertEqual(self.get(url).json(), document)

    def test_export_over_limit_falls_back_to_page_or_single_question(self):
        self.log_in()
        self.sql("""
            INSERT INTO questions (sort_order, text)
            SELECT n, 'Тестовый вопрос' FROM generate_series(1, 101) n
        """)
        response = self.get("/questions/export/", follow=True)
        self.assertContains(response, "Скачайте текущую страницу или вопросы отдельными файлами")
        page = self.get("/questions/export/?page=2").json()
        self.assertEqual(len(page), quiz.PAGE_SIZE)
        self.assertEqual(page[0]["sort_order"], quiz.PAGE_SIZE + 1)
        self.assertEqual(self.get("/questions/1/export/").status_code, 200)

    def test_upload_rejects_fake_media_and_oversized_requests(self):
        self.log_in()
        for name, fake, content_type in (
            ("example.png", b"<svg/>", "image/png"),
            ("example.mp4", box(b"ftyp", b"isom\0\0\0\0"), "video/mp4"),
        ):
            page = self.post(
                "/questions/new/",
                self.question_data(media=SimpleUploadedFile(name, fake, content_type=content_type)),
            )
            self.assertIn("media", page.context["form"].errors)
        large = SimpleUploadedFile("large.mp4", b"\0" * (MAX_MEDIA_BYTES + 1))
        page = self.post("/questions/new/", self.question_data(media=large))
        self.assertContains(page, "10 МиБ")
        self.assertEqual(self.sql("SELECT count(*) FROM questions"), [(0,)])
