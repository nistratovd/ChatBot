import asyncio
import json
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path

import asyncpg
from aiogram.types import User

from app.locks import QUIZ_EXCLUSIVE_LOCK, QUIZ_SHARED_LOCK
from app.models import AllowedUser, AnswerOption, Attempt, Question
from app.quiz_access import AccessPolicy
from app.quiz_run import PublicationInProgress, SavedAnswer, require_open_quiz


class QuizRepository:
    """Быстрый асинхронный слой доступа к PostgreSQL."""

    def __init__(self, pool: asyncpg.Pool) -> None:
        self.pool = pool

    async def access_policy(self, user_id: int) -> AccessPolicy:
        row = await self.pool.fetchrow(
            """
            SELECT NOT EXISTS (SELECT 1 FROM quiz_allowed_users)
                       OR EXISTS (SELECT 1 FROM quiz_allowed_users WHERE telegram_user_id=$1),
                   s.chat_id, COALESCE(c.bot_status = 'administrator', FALSE),
                   s.denied_message, s.welcome_message
            FROM quiz_access_settings s
            LEFT JOIN quiz_telegram_chats c ON c.chat_id=s.chat_id
            WHERE s.singleton
            """,
            user_id,
        )
        return AccessPolicy(*row)

    async def record_telegram_chat(
        self,
        *,
        chat_id: int,
        title: str,
        chat_type: str,
        status: str,
        can_post_messages: bool,
        event_date: datetime,
        update_id: int,
    ) -> None:
        await self.pool.execute(
            """
            INSERT INTO quiz_telegram_chats (chat_id, title, chat_type, bot_status, event_date, update_id, can_post_messages)
            VALUES ($1, $2, $3, $4, $5, $6, $7)
            ON CONFLICT (chat_id) DO UPDATE SET title=EXCLUDED.title, chat_type=EXCLUDED.chat_type,
                bot_status=EXCLUDED.bot_status, event_date=EXCLUDED.event_date, update_id=EXCLUDED.update_id,
                can_post_messages=EXCLUDED.can_post_messages
            WHERE (quiz_telegram_chats.event_date, quiz_telegram_chats.update_id)
                < (EXCLUDED.event_date, EXCLUDED.update_id)
            """,
            chat_id,
            title,
            chat_type,
            status,
            event_date,
            update_id,
            can_post_messages,
        )

    async def sync_allowed_user_profile(self, user: User) -> None:
        await self.pool.execute(
            """
            UPDATE quiz_allowed_users
            SET username=$2, first_name=$3, last_name=$4, updated_at=NOW()
            WHERE telegram_user_id=$1
            """,
            user.id,
            user.username,
            user.first_name,
            user.last_name,
        )

    async def add_allowed_user(
        self,
        *,
        user_id: int,
        username: str | None = None,
        first_name: str | None = None,
        last_name: str | None = None,
        note: str | None = None,
    ) -> AllowedUser:
        row = await self.pool.fetchrow(
            """
            INSERT INTO quiz_allowed_users (telegram_user_id, username, first_name, last_name, note)
            VALUES ($1, $2, $3, $4, $5)
            ON CONFLICT (telegram_user_id) DO UPDATE
            SET username=EXCLUDED.username,
                first_name=EXCLUDED.first_name,
                last_name=EXCLUDED.last_name,
                note=EXCLUDED.note,
                updated_at=NOW()
            RETURNING telegram_user_id, username, first_name, last_name, note, created_at, updated_at
            """,
            user_id,
            username,
            first_name,
            last_name,
            note,
        )
        return _allowed_user_from_row(row)

    async def remove_allowed_user(self, user_id: int) -> bool:
        result = await self.pool.execute(
            "DELETE FROM quiz_allowed_users WHERE telegram_user_id=$1",
            user_id,
        )
        return result == "DELETE 1"

    async def list_allowed_users(self) -> list[AllowedUser]:
        rows = await self.pool.fetch(
            """
            SELECT telegram_user_id, username, first_name, last_name, note, created_at, updated_at
            FROM quiz_allowed_users
            ORDER BY created_at ASC, telegram_user_id ASC
            """
        )
        return [_allowed_user_from_row(row) for row in rows]

    async def clear_allowed_users(self) -> int:
        result = await self.pool.execute("DELETE FROM quiz_allowed_users")
        return int(result.split()[-1])

    async def remember_bot_message(
        self,
        *,
        chat_id: int,
        message_id: int,
        user_id: int,
    ) -> None:
        await self.pool.execute(
            """
            INSERT INTO bot_chat_messages (chat_id, message_id, telegram_user_id)
            VALUES ($1, $2, $3)
            ON CONFLICT (chat_id, message_id) DO UPDATE
            SET telegram_user_id=EXCLUDED.telegram_user_id
            """,
            chat_id,
            message_id,
            user_id,
        )

    async def list_bot_messages(self, *, chat_id: int, user_id: int) -> list[int]:
        rows = await self.pool.fetch(
            """
            SELECT message_id
            FROM bot_chat_messages
            WHERE chat_id=$1 AND telegram_user_id=$2
            ORDER BY created_at DESC, message_id DESC
            """,
            chat_id,
            user_id,
        )
        return [row["message_id"] for row in rows]

    async def forget_bot_message(self, *, chat_id: int, message_id: int) -> None:
        await self.pool.execute(
            "DELETE FROM bot_chat_messages WHERE chat_id=$1 AND message_id=$2",
            chat_id,
            message_id,
        )

    async def clear_bot_messages(self, *, chat_id: int, user_id: int) -> None:
        await self.pool.execute(
            "DELETE FROM bot_chat_messages WHERE chat_id=$1 AND telegram_user_id=$2",
            chat_id,
            user_id,
        )

    async def is_user_voting(self, user_id: int) -> bool:
        return await self.pool.fetchval(
            """
            SELECT EXISTS(
                SELECT 1
                FROM quiz_attempts qa
                WHERE qa.telegram_user_id=$1
                  AND qa.completed_at IS NULL
                  AND qa.total_questions > (
                      SELECT COUNT(*)
                      FROM user_answers ua
                      WHERE ua.attempt_id=qa.id
                  )
            )
            """,
            user_id,
        )

    async def get_or_create_active_attempt(self, user: User) -> Attempt | None:
        async with self.pool.acquire() as conn, conn.transaction():
            await conn.execute(QUIZ_SHARED_LOCK)
            await conn.execute("SELECT pg_advisory_xact_lock($1)", user.id)
            started_at = await require_open_quiz(conn)
            if await conn.fetchval(
                "SELECT EXISTS (SELECT 1 FROM quiz_attempts WHERE telegram_user_id=$1 AND completed_at IS NOT NULL)",
                user.id,
            ):
                return None
            row = await conn.fetchrow(
                """
                SELECT id, telegram_user_id, completed_at, total_questions, correct_answers, is_all_correct
                FROM quiz_attempts
                WHERE telegram_user_id=$1 AND completed_at IS NULL
                ORDER BY started_at DESC
                LIMIT 1
                """,
                user.id,
            )
            if row is None:
                total_questions = await _count_active_questions(conn)
                row = await conn.fetchrow(
                    """
                    INSERT INTO quiz_attempts (
                        telegram_user_id, username, first_name, last_name, total_questions, started_at
                    )
                    VALUES ($1, $2, $3, $4, $5, $6)
                    RETURNING id, telegram_user_id, completed_at, total_questions, correct_answers, is_all_correct
                    """,
                    user.id,
                    user.username,
                    user.first_name,
                    user.last_name,
                    total_questions,
                    started_at,
                )
            else:
                row = await _refresh_unanswered_attempt_total(conn, row)
            return _attempt_from_row(row)

    async def get_next_question(self, attempt_id: int) -> Question | None:
        row = await self.pool.fetchrow(
            """
            SELECT q.id, q.sort_order, q.text, q.photo_url, q.photo_file_id, q.display_number
            FROM (
                SELECT
                    active_questions.*,
                    NULLIF(
                        ROW_NUMBER() OVER (ORDER BY active_questions.sort_order ASC, active_questions.id ASC) - 1,
                        0
                    )::int AS display_number
                FROM questions active_questions
                WHERE active_questions.is_active = TRUE
            ) q
            WHERE NOT EXISTS (
                SELECT 1 FROM user_answers ua
                WHERE ua.attempt_id=$1 AND ua.question_id=q.id
            )
            ORDER BY q.sort_order ASC, q.id ASC
            LIMIT 1
            """,
            attempt_id,
        )
        return _question_from_row(row) if row else None

    async def get_options(self, question_id: int) -> list[AnswerOption]:
        rows = await self.pool.fetch(
            """
            SELECT id, question_id, text, is_correct, sort_order
            FROM answer_options
            WHERE question_id=$1
            ORDER BY sort_order ASC, id ASC
            """,
            question_id,
        )
        return [_option_from_row(row) for row in rows]

    async def save_answer(
        self,
        *,
        attempt_id: int,
        user: User,
        question_id: int,
        option_id: int,
    ) -> SavedAnswer | None:
        """Сохраняет ответ и завершает попытку в той же транзакции."""

        async with self.pool.acquire() as conn, conn.transaction():
            await conn.execute(QUIZ_SHARED_LOCK)
            await conn.execute("SELECT pg_advisory_xact_lock($1)", user.id)
            answered_at = await require_open_quiz(conn)
            active_attempt = await conn.fetchval(
                """
                SELECT EXISTS(
                    SELECT 1 FROM quiz_attempts
                    WHERE id=$1 AND telegram_user_id=$2 AND completed_at IS NULL
                )
                """,
                attempt_id,
                user.id,
            )
            if not active_attempt:
                return None

            next_question_id = await conn.fetchval(
                """
                SELECT q.id
                FROM questions q
                WHERE q.is_active = TRUE
                  AND NOT EXISTS (
                      SELECT 1 FROM user_answers ua
                      WHERE ua.attempt_id=$1 AND ua.question_id=q.id
                  )
                ORDER BY q.sort_order ASC
                LIMIT 1
                """,
                attempt_id,
            )
            if next_question_id != question_id:
                return None

            option = await conn.fetchrow(
                """
                SELECT id, is_correct FROM answer_options
                WHERE id=$1 AND question_id=$2
                """,
                option_id,
                question_id,
            )
            if option is None:
                return None

            inserted = await conn.fetchrow(
                """
                INSERT INTO user_answers (
                    attempt_id, telegram_user_id, question_id, option_id, is_correct, answered_at
                )
                VALUES ($1, $2, $3, $4, $5, $6)
                ON CONFLICT (attempt_id, question_id) DO NOTHING
                RETURNING is_correct
                """,
                attempt_id,
                user.id,
                question_id,
                option_id,
                option["is_correct"],
                answered_at,
            )
            if inserted is None:
                return None

            if inserted["is_correct"]:
                await conn.execute(
                    "UPDATE quiz_attempts SET correct_answers = correct_answers + 1 WHERE id=$1",
                    attempt_id,
                )
            completed = await _complete_attempt(conn, attempt_id, user, answered_at)
            return SavedAnswer(bool(inserted["is_correct"]), completed)


