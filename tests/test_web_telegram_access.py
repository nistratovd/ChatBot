from asyncio import run

import asyncpg
from aiogram import Bot, Dispatcher
from aiogram.types import Update
from django.db import connections

from app.bot import router
from app.repository import QuizRepository
from tests.web_support import WebTestCase


class TelegramAccessPanelTests(WebTestCase):
    def record_chats(self):
        self.sql("""
            INSERT INTO quiz_telegram_chats (chat_id, title, chat_type, bot_status, event_date, update_id)
            VALUES (-10001, '<Квиз>', 'channel', 'administrator', now(), 1),
                   (-10002, 'Группа обсуждений', 'supergroup', 'member', now(), 2)
        """)

    def test_settings_require_login_and_csrf(self):
        url = "/access/telegram/"
        self.assertRedirects(self.get(url), "/login/", fetch_redirect_response=False)
        self.log_in()
        response = self.client.post(url, {"welcome_message": "Привет"}, secure=True)
        self.assertEqual(response.status_code, 403)

    def test_chats_and_messages_saved_only_for_eligible_target(self):
        self.log_in()
        self.record_chats()
        url = "/access/telegram/"
        response = self.get(url)
        self.assertContains(response, "&lt;Квиз&gt;")
        self.assertContains(response, "Группа обсуждений")
        fields = {
            "chat_id": "-10001",
            "welcome_message": "Привет!",
            "denied_message": "Вступите в канал.",
        }
        response = self.post(url, {**fields, "chat_id": "-10002"})
        self.assertIn("chat_id", response.context["form"].errors)
        self.assertRedirects(self.post(url, fields), url, fetch_redirect_response=False)
        self.assertEqual(
            self.sql("SELECT chat_id,welcome_message,denied_message FROM quiz_access_settings"),
            [(-10001, "Привет!", "Вступите в канал.")],
        )
        self.assertContains(self.get("/"), "По членству в Telegram")
        self.assertContains(self.get("/access/"), "Проверка членства активна")
        self.sql("UPDATE quiz_telegram_chats SET bot_status='removed' WHERE chat_id=-10001")
        self.assertContains(self.get(url), "Бот удалён")
        self.assertRedirects(
            self.post(url, {**fields, "welcome_message": "Обновлено"}),
            url,
            fetch_redirect_response=False,
        )
        self.assertEqual(
            self.sql("SELECT chat_id,welcome_message FROM quiz_access_settings"),
            [(-10001, "Обновлено")],
        )

    def test_telegram_update_records_chat_and_ignores_older_event(self):
        db = connections["quiz"].settings_dict
        bot_user = {"id": 123456, "is_bot": True, "first_name": "QuizBot"}
        operator = {"id": 42, "is_bot": False, "first_name": "Test"}
        chat = {"id": -10001, "type": "channel", "title": "Тестовый канал"}

        async def dispatch():
            pool = await asyncpg.create_pool(
                host=db["HOST"] or None,
                port=int(db["PORT"] or 5432),
                database=db["NAME"],
                user=db["USER"],
                password=db["PASSWORD"],
                min_size=1,
                max_size=2,
            )
            try:
                dispatcher = Dispatcher(repo=QuizRepository(pool))
                dispatcher.include_router(router)
                async with Bot("123456:synthetic_test_only") as bot:
                    for update_id, old, new in [
                        (12, "left", "member"),
                        (13, "member", "left"),
                        (11, "left", "member"),
                    ]:
                        update = Update.model_validate(
                            {
                                "update_id": update_id,
                                "my_chat_member": {
                                    "chat": chat,
                                    "from": operator,
                                    "date": 1700000000,
                                    "old_chat_member": {"status": old, "user": bot_user},
                                    "new_chat_member": {"status": new, "user": bot_user},
                                },
                            }
                        )
                        await dispatcher.feed_update(bot, update)
                    # In a public group the message router should not create quiz attempts.
                    group_start = Update.model_validate(
                        {
                            "update_id": 14,
                            "message": {
                                "message_id": 1,
                                "date": 1700000000,
                                "from": operator,
                                "chat": {
                                    "id": -10002,
                                    "type": "supergroup",
                                    "title": "Тестовая группа",
                                },
                                "text": "/start",
                                "entities": [{"type": "bot_command", "offset": 0, "length": 6}],
                            },
                        }
                    )
                    await dispatcher.feed_update(bot, group_start)
            finally:
                await pool.close()

        run(dispatch())
        self.assertEqual(
            self.sql("SELECT chat_id, title, bot_status, update_id FROM quiz_telegram_chats"),
            [(-10001, "Тестовый канал", "removed", 13)],
        )
        self.assertEqual(self.sql("SELECT count(*) FROM quiz_attempts"), [(0,)])
