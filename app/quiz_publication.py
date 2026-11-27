"""Publish a calculated draw to its recorded Telegram channel."""

import logging

import asyncpg
from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramUnauthorizedError,
)
from aiogram.types import LinkPreviewOptions

from app.locks import QUIZ_TRY_EXCLUSIVE_LOCK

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
