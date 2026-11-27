import asyncio
import logging

from aiogram import Bot
from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import ChatMember, ChatMemberUpdated, Update

from app.quiz_access import (
    DEFAULT_DENIED_MESSAGE,
    DEFAULT_MEMBERSHIP_MESSAGE,
    MEMBERSHIP_UNAVAILABLE,
    AccessPolicy,
)
from app.repository import QuizRepository

MEMBERS = {ChatMemberStatus.CREATOR, ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.MEMBER}
QUIZ_CHAT_TYPES = {ChatType.CHANNEL, ChatType.GROUP, ChatType.SUPERGROUP}
logger = logging.getLogger(__name__)
_membership_checks: dict[tuple[Bot, int, int], asyncio.Task] = {}


def is_member(member: ChatMember) -> bool:
    return member.status in MEMBERS or (
        member.status == ChatMemberStatus.RESTRICTED and getattr(member, "is_member", False)
    )


async def record_bot_membership(
    update: ChatMemberUpdated, event_update: Update, repo: QuizRepository
) -> None:
    if update.chat.type not in QUIZ_CHAT_TYPES:
        return
    member = update.new_chat_member
    if member.status in {ChatMemberStatus.CREATOR, ChatMemberStatus.ADMINISTRATOR}:
        status = "administrator"
    else:
        status = "member" if is_member(member) else "removed"
    await repo.record_telegram_chat(
        chat_id=update.chat.id,
        title=update.chat.title or str(update.chat.id),
        chat_type=update.chat.type,
        status=status,
        can_post_messages=update.chat.type == ChatType.CHANNEL
        and (
            member.status == ChatMemberStatus.CREATOR
            or (member.status == ChatMemberStatus.ADMINISTRATOR and bool(member.can_post_messages))
        ),
        event_date=update.date,
        update_id=event_update.update_id,
    )


async def shared_membership_check(bot: Bot, chat_id: int, user_id: int):
    key = (bot, chat_id, user_id)
    task = _membership_checks.get(key)
    if task is None:
        task = asyncio.create_task(
            bot.get_chat_member(chat_id=chat_id, user_id=user_id, request_timeout=8)
        )
        _membership_checks[key] = task

        def finished(completed):
            _membership_checks.pop(key, None)
            if not completed.cancelled():
                completed.exception()

        task.add_done_callback(finished)
    return await asyncio.shield(task)


async def denial_reason(
    bot: Bot, repo: QuizRepository, user_id: int, policy: AccessPolicy
) -> str | None:
    if not policy.allowed_by_list:
        return policy.denied_message or DEFAULT_DENIED_MESSAGE
    if policy.chat_id is None:
        return None
    if not policy.bot_is_admin:
        return MEMBERSHIP_UNAVAILABLE
    try:
        member = await shared_membership_check(bot, policy.chat_id, user_id)
        present = is_member(member)
    except TelegramBadRequest as exc:
        if exc.message.removeprefix("Bad Request: ").casefold() not in {
            "user not found",
            "member not found",
        }:
            logger.warning("Telegram membership check rejected by API")
            return MEMBERSHIP_UNAVAILABLE
        present = False
    except (TelegramAPIError, OSError, TimeoutError):
        logger.warning("Telegram membership check is temporarily unavailable")
        return MEMBERSHIP_UNAVAILABLE

    if not present:
        return policy.denied_message or DEFAULT_MEMBERSHIP_MESSAGE
    if await repo.access_policy(user_id) != policy:
        # A target/admin change while the Telegram request was in flight invalidates its result.
        return MEMBERSHIP_UNAVAILABLE
    return None
