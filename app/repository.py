import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

import asyncpg
from aiogram.types import User

from app.locks import QUIZ_EXCLUSIVE_LOCK, QUIZ_SHARED_LOCK
from app.models import AllowedUser, AnswerOption, Attempt, Question
from app.quiz_access import AccessPolicy, AccessPolicyChanged
from app.quiz_run import QuizClosed, SavedAnswer, require_open_quiz


class QuizRepository:
    """Быстрый асинхронный слой доступа к PostgreSQL."""

    def __init__(self, pool: asyncpg.Pool) -> None:
        self.pool = pool

    async def completion_message(self, *, attempt_id: int, user_id: int | None) -> str:
        text, correct, incorrect = await self.pool.fetchrow(
            """
            SELECT s.completion_message, score.correct, score.incorrect
            FROM quiz_run_settings s
            LEFT JOIN quiz_attempts a
                ON s.show_participant_statistics AND a.id=$1 AND a.telegram_user_id=$2
                AND a.completed_at IS NOT NULL AND a.total_questions > 0
            LEFT JOIN LATERAL (
                SELECT count(*) FILTER (WHERE is_correct) AS correct,
                       count(*) FILTER (WHERE NOT is_correct) AS incorrect
                FROM user_answers
                WHERE attempt_id=a.id AND telegram_user_id=a.telegram_user_id
            ) score ON a.id IS NOT NULL
            WHERE s.singleton
            """,
            attempt_id,
            user_id,
        )
        if correct is None:
            return text
        return f"{text}\n\nТвой результат:\nПравильных ответов: {correct}\nНеправильных ответов: {incorrect}"

    async def access_policy(self, user_id: int, *, connection=None) -> AccessPolicy:
        reader = self.pool if connection is None else connection
        row = await reader.fetchrow(
            """
            SELECT NOT EXISTS (SELECT 1 FROM quiz_allowed_users)
                       OR EXISTS (SELECT 1 FROM quiz_allowed_users WHERE telegram_user_id=$1),
                   COALESCE(s.pending_chat_id, s.chat_id),
                   s.pending_chat_id IS NULL AND COALESCE(c.bot_status = 'administrator', FALSE),
                   s.denied_message, s.welcome_message
            FROM quiz_access_settings s
            LEFT JOIN quiz_telegram_chats c ON c.chat_id=s.chat_id
            WHERE s.singleton
            """,
            user_id,
        )
        return AccessPolicy(*row)

    async def require_current_access(self, conn, user_id: int, expected: AccessPolicy | None):
        if expected is not None and await self.access_policy(user_id, connection=conn) != expected:
            raise AccessPolicyChanged

    @asynccontextmanager
    async def access_write(self):
        async with self.pool.acquire() as conn, conn.transaction():
            await conn.execute(QUIZ_EXCLUSIVE_LOCK)
            yield conn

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
        async with self.access_write() as conn:
            await conn.execute(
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
        async with self.access_write() as conn:
            row = await conn.fetchrow(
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
        async with self.access_write() as conn:
            result = await conn.execute(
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
        async with self.access_write() as conn:
            result = await conn.execute("DELETE FROM quiz_allowed_users")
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

    async def get_or_create_active_attempt(
        self, user: User, *, verified_policy: AccessPolicy | None = None
    ) -> Attempt | None:
        async with self.pool.acquire() as conn, conn.transaction():
            await conn.execute(QUIZ_SHARED_LOCK)
            await conn.execute("SELECT pg_advisory_xact_lock($1)", user.id)
            started_at = await require_open_quiz(conn)
            await self.require_current_access(conn, user.id, verified_policy)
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
                if not total_questions:
                    raise QuizClosed("Нет активного квиза.")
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
                row = await _refresh_unanswered_attempt_total(conn, row, started_at)
            return _attempt_from_row(row)

    async def get_next_question(self, attempt_id: int) -> Question | None:
        row = await self.pool.fetchrow(
            """
            SELECT q.id, q.sort_order, q.text, q.photo_url, q.photo_file_id, q.display_number,
                   q.media_format, q.media_data
            FROM (
                SELECT
                    active_questions.id, active_questions.sort_order, active_questions.text,
                    active_questions.photo_url, active_questions.photo_file_id,
                    active_questions.media_format, active_questions.media_data,
                    ROW_NUMBER() OVER (ORDER BY active_questions.sort_order, active_questions.id)::int
                        AS display_number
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
        option_id: int,
        question_id: int | None = None,
        verified_policy: AccessPolicy | None = None,
    ) -> SavedAnswer | None:
        """Сохраняет ответ и завершает попытку в той же транзакции."""

        async with self.pool.acquire() as conn, conn.transaction():
            await conn.execute(QUIZ_SHARED_LOCK)
            await conn.execute("SELECT pg_advisory_xact_lock($1)", user.id)
            answered_at = await require_open_quiz(conn)
            await self.require_current_access(conn, user.id, verified_policy)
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
            if next_question_id is None or (
                question_id is not None and question_id != next_question_id
            ):
                return None
            question_id = next_question_id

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
        SET completed_at=$3, is_all_correct=$2, username=$4, first_name=$5, last_name=$6
        WHERE id=$1 AND completed_at IS NULL
        """,
        attempt_id,
        is_all_correct,
        answered_at,
        user.username,
        user.first_name,
        user.last_name,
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
    started_at: datetime,
) -> asyncpg.Record:
    answered_count = await conn.fetchval(
        "SELECT COUNT(*) FROM user_answers WHERE attempt_id=$1",
        row["id"],
    )
    if answered_count:
        return row

    total_questions = await _count_active_questions(conn)
    if not total_questions:
        raise QuizClosed("Нет активного квиза.")
    if total_questions == row["total_questions"]:
        return row

    refreshed = await conn.fetchrow(
        """
        UPDATE quiz_attempts
        SET total_questions=$2, started_at=CASE WHEN total_questions=0 THEN $3 ELSE started_at END
        WHERE id=$1 AND completed_at IS NULL
        RETURNING id, telegram_user_id, completed_at, total_questions, correct_answers, is_all_correct
        """,
        row["id"],
        total_questions,
        started_at,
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
            Path("app/sql/005_round_archive.sql"),
            Path("app/sql/006_question_media.sql"),
            Path("app/sql/007_participant_statistics.sql"),
        )
    )
    async with pool.acquire() as conn, conn.transaction():
        for path in paths:
            schema_sql = await asyncio.to_thread(path.read_text, encoding="utf-8")
            await conn.execute(schema_sql)


def _question_from_row(row: asyncpg.Record) -> Question:
    return Question(
        id=row["id"],
        sort_order=row["sort_order"],
        text=row["text"],
        photo_url=row["photo_url"],
        photo_file_id=row["photo_file_id"],
        media_format=row["media_format"],
        media_data=row["media_data"],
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
