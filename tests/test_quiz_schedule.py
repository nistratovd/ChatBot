import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import asyncpg
from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import SendMessage
from aiogram.types import User
from django.db import connections

from app.bot import process_answer
from app.quiz_access import AccessPolicyChanged
from app.quiz_announcement import format_announcement
from app.quiz_publication import confirm_channel_publication, publish_draw
from app.quiz_run import QuizClosed, draw_due_winners
from app.repository import QuizRepository
from app.web import quiz
from tests.web_support import WebTestCase


class QuizScheduleTests(WebTestCase):
    async def open_pool(self):
        db = self.database
        return await asyncpg.create_pool(
            host=db["HOST"] or None,
            port=int(db["PORT"] or 5432),
            database=db["NAME"],
            user=db["USER"],
            password=db["PASSWORD"],
            min_size=1,
            max_size=4,
        )

    def setUp(self):
        super().setUp()
        self.database = connections["quiz"].settings_dict

    def test_admin_validates_dates_and_announcement(self):
        url = "/quiz/"
        self.assertRedirects(self.get(url), "/login/", fetch_redirect_response=False)
        self.log_in()
        fields = {
            "revision": self.get(url).context["current"]["revision"],
            "active": "on",
            "automatic_draw": "on",
            "starts_at": "2035-01-01T12:00",
            "ends_at": "2035-01-02T12:00",
            "min_correct_percent": "90",
            "winner_count": "2",
            "announcement_template": "Итог: {winners}",
        }
        response = self.post(
            url,
            {
                **fields,
                "ends_at": "2034-01-01T12:00",
                "announcement_template": "{winners.__class__}",
            },
        )
        self.assertContains(response, "Окончание должно быть позже начала")
        self.assertContains(response, "Проверьте шаблон")
        response = self.post(
            url, {**fields, "winner_count": 100, "announcement_template": "{winners} " * 3}
        )
        self.assertContains(response, "Сократите шаблон")
        self.assertRedirects(self.post(url, fields), url, fetch_redirect_response=False)
        self.assertContains(self.get(url), "Ожидает начала")
        self.assertEqual(self.post(url, {**fields, "winner_count": "3"}).status_code, 409)
        self.assertEqual(
            self.sql("SELECT min_correct_percent, winner_count FROM quiz_run_settings"), [(90, 2)]
        )

    def test_final_telegram_message_shows_only_completed_participants_own_score_when_enabled(self):
        self.log_in()
        self.sql("""
            INSERT INTO questions (sort_order,text) VALUES (10,'Первый вопрос'), (30,'Второй вопрос');
            INSERT INTO questions (sort_order,text,is_active) VALUES (20,'Скрытый вопрос',FALSE);
            INSERT INTO answer_options (question_id, text, is_correct, sort_order)
            VALUES (1,'Да',TRUE,1), (1,'Нет',FALSE,2), (2,'Да',TRUE,1), (2,'Нет',FALSE,2);
        """)

        def save_settings(enabled):
            page = self.get("/quiz/")
            form = {
                "revision": page.context["current"]["revision"],
                "active": "on",
                "min_correct_percent": 100,
                "winner_count": 1,
                "announcement_template": "{winners}",
                "completion_message": "Спасибо <участник>!",
            }
            if enabled:
                form["show_participant_statistics"] = "on"
            self.assertRedirects(self.post("/quiz/", form), "/quiz/", fetch_redirect_response=False)
            self.assertEqual(quiz.quiz_schedule()[0]["show_participant_statistics"], enabled)

        page = self.get("/quiz/")
        self.assertContains(page, "Показывать участнику его результат")
        self.assertFalse(page.context["current"]["show_participant_statistics"])
        save_settings(True)
        first = User(id=501, first_name="Первый", is_bot=False)
        second = User(id=502, first_name="Второй", is_bot=False)

        async def complete_and_check():
            async with await self.open_pool() as pool:
                repo = QuizRepository(pool)
                own = await repo.get_or_create_active_attempt(first)
                self.assertEqual((await repo.get_next_question(own.id)).display_number, 1)
                other = await repo.get_or_create_active_attempt(second)
                await repo.save_answer(attempt_id=other.id, user=second, option_id=1)
                await repo.save_answer(attempt_id=other.id, user=second, option_id=3)
                await repo.save_answer(attempt_id=own.id, user=first, option_id=1)
                next_question = await repo.get_next_question(own.id)
                self.assertEqual(
                    (next_question.text, next_question.display_number), ("Второй вопрос", 2)
                )
                for attempt_id, user_id in (
                    (own.id, first.id),
                    (other.id, first.id),
                    (other.id, None),
                ):
                    self.assertEqual(
                        await repo.completion_message(attempt_id=attempt_id, user_id=user_id),
                        "Спасибо <участник>!",
                    )
                message = AsyncMock()
                message.chat = SimpleNamespace(id=first.id, type=ChatType.PRIVATE)
                message.message_id = 500
                message.answer.return_value = SimpleNamespace(chat=message.chat, message_id=501)
                callback = SimpleNamespace(
                    data=f"answer:v2:{own.id}:4",
                    message=message,
                    from_user=first,
                    answer=AsyncMock(),
                    bot=AsyncMock(),
                )
                await process_answer(callback, repo)
                message.answer.assert_awaited_once()
                self.assertEqual(
                    message.answer.await_args.args[0],
                    "Спасибо &lt;участник&gt;!\n\nТвой результат:\n"
                    "Правильных ответов: 1\nНеправильных ответов: 1",
                )
                self.assertIn(
                    "Правильных ответов: 2\nНеправильных ответов: 0",
                    await repo.completion_message(attempt_id=other.id, user_id=second.id),
                )
                return own.id

        own_id = asyncio.run(complete_and_check())
        save_settings(False)

        async def check_disabled():
            async with await self.open_pool() as pool:
                self.assertEqual(
                    await QuizRepository(pool).completion_message(
                        attempt_id=own_id, user_id=first.id
                    ),
                    "Спасибо <участник>!",
                )

        asyncio.run(check_disabled())

    def test_empty_quiz_does_not_record_attempts_and_legacy_rows_are_hidden(self):
        actor = User(id=1234, first_name="Участник", is_bot=False)
        second = User(id=5678, first_name="Другой участник", is_bot=False)
        self.sql("INSERT INTO quiz_attempts (telegram_user_id) VALUES (1234)")

        async def flow():
            async with await self.open_pool() as pool:
                repo = QuizRepository(pool)
                for participant in (actor, second):
                    with self.assertRaisesRegex(QuizClosed, "Нет активного квиза"):
                        await repo.get_or_create_active_attempt(participant)
                self.assertEqual(await pool.fetchval("SELECT count(*) FROM quiz_attempts"), 1)
                await pool.execute(
                    "INSERT INTO questions (sort_order, text) VALUES (1, 'Тестовый вопрос')"
                )
                attempt_id = await pool.fetchval("SELECT id FROM quiz_attempts")
                attempt = await repo.get_or_create_active_attempt(actor)
                self.assertEqual((attempt.id, attempt.total_questions), (attempt_id, 1))

        self.assertEqual(quiz.dashboard()["attempt_count"], 0)
        self.assertEqual(quiz.dashboard()["latest"], [])
        self.assertEqual(quiz.report_rows("attempts"), [])
        asyncio.run(flow())
        self.assertEqual(quiz.dashboard()["attempt_count"], 1)

    def test_gate_rejects_before_start_paused_and_at_end(self):
        self.sql("INSERT INTO questions (sort_order, text) VALUES (1, 'Тестовый вопрос')")
        actor = User(id=1234, first_name="Участник", is_bot=False)

        async def flow():
            async with await self.open_pool() as pool:
                repo = QuizRepository(pool)
                await pool.execute("""
                    UPDATE quiz_run_settings
                    SET starts_at=now()+interval '1 hour', ends_at=now()+interval '2 hours'
                """)
                with self.assertRaisesRegex(QuizClosed, "ещё не начался"):
                    await repo.get_or_create_active_attempt(actor)
                await pool.execute("""
                    UPDATE quiz_run_settings SET starts_at=now()-interval '1 hour',
                        ends_at=now()+interval '1 hour', active=FALSE
                """)
                with self.assertRaisesRegex(QuizClosed, "неактивен"):
                    await repo.get_or_create_active_attempt(actor)
                await pool.execute("UPDATE quiz_run_settings SET active=TRUE")
                attempt = await repo.get_or_create_active_attempt(actor)
                await pool.execute("UPDATE quiz_access_settings SET pending_chat_id=-1001")
                policy = await repo.access_policy(actor.id)
                self.assertEqual(policy.chat_id, -1001)
                self.assertFalse(policy.bot_is_admin)
                with self.assertRaises(QuizClosed):
                    await repo.get_or_create_active_attempt(actor)
                with self.assertRaises(QuizClosed):
                    await repo.save_answer(
                        attempt_id=attempt.id, user=actor, question_id=1, option_id=1
                    )
                await pool.execute(
                    "UPDATE quiz_access_settings SET pending_chat_id=NULL, pending_schedule=TRUE"
                )
                with self.assertRaises(QuizClosed):
                    await repo.get_or_create_active_attempt(actor)
                with self.assertRaises(QuizClosed):
                    await repo.save_answer(
                        attempt_id=attempt.id, user=actor, question_id=1, option_id=1
                    )
                await pool.execute("UPDATE quiz_access_settings SET pending_schedule=FALSE")
                await pool.execute("UPDATE quiz_run_settings SET ends_at=clock_timestamp()")
                with self.assertRaisesRegex(QuizClosed, "завершён"):
                    await repo.save_answer(
                        attempt_id=attempt.id, user=actor, question_id=1, option_id=1
                    )

        asyncio.run(flow())
        self.assertEqual(self.sql("SELECT count(*) FROM quiz_attempts"), [(1,)])
        self.assertEqual(self.sql("SELECT count(*) FROM user_answers"), [(0,)])

    def test_random_draw_runs_once_and_uses_threshold_and_period(self):
        self.sql("""
            UPDATE quiz_run_settings SET starts_at=now()-interval '2 hours',
                ends_at=now()-interval '1 hour', automatic_draw=TRUE, min_correct_percent=90,
                winner_count=2, announcement_template='Из {eligible_count}: {winners}';
            INSERT INTO quiz_attempts
                (telegram_user_id, username, started_at, completed_at, total_questions, correct_answers)
            VALUES
                (1,'full',now()-interval '110 minutes',now()-interval '90 minutes',100,100),
                (2,'boundary',now()-interval '110 minutes',now()-interval '90 minutes',100,90),
                (3,'another',now()-interval '110 minutes',now()-interval '90 minutes',100,95),
                (4,'below',now()-interval '110 minutes',now()-interval '90 minutes',100,89),
                (5,'uncompleted',now()-interval '110 minutes',NULL,100,100),
                (6,'outside',now()-interval '3 hours',now()-interval '2 hours 5 minutes',100,100);
            UPDATE quiz_attempts SET first_name='Иван', last_name='Иванов' WHERE username='full';
            UPDATE quiz_attempts SET first_name='Анна' WHERE username='boundary'
        """)

        async def draw():
            async with await self.open_pool() as pool:
                return await asyncio.gather(*(draw_due_winners(pool) for _ in range(4)))

        self.assertEqual(sum(asyncio.run(draw())), 1)
        self.assertEqual(sum(asyncio.run(draw())), 0)
        eligible, selected, announcement = self.sql(
            "SELECT eligible_count, jsonb_array_length(winners), announcement FROM quiz_draw_result"
        )[0]
        self.assertEqual((eligible, selected), (3, 2))
        self.assertEqual(
            sum(f"@{name}" in announcement for name in ("full", "boundary", "another")), 2
        )
        self.assertNotIn("@below", announcement)
        names = ("Иван Иванов @full", "Анна @boundary", "@another")
        self.assertEqual(sum(name in announcement for name in names), 2)
        self.log_in()
        self.assertContains(self.get("/quiz/"), announcement.splitlines()[0])
        self.assertContains(self.get("/quiz/"), "Выбрано: 2")
        self.assertEqual(self.post("/quiz/", {}).status_code, 403)

    def test_closed_paused_quiz_does_not_draw_until_enabled(self):
        self.sql("""
            UPDATE quiz_run_settings SET starts_at=now()-interval '2 hours',
                ends_at=now()-interval '1 hour', automatic_draw=TRUE, active=FALSE
        """)

        async def draw():
            async with await self.open_pool() as pool:
                self.assertFalse(await draw_due_winners(pool))
                await pool.execute("UPDATE quiz_run_settings SET active=TRUE")
                self.assertTrue(await draw_due_winners(pool))

        asyncio.run(draw())
        self.assertEqual(
            self.sql("SELECT eligible_count, winners='[]'::jsonb FROM quiz_draw_result"),
            [(0, True)],
        )

    def test_web_offers_only_channels_with_permission_to_publish(self):
        self.log_in()
        self.sql("""
            INSERT INTO quiz_telegram_chats (chat_id, title, chat_type, bot_status, event_date, update_id, can_post_messages)
            VALUES (-10001, 'Новости квиза', 'channel', 'administrator', now(), 1, TRUE),
                   (-10002, 'Без публикации', 'channel', 'administrator', now(), 2, FALSE),
                   (-10003, 'Обсуждение', 'supergroup', 'administrator', now(), 3, FALSE)
        """)
        url = "/quiz/"
        response = self.get(url)
        self.assertContains(response, "Новости квиза")
        self.assertNotContains(response, "Без публикации")
        self.assertNotContains(response, "Обсуждение")
        data = {
            "revision": response.context["current"]["revision"],
            "active": "on",
            "min_correct_percent": "90",
            "winner_count": "1",
            "announcement_template": "{winners}",
        }
        self.assertContains(
            self.post(url, {**data, "publication_chat_id": "-10002"}), "Выберите корректный вариант"
        )
        self.assertRedirects(
            self.post(url, {**data, "publication_chat_id": "-10001"}),
            url,
            fetch_redirect_response=False,
        )
        self.assertEqual(self.sql("SELECT publication_chat_id FROM quiz_run_settings"), [(-10001,)])

    def create_draw_target(self):
        self.sql("""
            INSERT INTO quiz_telegram_chats (chat_id, title, chat_type, bot_status, event_date, update_id, can_post_messages)
            VALUES (-10001, 'Итоги', 'channel', 'administrator', now(), 1, TRUE),
                   (-10002, 'Доступ', 'channel', 'administrator', now(), 2, FALSE);
            UPDATE quiz_access_settings SET chat_id=-10002;
            UPDATE quiz_run_settings SET starts_at=now()-interval '2 hours',
                ends_at=now()-interval '1 hour', automatic_draw=TRUE, publication_chat_id=-10001;
            INSERT INTO quiz_attempts
                (telegram_user_id, username, started_at, completed_at, total_questions, correct_answers)
            VALUES
                (1, 'winner_test', now()-interval '110 minutes', now()-interval '90 minutes', 100, 100)
        """)

    def test_publishes_once_to_saved_channel_after_rights_are_restored(self):
        self.create_draw_target()
        client = AsyncMock()
        client.send_message.return_value = SimpleNamespace(message_id=44)
        client.get_chat_member.return_value = SimpleNamespace(
            status=ChatMemberStatus.ADMINISTRATOR, can_post_messages=True
        )

        async def flow():
            async with await self.open_pool() as pool:
                self.assertTrue(await draw_due_winners(pool))
                await pool.execute(
                    "UPDATE quiz_telegram_chats SET can_post_messages=FALSE WHERE chat_id=-10001"
                )
                await publish_draw(pool, client)
                client.send_message.assert_not_awaited()
                client.get_chat_member.assert_awaited_once()
                self.assertTrue(
                    await pool.fetchval(
                        "SELECT can_post_messages FROM quiz_telegram_chats WHERE chat_id=-10001"
                    )
                )
                await asyncio.gather(*(publish_draw(pool, client) for _ in range(4)))
                await publish_draw(pool, client)

        asyncio.run(flow())
        client.send_message.assert_awaited_once()
        call = client.send_message.await_args.kwargs
        self.assertEqual(call["chat_id"], -10001)
        self.assertIn("@winner_test", call["text"])
        self.assertIsNone(call["parse_mode"])
        self.assertEqual(
            self.sql("SELECT publication_state, telegram_message_id FROM quiz_draw_result"),
            [("published", 44)],
        )
        self.log_in()
        self.assertContains(self.get("/quiz/"), "Опубликовано")
        self.assertContains(self.get("/quiz/"), "сообщение 44")

    def test_retries_rate_limit_but_not_unknown_delivery(self):
        self.create_draw_target()
        client = AsyncMock()
        method = SendMessage(chat_id=-10001, text="Итог")
        client.send_message.side_effect = [
            TelegramRetryAfter(method=method, message="Retry", retry_after=30),
            TelegramNetworkError(method=method, message="Timeout"),
        ]

        async def flow():
            async with await self.open_pool() as pool:
                self.assertTrue(await draw_due_winners(pool))
                await publish_draw(pool, client)
                self.assertEqual(
                    await pool.fetchval("SELECT publication_state FROM quiz_draw_result"), "pending"
                )
                await publish_draw(pool, client)
                self.assertEqual(client.send_message.await_count, 1)
                await pool.execute(
                    "UPDATE quiz_draw_result SET next_publish_at=now()-interval '1 second'"
                )
                await publish_draw(pool, client)
                await publish_draw(pool, client)

        asyncio.run(flow())
        self.assertEqual(client.send_message.await_count, 2)
        self.assertEqual(
            self.sql("SELECT publication_state, telegram_message_id FROM quiz_draw_result"),
            [("uncertain", None)],
        )

    def test_manually_close_and_queue_existing_draft(self):
        self.log_in()
        old = self.get("/quiz/").context["current"]["revision"]
        self.create_draw_result()
        quiz.reset_results(with_questions=False, expected_draw=quiz.published_draw())
        self.sql("UPDATE quiz_run_settings SET active=TRUE")
        self.sql("""
            INSERT INTO quiz_attempts (telegram_user_id, username, started_at, completed_at,
                                       total_questions, correct_answers)
            VALUES (21, 'manual_winner', NOW()-interval '2 minutes', NOW()-interval '1 minute', 10, 10)
        """)
        for stale in ({}, {"revision": old}):
            self.post("/quiz/close/", stale)
            self.assertEqual(self.sql("SELECT draw_requested FROM quiz_run_settings"), [(False,)])
        revision = self.get("/quiz/").context["current"]["revision"]
        self.assertRedirects(
            self.post("/quiz/close/", {"revision": revision}),
            "/quiz/",
            fetch_redirect_response=False,
        )
        self.assertEqual(
            self.sql("SELECT active, draw_requested FROM quiz_run_settings"), [(False, True)]
        )

        async def flow():
            async with await self.open_pool() as pool:
                self.assertTrue(await draw_due_winners(pool))
                self.assertFalse(await draw_due_winners(pool))

        asyncio.run(flow())
        self.assertEqual(
            self.sql("SELECT publication_state, eligible_count FROM quiz_draw_result"),
            [("draft", 1)],
        )
        self.sql("""
            INSERT INTO quiz_telegram_chats
                (chat_id, title, chat_type, bot_status, event_date, update_id, can_post_messages)
            VALUES (-1001, 'Итоги', 'channel', 'administrator', NOW(), 1, TRUE)
        """)
        drawn_at = self.get("/quiz/").context["publication_drawn_at"]
        self.post("/quiz/publish-draft/", {"channel": "-1002", "drawn_at": drawn_at})
        self.assertEqual(self.sql("SELECT publication_state FROM quiz_draw_result"), [("draft",)])
        self.post("/quiz/publish-draft/", {"channel": "-1001", "drawn_at": drawn_at})
        self.assertEqual(
            self.sql("SELECT publication_state, publication_chat_id FROM quiz_draw_result"),
            [("pending", -1001)],
        )

    def test_publication_actions_are_bound_to_draw_and_only_safe_states_can_change_channel(self):
        self.create_draw_result("failed", None)
        self.log_in()
        old = self.get("/quiz/").context["publication_drawn_at"]
        self.sql("""
            UPDATE quiz_draw_result SET drawn_at=drawn_at+interval '1 second';
            INSERT INTO quiz_telegram_chats
                (chat_id, title, chat_type, bot_status, event_date, update_id, can_post_messages)
            VALUES (-1001, 'Новый канал', 'channel', 'administrator', NOW(), 2, TRUE)
        """)
        page = self.get("/quiz/")
        current = page.context["publication_drawn_at"]
        self.assertContains(page, "Сменить канал и отправить")
        state_query = "SELECT publication_state, publication_chat_id FROM quiz_draw_result"
        for stale in ({}, {"drawn_at": old}):
            self.post("/quiz/retry-publication/", stale)
            self.post("/quiz/publish-draft/", {**stale, "channel": "-1001"})
            self.assertEqual(self.sql(state_query), [("failed", -100123)])
        self.post("/quiz/retry-publication/", {"drawn_at": current})
        self.assertEqual(self.sql(state_query), [("pending", -100123)])
        for state in ("sending", "uncertain"):
            self.sql("UPDATE quiz_draw_result SET publication_state=%s", (state,))
            self.assertNotContains(self.get("/quiz/"), "Сменить канал и отправить")
            self.post("/quiz/publish-draft/", {"drawn_at": current, "channel": "-1001"})
            self.assertEqual(self.sql(state_query), [(state, -100123)])
        for state in ("pending", "failed"):
            self.sql(
                "UPDATE quiz_draw_result SET publication_state=%s, publication_chat_id=-100123",
                (state,),
            )
            self.post("/quiz/publish-draft/", {"drawn_at": current, "channel": "-1001"})
            self.assertEqual(self.sql(state_query), [("pending", -1001)])

    def test_uncertain_delivery_requires_matching_telegram_channel_post(self):
        self.create_draw_result("uncertain", None)
        self.log_in()
        self.post("/quiz/retry-publication/", {})
        self.assertEqual(
            self.sql("SELECT publication_state FROM quiz_draw_result"), [("uncertain",)]
        )

        async def flow():
            async with await self.open_pool() as pool:
                repo = QuizRepository(pool)
                sent_at = datetime.now(UTC)
                post = SimpleNamespace(
                    chat=SimpleNamespace(id=-100124, type=ChatType.CHANNEL),
                    date=sent_at,
                    text="Итог тестового раунда",
                    message_id=4321,
                )
                await confirm_channel_publication(post, repo)
                post.chat.id = -100123
                post.date = sent_at - timedelta(hours=1)
                await confirm_channel_publication(post, repo)
                post.date = sent_at
                post.text = "Другой текст"
                await confirm_channel_publication(post, repo)
                self.assertEqual(
                    await pool.fetchval("SELECT publication_state FROM quiz_draw_result"),
                    "uncertain",
                )
                post.text = "Итог тестового раунда"
                await confirm_channel_publication(post, repo)

        asyncio.run(flow())
        self.assertEqual(
            self.sql("SELECT publication_state, telegram_message_id FROM quiz_draw_result"),
            [("published", 4321)],
        )

    def test_started_round_freezes_rules_but_can_be_paused(self):
        self.log_in()
        self.sql("""
            UPDATE quiz_run_settings SET starts_at='2024-01-01T09:00:30.123456Z', ends_at='2035-01-02T09:00:45Z';
            INSERT INTO quiz_attempts (telegram_user_id,total_questions) VALUES (42,1)
        """)
        self.assertContains(self.get("/quiz/"), 'value="2024-01-01T12:00:30.123"')
        form = {
            "revision": self.get("/quiz/").context["current"]["revision"],
            "starts_at": "2024-01-01T12:00:30.123",
            "ends_at": "2035-01-02T12:00:45",
            "min_correct_percent": 100,
            "winner_count": 1,
            "announcement_template": "Победители квиза:\n{winners}",
            "completion_message": "Пример сообщения",
        }
        self.assertContains(self.post("/quiz/", {**form, "winner_count": 2}), "даты и правила")
        self.assertRedirects(self.post("/quiz/", form), "/quiz/", fetch_redirect_response=False)
        self.assertEqual(
            self.sql("SELECT active, winner_count, completion_message FROM quiz_run_settings"),
            [(False, 1, "Пример сообщения")],
        )
        self.assertEqual(
            self.sql("SELECT starts_at FROM quiz_run_settings"),
            [(datetime(2024, 1, 1, 9, 0, 30, 123456, tzinfo=UTC),)],
        )

    def test_bot_writes_use_current_access_policy(self):
        self.sql("INSERT INTO questions (sort_order, text) VALUES (1, 'Тестовый вопрос')")
        actor = User(id=54, first_name="Тест", is_bot=False)

        async def flow():
            async with await self.open_pool() as pool:
                repo = QuizRepository(pool)
                policy = await repo.access_policy(actor.id)
                attempt = await repo.get_or_create_active_attempt(actor, verified_policy=policy)
                await repo.add_allowed_user(user_id=55)
                with self.assertRaises(AccessPolicyChanged):
                    await repo.get_or_create_active_attempt(actor, verified_policy=policy)
                with self.assertRaises(AccessPolicyChanged):
                    await repo.save_answer(
                        attempt_id=attempt.id, user=actor, option_id=1, verified_policy=policy
                    )
                self.assertEqual(await pool.fetchval("SELECT count(*) FROM user_answers"), 0)

        asyncio.run(flow())

    def test_answer_for_previous_attempt_cannot_change_current_score(self):
        actor = User(id=52, first_name="Тест", is_bot=False)

        async def flow():
            async with await self.open_pool() as pool:
                repo = QuizRepository(pool)
                question = await pool.fetchval(
                    "INSERT INTO questions (sort_order,text) VALUES (1,'Тест') RETURNING id"
                )
                option = await pool.fetchval(
                    "INSERT INTO answer_options (question_id,text,is_correct) VALUES ($1,'Да',true) RETURNING id",
                    question,
                )
                first = await repo.get_or_create_active_attempt(actor)
                await pool.execute("DELETE FROM quiz_attempts WHERE id=$1", first.id)
                second = await repo.get_or_create_active_attempt(actor)
                self.assertNotEqual(first.id, second.id)
                self.assertIsNone(
                    await repo.save_answer(attempt_id=first.id, user=actor, option_id=option)
                )
                self.assertEqual(await pool.fetchval("SELECT count(*) FROM user_answers"), 0)
                saved = await repo.save_answer(attempt_id=second.id, user=actor, option_id=option)
                self.assertTrue(saved.completed)
                self.assertEqual(
                    await pool.fetchval("SELECT correct_answers FROM quiz_attempts"), 1
                )

        asyncio.run(flow())

    def test_long_winner_names_fit_within_the_telegram_message_limit(self):
        winners = [
            {"first_name": "А" * 64, "last_name": "Б" * 64, "username": f"winner{number}"}
            for number in range(100)
        ]
        announcement = format_announcement("Итоги\n{winners}", winners, 100, len(winners))
        self.assertLessEqual(len(announcement.encode("utf-16-le")) // 2, 4096)
        self.assertEqual(len(announcement.splitlines()), 101)
        for winner in winners:
            self.assertIn(f"@{winner['username']}\n", announcement + "\n")

    def test_public_announcement_keeps_unnamed_winner_id_private(self):
        self.create_draw_target()
        self.sql("""
            UPDATE quiz_attempts SET username=NULL, first_name='Анна', last_name='Петрова',
                telegram_user_id=87654321
        """)
        client = AsyncMock()
        client.send_message.return_value = SimpleNamespace(message_id=44)
        client.get_chat_member.return_value = SimpleNamespace(
            status=ChatMemberStatus.ADMINISTRATOR, can_post_messages=True
        )

        async def flow():
            async with await self.open_pool() as pool:
                self.assertTrue(await draw_due_winners(pool))
                await publish_draw(pool, client)

        asyncio.run(flow())
        sent = client.send_message.await_args.kwargs["text"]
        self.assertIn("Анна Петрова (без публичного ника)", sent)
        self.assertNotIn("87654321", sent)
        self.log_in()
        self.assertContains(self.get("/quiz/"), "87654321")
