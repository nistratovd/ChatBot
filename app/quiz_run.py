import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import datetime

import asyncpg
from aiogram import Bot

from app.locks import QUIZ_TRY_EXCLUSIVE_LOCK
from app.quiz_announcement import format_announcement
from app.quiz_publication import publish_draw

logger = logging.getLogger(__name__)

WINDOW_SQL = """
    SELECT active AND (SELECT pending_chat_id IS NULL AND NOT pending_schedule FROM quiz_access_settings WHERE singleton)
           AND NOT EXISTS (SELECT 1 FROM quiz_draw_result) AS active,
           starts_at, ends_at, clock_timestamp() AS checked_at
    FROM quiz_run_settings WHERE singleton
"""
DRAW_DUE = """
    SELECT starts_at, ends_at, min_correct_percent, winner_count, announcement_template, publication_chat_id
    FROM quiz_run_settings
    WHERE singleton AND NOT (SELECT pending_schedule FROM quiz_access_settings WHERE singleton)
      AND (draw_requested OR (active AND automatic_draw AND ends_at <= clock_timestamp()))
      AND NOT EXISTS (SELECT 1 FROM quiz_draw_result)
"""


@dataclass(frozen=True, slots=True)
class SavedAnswer:
    is_correct: bool
    completed: bool


class QuizClosed(Exception):
    pass


async def require_open_quiz(conn) -> datetime:
    window = await conn.fetchrow(WINDOW_SQL)
    now = window["checked_at"]
    if not window["active"]:
        raise QuizClosed("Квиз сейчас неактивен.")
    if window["starts_at"] is not None and now < window["starts_at"]:
        raise QuizClosed("Квиз ещё не начался.")
    if window["ends_at"] is not None and now >= window["ends_at"]:
        raise QuizClosed("Квиз завершён. Спасибо за интерес!")
    return now


async def draw_due_winners(pool: asyncpg.Pool) -> bool:
    if not await pool.fetchrow(DRAW_DUE):
        return False
    async with pool.acquire() as conn, conn.transaction():
        if not await conn.fetchval(QUIZ_TRY_EXCLUSIVE_LOCK):
            return False
        draw = await conn.fetchrow(DRAW_DUE)
        if draw is None:
            return False
        starts_at, ends_at, threshold, limit, template, publication_chat_id = draw
        rows = await conn.fetch(
            """
            SELECT telegram_user_id, username, first_name, last_name, correct_answers, total_questions,
                   count(*) OVER () AS eligible_count
            FROM (
                SELECT DISTINCT ON (telegram_user_id)
                       telegram_user_id, username, first_name, last_name, correct_answers, total_questions
                FROM quiz_attempts
                WHERE started_at >= $1 AND completed_at >= $1 AND completed_at < $2
                  AND total_questions > 0
                  AND correct_answers::bigint * 100 >= total_questions::bigint * $3
                ORDER BY telegram_user_id, completed_at DESC, id DESC
            ) eligible
            ORDER BY gen_random_uuid()
            LIMIT $4
            """,
            starts_at,
            ends_at,
            threshold,
            limit,
        )
        eligible = rows[0]["eligible_count"] if rows else 0
        winners = [
            {
                key: row[key]
                for key in (
                    "telegram_user_id",
                    "username",
                    "first_name",
                    "last_name",
                    "correct_answers",
                    "total_questions",
                )
            }
            for row in rows
        ]
        announcement = format_announcement(template, winners, threshold, eligible)
        await conn.execute(
            """
            INSERT INTO quiz_draw_result (starts_at, ends_at, min_correct_percent,
                                          requested_count, eligible_count, winners, announcement,
                                          publication_chat_id, publication_state)
            VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7, $8, $9)
            """,
            starts_at,
            ends_at,
            threshold,
            limit,
            eligible,
            json.dumps(winners),
            announcement,
            publication_chat_id,
            "pending" if publication_chat_id is not None else "draft",
        )
        return True


async def run_automatic_draws(pool: asyncpg.Pool, bot: Bot) -> None:
    while True:
        try:
            if await draw_due_winners(pool):
                logger.info("Quiz draw result generated")
            await publish_draw(pool, bot)
        except (asyncpg.PostgresError, OSError, TimeoutError, ValueError) as exc:
            logger.warning("Quiz draw worker will retry (%s)", type(exc).__name__)
        await asyncio.sleep(15)
