"""Publish a calculated draw to its recorded Telegram channel."""

import logging

import asyncpg
from aiogram import Bot
from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramUnauthorizedError,
)
from aiogram.types import LinkPreviewOptions, Message, MessageOriginChannel

from app.locks import QUIZ_EXCLUSIVE_LOCK, QUIZ_TRY_EXCLUSIVE_LOCK

logger = logging.getLogger(__name__)

CLAIM_PUBLICATION = """
    UPDATE quiz_draw_result r SET publication_state='sending', publication_claim=gen_random_uuid(),
        publication_started_at=clock_timestamp(), next_publish_at=NULL
    FROM quiz_telegram_chats c
    WHERE r.publication_state='pending'
      AND (r.next_publish_at IS NULL OR r.next_publish_at <= clock_timestamp())
      AND c.chat_id=r.publication_chat_id AND c.can_post_messages
    RETURNING r.publication_claim, r.publication_chat_id, r.announcement
"""


async def refresh_channel_rights(pool: asyncpg.Pool, bot: Bot) -> None:
    # Claim a refresh only when a pending delivery waits for a permission update.
    target = await pool.fetchrow("""
        UPDATE quiz_draw_result r SET rights_checked_at=clock_timestamp()
        FROM quiz_telegram_chats c
        WHERE r.publication_state='pending' AND r.publication_chat_id=c.chat_id AND NOT c.can_post_messages
          AND (r.rights_checked_at IS NULL OR r.rights_checked_at < clock_timestamp() - interval '1 minute')
        RETURNING c.chat_id, c.event_date, c.update_id
    """)
    if target is None:
        return
    chat_id, event_date, update_id = target
    try:
        member = await bot.get_chat_member(chat_id=chat_id, user_id=bot.id, request_timeout=8)
    except (TelegramAPIError, OSError, TimeoutError):
        return
    if member.status == ChatMemberStatus.CREATOR or (
        member.status == ChatMemberStatus.ADMINISTRATOR and bool(member.can_post_messages)
    ):
        async with pool.acquire() as conn, conn.transaction():
            await conn.execute(QUIZ_EXCLUSIVE_LOCK)
            await conn.execute(
                """
                UPDATE quiz_telegram_chats SET bot_status='administrator', can_post_messages=TRUE
                WHERE chat_id=$1 AND event_date=$2 AND update_id=$3 AND chat_type='channel'
            """,
                chat_id,
                event_date,
                update_id,
            )


async def confirm_channel_publication(message: Message, repo) -> None:
    if not message.text:
        return
    if message.chat.type == ChatType.CHANNEL:
        chat_id, message_id, sent_at = message.chat.id, message.message_id, message.date
    elif message.chat.type == ChatType.PRIVATE and isinstance(
        message.forward_origin, MessageOriginChannel
    ):
        origin = message.forward_origin
        chat_id, message_id, sent_at = origin.chat.id, origin.message_id, origin.date
    else:
        return
    await repo.pool.execute(
        """
        UPDATE quiz_draw_result SET publication_state='published', telegram_message_id=$2,
            publication_claim=NULL, next_publish_at=NULL
        WHERE publication_chat_id=$1 AND publication_state IN ('sending', 'failed', 'uncertain')
          AND announcement=$3 AND date_trunc('second', drawn_at) <= $4
    """,
        chat_id,
        message_id,
        message.text,
        sent_at,
    )


async def claim_publication(pool: asyncpg.Pool):
    # If a process stopped during send, Telegram may already have accepted the message.
    await pool.execute("""
        UPDATE quiz_draw_result SET publication_state='uncertain', publication_claim=NULL
        WHERE publication_state='sending'
          AND publication_started_at < clock_timestamp() - interval '2 minutes'
    """)
    if not await pool.fetchval("""
        SELECT EXISTS (
            SELECT 1 FROM quiz_draw_result r
            JOIN quiz_telegram_chats c ON c.chat_id=r.publication_chat_id
            WHERE r.publication_state='pending' AND c.can_post_messages
              AND (r.next_publish_at IS NULL OR r.next_publish_at <= clock_timestamp())
        )
    """):
        return None
    async with pool.acquire() as conn, conn.transaction():
        if not await conn.fetchval(QUIZ_TRY_EXCLUSIVE_LOCK):
            return None
        return await conn.fetchrow(CLAIM_PUBLICATION)


async def publish_draw(pool: asyncpg.Pool, bot: Bot) -> None:
    publication = await claim_publication(pool)
    if publication is None:
        await refresh_channel_rights(pool, bot)
        return

    claim, chat_id, announcement = publication
    retry_after = None
    message_id = None
    try:
        sent = await bot.send_message(
            chat_id=chat_id,
            text=announcement,
            parse_mode=None,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
            request_timeout=15,
        )
        state, message_id = "published", sent.message_id
    except TelegramRetryAfter as exc:
        state, retry_after = "pending", max(1, exc.retry_after)
    except (
        TelegramBadRequest,
        TelegramForbiddenError,
        TelegramNotFound,
        TelegramUnauthorizedError,
    ):
        state = "failed"
    except (TelegramAPIError, OSError, TimeoutError):
        state = "uncertain"

    await pool.execute(
        """
        UPDATE quiz_draw_result
        SET publication_state=$2, publication_claim=NULL, telegram_message_id=$3,
            next_publish_at=clock_timestamp() + make_interval(secs => $4::double precision)
        WHERE publication_state='sending' AND publication_claim=$1
        """,
        claim,
        state,
        message_id,
        retry_after,
    )
    if state in {"failed", "uncertain"}:
        logger.warning("Quiz draw Telegram publication: %s", state)
