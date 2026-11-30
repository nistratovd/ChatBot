import asyncio
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.methods import GetChatMember

from app.bot import process_answer, router, start_quiz
from app.quiz_access import MEMBERSHIP_UNAVAILABLE, AccessPolicy
from app.telegram_access import denial_reason, is_member, record_bot_membership


class TelegramAccessTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.policy = AccessPolicy(
            True, -1001234, True, "Нужно вступить <сюда>", "Привет <участник>"
        )
        self.repo = AsyncMock()
        self.repo.access_policy.return_value = self.policy
        self.bot = AsyncMock()
        self.bot.get_chat_member.return_value = SimpleNamespace(status=ChatMemberStatus.MEMBER)

    def test_telegram_statuses_and_polling_subscription(self):
        self.assertIn("my_chat_member", router.resolve_used_update_types())
        for status in ("creator", "administrator", "member"):
            self.assertTrue(is_member(SimpleNamespace(status=status)))
        for status in ("left", "kicked"):
            self.assertFalse(is_member(SimpleNamespace(status=status)))
        self.assertTrue(is_member(SimpleNamespace(status="restricted", is_member=True)))
        self.assertFalse(is_member(SimpleNamespace(status="restricted", is_member=False)))

    async def test_existing_allowlist_still_applies(self):
        policy = AccessPolicy(False, self.policy.chat_id, True, "Закрыто", "")
        self.assertEqual(await denial_reason(self.bot, self.repo, 17, policy), "Закрыто")
        self.bot.get_chat_member.assert_not_awaited()

    async def test_nonmember_and_telegram_errors_are_distinguished(self):
        method = GetChatMember(chat_id=self.policy.chat_id, user_id=17)
        self.bot.get_chat_member.side_effect = TelegramBadRequest(
            method, "Bad Request: user not found"
        )
        self.assertEqual(
            await denial_reason(self.bot, self.repo, 17, self.policy), self.policy.denied_message
        )
        self.bot.get_chat_member.side_effect = TelegramNetworkError(method, "Timeout")
        self.assertEqual(
            await denial_reason(self.bot, self.repo, 17, self.policy), MEMBERSHIP_UNAVAILABLE
        )

    async def test_demotion_and_policy_change_fail_closed(self):
        lost_rights = AccessPolicy(True, self.policy.chat_id, False, "", "")
        self.assertEqual(
            await denial_reason(self.bot, self.repo, 17, lost_rights), MEMBERSHIP_UNAVAILABLE
        )
        self.bot.get_chat_member.assert_not_awaited()
        self.repo.access_policy.return_value = lost_rights
        self.assertEqual(
            await denial_reason(self.bot, self.repo, 17, self.policy), MEMBERSHIP_UNAVAILABLE
        )

    def message(self):
        message = AsyncMock()
        message.bot = self.bot
        message.chat = SimpleNamespace(id=17, type=ChatType.PRIVATE)
        message.from_user = SimpleNamespace(id=17)
        message.answer.return_value = SimpleNamespace(chat=message.chat, message_id=2)
        return message

    async def test_start_denies_outside_member_without_creating_attempt(self):
        self.repo.list_bot_messages.return_value = []
        self.bot.get_chat_member.return_value = SimpleNamespace(status=ChatMemberStatus.LEFT)
        message = self.message()
        await start_quiz(message, self.repo)
        self.assertEqual(message.answer.await_args.args[0], "Нужно вступить &lt;сюда&gt;")
        self.repo.get_or_create_active_attempt.assert_not_awaited()

    async def test_welcome_is_escaped_and_sent_after_access(self):
        self.repo.list_bot_messages.return_value = []
        self.repo.get_or_create_active_attempt.return_value = SimpleNamespace(
            id=1, total_questions=1
        )
        message = self.message()
        with (
            patch("app.bot.hide_restart_keyboard_for_active_quiz", new_callable=AsyncMock),
            patch("app.bot.send_next_question", new_callable=AsyncMock),
        ):
            await start_quiz(message, self.repo)
        self.assertEqual(message.answer.await_args_list[0].args[0], "Привет &lt;участник&gt;")
        self.bot.get_chat_member.assert_awaited_once_with(
            chat_id=self.policy.chat_id, user_id=17, request_timeout=8
        )

    async def test_concurrent_checks_share_only_in_flight_api_requests(self):
        async def telegram(**kwargs):
            await asyncio.sleep(0)
            return SimpleNamespace(status=ChatMemberStatus.MEMBER)

        self.bot.get_chat_member.side_effect = telegram
        results = await asyncio.gather(
            *(denial_reason(self.bot, self.repo, 17, self.policy) for _ in range(100))
        )
        self.assertEqual(results, [None] * 100)
        self.bot.get_chat_member.assert_awaited_once()
        self.assertIsNone(await denial_reason(self.bot, self.repo, 17, self.policy))
        self.assertEqual(self.bot.get_chat_member.await_count, 2)

    async def test_answer_cannot_bypass_a_failed_membership_check(self):
        self.bot.get_chat_member.return_value = SimpleNamespace(status=ChatMemberStatus.KICKED)
        callback = AsyncMock()
        callback.bot = self.bot
        callback.from_user = SimpleNamespace(id=17)
        callback.message = self.message()
        callback.data = "answer:v2:1:1"
        await process_answer(callback, self.repo)
        self.repo.save_answer.assert_not_awaited()
        self.assertEqual(callback.message.answer.await_args.args[0], "Нужно вступить &lt;сюда&gt;")

    async def test_only_channels_with_publishing_permission_are_recorded_as_publishable(self):
        event = SimpleNamespace(update_id=1)
        update = SimpleNamespace(
            chat=SimpleNamespace(type=ChatType.CHANNEL, id=-10001, title="Итоги"),
            new_chat_member=SimpleNamespace(
                status=ChatMemberStatus.ADMINISTRATOR, can_post_messages=True
            ),
            date=None,
        )
        await record_bot_membership(update, event, self.repo)
        self.assertTrue(self.repo.record_telegram_chat.await_args.kwargs["can_post_messages"])
        update.new_chat_member.can_post_messages = False
        await record_bot_membership(update, event, self.repo)
        self.assertFalse(self.repo.record_telegram_chat.await_args.kwargs["can_post_messages"])
        update.chat.type = ChatType.SUPERGROUP
        update.new_chat_member.can_post_messages = True
        await record_bot_membership(update, event, self.repo)
        self.assertFalse(self.repo.record_telegram_chat.await_args.kwargs["can_post_messages"])
