import asyncio
import random
from io import BytesIO
from struct import pack
from unittest.mock import AsyncMock

import asyncpg
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connections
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
                self.assertEqual(kwargs["caption"], "Синтетический вопрос")
                self.assertEqual(len(kwargs["reply_markup"].inline_keyboard), 2)
                message.answer.assert_not_awaited()

        asyncio.run(send("png"))
        editor = "/questions/1/"
        self.assertContains(self.get(editor), "Загружен файл PNG")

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