async def _complete_attempt(conn, attempt_id: int, user: User, answered_at: datetime) -> bool:
    stats = await conn.fetchrow(
        """
        SELECT
            qa.total_questions,
            qa.correct_answers,
            COUNT(ua.id)::int AS answered_count
        FROM quiz_attempts qa
        LEFT JOIN user_answers ua ON ua.attempt_id = qa.id
        WHERE qa.id=$1 AND qa.telegram_user_id=$2 AND qa.completed_at IS NULL
        GROUP BY qa.id
        """,
        attempt_id,
        user.id,
    )
    if stats is None or stats["answered_count"] < stats["total_questions"]:
        return False

    is_all_correct = stats["total_questions"] > 0 and (
        stats["correct_answers"] == stats["total_questions"]
    )
    await conn.execute(
        """
        UPDATE quiz_attempts
        SET completed_at=$3, is_all_correct=$2, username=$4
        WHERE id=$1 AND completed_at IS NULL
        """,
        attempt_id,
        is_all_correct,
        answered_at,
        user.username,
    )
    if is_all_correct:
        await conn.execute(
            """
            INSERT INTO successful_users (
                telegram_user_id, attempt_id, username, first_name, last_name, completed_at
            )
            VALUES ($1, $2, $3, $4, $5, $6)
            ON CONFLICT (telegram_user_id) DO NOTHING
            """,
            user.id,
            attempt_id,
            user.username,
            user.first_name,
            user.last_name,
            answered_at,
        )
    return True


async def _count_active_questions(conn: asyncpg.Connection) -> int:
    return await conn.fetchval("SELECT COUNT(*) FROM questions WHERE is_active = TRUE")


async def _refresh_unanswered_attempt_total(
    conn: asyncpg.Connection,
    row: asyncpg.Record,
) -> asyncpg.Record:
    answered_count = await conn.fetchval(
        "SELECT COUNT(*) FROM user_answers WHERE attempt_id=$1",
        row["id"],
    )
    if answered_count:
        return row

    total_questions = await _count_active_questions(conn)
    if total_questions == row["total_questions"]:
        return row

    refreshed = await conn.fetchrow(
        """
        UPDATE quiz_attempts
        SET total_questions=$2
        WHERE id=$1 AND completed_at IS NULL
        RETURNING id, telegram_user_id, completed_at, total_questions, correct_answers, is_all_correct
        """,
        row["id"],
        total_questions,
    )
    return refreshed or row


async def apply_schema(pool: asyncpg.Pool, sql_path: Path | None = None) -> None:
    paths = (
        (sql_path,)
        if sql_path
        else (
            Path("app/sql/001_init.sql"),
            Path("app/sql/002_telegram_access.sql"),
            Path("app/sql/003_quiz_schedule.sql"),
            Path("app/sql/004_draw_publication.sql"),
        )
    )
    async with pool.acquire() as conn, conn.transaction():
        for path in paths:
            schema_sql = await asyncio.to_thread(path.read_text, encoding="utf-8")
            await conn.execute(schema_sql)


async def reset_database(pool: asyncpg.Pool, *, include_questions: bool = False) -> None:
    """Очищает пользовательские данные, а при include_questions=True — всю схему квиза."""

    if include_questions:
        truncate_sql = """
        TRUNCATE TABLE
            bot_chat_messages,
            successful_users,
            user_answers,
            quiz_attempts,
            answer_options,
            questions
        RESTART IDENTITY CASCADE
        """
    else:
        truncate_sql = """
        TRUNCATE TABLE
            bot_chat_messages,
            successful_users,
            user_answers,
            quiz_attempts
        RESTART IDENTITY CASCADE
        """

    async with pool.acquire() as conn, conn.transaction():
        await conn.execute(QUIZ_EXCLUSIVE_LOCK)
        if await conn.fetchval(
            "SELECT EXISTS (SELECT 1 FROM quiz_draw_result WHERE publication_state='sending')"
        ):
            raise PublicationInProgress
        await conn.execute(truncate_sql)
        await conn.execute("DELETE FROM quiz_draw_result")
        await conn.execute("UPDATE quiz_run_settings SET active=FALSE WHERE ends_at IS NOT NULL")


async def seed_questions(pool: asyncpg.Pool, json_path: Path) -> None:
    questions_json = await asyncio.to_thread(json_path.read_text, encoding="utf-8")
    questions = json.loads(questions_json)
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute(QUIZ_EXCLUSIVE_LOCK)
        for question in questions:
            question_id = await conn.fetchval(
                """
                INSERT INTO questions (sort_order, text, photo_url, photo_file_id)
                VALUES ($1, $2, $3, $4)
                ON CONFLICT (sort_order) DO UPDATE
                SET text=EXCLUDED.text,
                    photo_url=EXCLUDED.photo_url,
                    photo_file_id=EXCLUDED.photo_file_id,
                    is_active=TRUE
                RETURNING id
                """,
                question["sort_order"],
                question["text"],
                question.get("photo_url"),
                question.get("photo_file_id"),
            )
            await conn.execute("DELETE FROM answer_options WHERE question_id=$1", question_id)
            await _insert_options(conn, question_id, question["options"])

        await _refresh_empty_active_attempts_total(conn)


async def _refresh_empty_active_attempts_total(conn: asyncpg.Connection) -> None:
    total_questions = await _count_active_questions(conn)
    await conn.execute(
        """
        UPDATE quiz_attempts
        SET total_questions=$1
        WHERE completed_at IS NULL
          AND NOT EXISTS (
              SELECT 1 FROM user_answers ua
              WHERE ua.attempt_id=quiz_attempts.id
          )
        """,
        total_questions,
    )


async def _insert_options(
    conn: asyncpg.Connection,
    question_id: int,
    options: Iterable[dict[str, object]],
) -> None:
    await conn.executemany(
        """
        INSERT INTO answer_options (question_id, text, is_correct, sort_order)
        VALUES ($1, $2, $3, $4)
        """,
        [
            (question_id, option["text"], option["is_correct"], option.get("sort_order", index))
            for index, option in enumerate(options, start=1)
        ],
    )


def _question_from_row(row: asyncpg.Record) -> Question:
    return Question(
        id=row["id"],
        sort_order=row["sort_order"],
        text=row["text"],
        photo_url=row["photo_url"],
        photo_file_id=row["photo_file_id"],
        display_number=row["display_number"],
    )


def _option_from_row(row: asyncpg.Record) -> AnswerOption:
    return AnswerOption(
        id=row["id"],
        question_id=row["question_id"],
        text=row["text"],
        is_correct=row["is_correct"],
        sort_order=row["sort_order"],
    )


def _allowed_user_from_row(row: asyncpg.Record) -> AllowedUser:
    return AllowedUser(
        telegram_user_id=row["telegram_user_id"],
        username=row["username"],
        first_name=row["first_name"],
        last_name=row["last_name"],
        note=row["note"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _attempt_from_row(row: asyncpg.Record) -> Attempt:
    return Attempt(
        id=row["id"],
        telegram_user_id=row["telegram_user_id"],
        completed_at=row["completed_at"],
        total_questions=row["total_questions"],
        correct_answers=row["correct_answers"],
        is_all_correct=row["is_all_correct"],
    )
