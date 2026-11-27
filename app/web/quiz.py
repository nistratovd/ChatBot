from contextlib import contextmanager

from django.db import connections, transaction

from app.locks import QUIZ_TRY_EXCLUSIVE_LOCK

PAGE_SIZE = 25

REPORTS = {
    "attempts": ("Попытки", ("ID Telegram", "Статус", "Ответы", "Правильные", "Начало")),
    "answers": ("Ответы", ("ID Telegram", "Вопрос", "Ответ", "Верно", "Дата")),
    "winners": ("Без ошибок", ("ID Telegram", "Дата завершения")),
}
REPORT_QUERIES = {
    "attempts": """
        SELECT a.telegram_user_id,
               CASE WHEN a.completed_at IS NULL THEN 'В процессе' ELSE 'Завершена' END,
               (SELECT count(*) FROM user_answers WHERE attempt_id=a.id)::text
                   || ' / ' || a.total_questions::text,
               a.correct_answers, a.started_at
        FROM quiz_attempts a ORDER BY a.started_at DESC, a.id DESC
    """,
    "answers": """
        SELECT a.telegram_user_id, q.text, o.text, a.is_correct, a.answered_at
        FROM user_answers a
        JOIN questions q ON q.id=a.question_id
        JOIN answer_options o ON o.id=a.option_id
        ORDER BY a.answered_at DESC, a.id DESC
    """,
    "winners": """
        SELECT telegram_user_id, completed_at FROM successful_users
        ORDER BY completed_at DESC, telegram_user_id DESC
    """,
}


class ContentInUse(Exception):
    pass


class StaleQuestion(Exception):
    pass


class QuizBusy(Exception):
    pass


@contextmanager
def cursor(*, lock_quiz=False):
    with transaction.atomic(using="quiz"), connections["quiz"].cursor() as db:
        db.execute("SET LOCAL statement_timeout = '5s'")
        db.execute("SET LOCAL lock_timeout = '1s'")
        if lock_quiz:
            db.execute(QUIZ_TRY_EXCLUSIVE_LOCK)
            if not db.fetchone()[0]:
                raise QuizBusy
        yield db


def dashboard():
    with cursor() as db:
        db.execute("""
            SELECT (SELECT count(*) FROM questions WHERE is_active),
                   count(*), count(completed_at),
                   (SELECT count(*) FROM successful_users),
                   (SELECT count(*) FROM quiz_allowed_users),
                   (SELECT chat_id IS NOT NULL FROM quiz_access_settings WHERE singleton)
            FROM quiz_attempts
        """)
        questions, attempts, finished, winners, access_count, membership_enabled = db.fetchone()
        db.execute(REPORT_QUERIES["attempts"] + " LIMIT 5")
        latest = db.fetchall()
    return {
        "question_count": questions,
        "attempt_count": attempts,
        "finished_count": finished,
        "winner_count": winners,
        "access_count": access_count,
        "membership_enabled": membership_enabled,
        "latest": latest,
        "percent_done": round(100 * finished / attempts) if attempts else 0,
    }


def report_rows(kind, page):
    with cursor() as db:
        db.execute(
            REPORT_QUERIES[kind] + " LIMIT %s OFFSET %s", (PAGE_SIZE + 1, (page - 1) * PAGE_SIZE)
        )
        return db.fetchall()


def export_rows(kind, page):
    return report_rows(kind, page)[:PAGE_SIZE]


def question_list(page):
    with cursor() as db:
        db.execute(
            """
            SELECT q.id, q.sort_order, q.text, q.is_active, count(o.id)
            FROM questions q LEFT JOIN answer_options o ON q.id=o.question_id
            GROUP BY q.id ORDER BY q.sort_order, q.id LIMIT %s OFFSET %s
        """,
            (PAGE_SIZE + 1, (page - 1) * PAGE_SIZE),
        )
        return db.fetchall()


def get_question(question_id):
    with cursor() as db:
        db.execute(
            "SELECT sort_order, text, photo_url, photo_file_id, is_active, xmin::text FROM questions WHERE id=%s",
            (question_id,),
        )
        question = db.fetchone()
        if question is None:
            return None, []
        db.execute(
            "SELECT text, is_correct FROM answer_options WHERE question_id=%s ORDER BY sort_order, id",
            (question_id,),
        )
        options = [
            dict(zip(("text", "is_correct"), option, strict=True)) for option in db.fetchall()
        ]
    return dict(
        zip(
            ("sort_order", "text", "photo_url", "photo_file_id", "is_active", "version"),
            question,
            strict=True,
        )
    ), options


def ensure_content_editable(db):
    db.execute("""
        SELECT EXISTS (SELECT 1 FROM quiz_attempts WHERE total_questions > 0 OR completed_at IS NOT NULL)
            OR EXISTS (SELECT 1 FROM user_answers)
    """)
    if db.fetchone()[0]:
        raise ContentInUse


def write_question(db, question, options, *, question_id=None, import_by_order=False):
    fields = (
        question["sort_order"],
        question["text"],
        question["photo_url"] or None,
        question["photo_file_id"] or None,
        question["is_active"],
    )
    if question_id is not None:
        db.execute("SELECT xmin::text FROM questions WHERE id=%s", (question_id,))
        current = db.fetchone()
        if current is None:
            return False
        if current[0] != question["version"]:
            raise StaleQuestion
        db.execute(
            """
            UPDATE questions SET sort_order=%s, text=%s, photo_url=%s, photo_file_id=%s, is_active=%s
            WHERE id=%s RETURNING id
        """,
            (*fields, question_id),
        )
    elif import_by_order:
        db.execute(
            """
            INSERT INTO questions (sort_order, text, photo_url, photo_file_id, is_active)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (sort_order) DO UPDATE SET text=EXCLUDED.text, photo_url=EXCLUDED.photo_url,
                photo_file_id=EXCLUDED.photo_file_id, is_active=EXCLUDED.is_active RETURNING id
        """,
            fields,
        )
    else:
        db.execute(
            """
            INSERT INTO questions (sort_order, text, photo_url, photo_file_id, is_active)
            VALUES (%s, %s, %s, %s, %s) RETURNING id
        """,
            fields,
        )
    row = db.fetchone()
    if row is None:
        return False
    (question_id,) = row
    db.execute("DELETE FROM answer_options WHERE question_id=%s", (question_id,))
    db.executemany(
        "INSERT INTO answer_options (question_id, text, is_correct, sort_order) VALUES (%s, %s, %s, %s)",
        [
            (question_id, option["text"], option["is_correct"], index)
            for index, option in enumerate(options, start=1)
        ],
    )
    return True


def save_question(question, options, question_id):
    with cursor(lock_quiz=True) as db:
        ensure_content_editable(db)
        return write_question(db, question, options, question_id=question_id)


def import_questions(questions):
    with cursor(lock_quiz=True) as db:
        ensure_content_editable(db)
        for question, options in questions:
            write_question(db, question, options, import_by_order=True)


def delete_question(question_id):
    with cursor(lock_quiz=True) as db:
        ensure_content_editable(db)
        db.execute("DELETE FROM questions WHERE id=%s", (question_id,))
        return bool(db.rowcount)


SCHEDULE_FIELDS = (
    "active",
    "starts_at",
    "ends_at",
    "automatic_draw",
    "min_correct_percent",
    "winner_count",
    "announcement_template",
    "publication_chat_id",
)


def quiz_schedule():
    with cursor() as db:
        db.execute("""
            SELECT active, starts_at, ends_at, automatic_draw, min_correct_percent,
                   winner_count, announcement_template, publication_chat_id, CASE
                    WHEN NOT active THEN 'paused'
                    WHEN starts_at > clock_timestamp() THEN 'waiting'
                    WHEN ends_at <= clock_timestamp() THEN 'ended'
                    ELSE 'open'
                   END
            FROM quiz_run_settings WHERE singleton
        """)
        *fields, status = db.fetchone()
        db.execute("""
            SELECT r.eligible_count, jsonb_array_length(r.winners), r.announcement, r.min_correct_percent,
                   r.requested_count, r.publication_state, r.telegram_message_id, c.title, c.can_post_messages,
                   ARRAY(SELECT (w.value->>'telegram_user_id')::bigint
                         FROM jsonb_array_elements(r.winners) AS w(value)
                         WHERE COALESCE(w.value->>'username', '') !~ '^[A-Za-z0-9_]{1,32}$')
            FROM quiz_draw_result r LEFT JOIN quiz_telegram_chats c ON c.chat_id=r.publication_chat_id
        """)
        row = db.fetchone()
    result_fields = (
        "eligible",
        "count",
        "announcement",
        "threshold",
        "requested",
        "publication_state",
        "message_id",
        "channel_title",
        "can_post",
        "unnamed_ids",
    )
    result = dict(zip(result_fields, row, strict=True)) if row else None
    return dict(zip(SCHEDULE_FIELDS, fields, strict=True)), status, result


def publication_channels(selected):
    with cursor() as db:
        db.execute(
            """
            SELECT chat_id, title, can_post_messages FROM quiz_telegram_chats
            WHERE chat_type='channel' AND (can_post_messages OR chat_id=%s)
            ORDER BY title, chat_id
        """,
            (selected,),
        )
        return db.fetchall()


def save_quiz_schedule(fields):
    channel = int(fields["publication_chat_id"]) if fields["publication_chat_id"] else None
    fields = {**fields, "publication_chat_id": channel}
    with cursor(lock_quiz=True) as db:
        db.execute(
            """
            UPDATE quiz_run_settings
            SET active=%s, starts_at=%s, ends_at=%s, automatic_draw=%s, min_correct_percent=%s,
                winner_count=%s, announcement_template=%s, publication_chat_id=%s
            WHERE singleton
              AND NOT COALESCE(active AND automatic_draw AND ends_at <= clock_timestamp(), FALSE)
              AND NOT EXISTS (SELECT 1 FROM quiz_draw_result)
              AND (%s::bigint IS NULL OR publication_chat_id=%s OR EXISTS (
                  SELECT 1 FROM quiz_telegram_chats WHERE chat_id=%s AND can_post_messages
              ))
        """,
            tuple(fields[name] for name in SCHEDULE_FIELDS) + (channel, channel, channel),
        )
        return db.rowcount == 1


def telegram_access_settings():
    with cursor() as db:
        db.execute("""
            SELECT chat_id, denied_message, welcome_message
            FROM quiz_access_settings WHERE singleton
        """)
        chat_id, denied, welcome = db.fetchone()
        db.execute(
            """
            SELECT chat_id, title, chat_type, bot_status FROM quiz_telegram_chats
            WHERE bot_status <> 'removed' OR chat_id = %s
            ORDER BY (chat_id = %s) DESC NULLS LAST, title, chat_id
        """,
            (chat_id, chat_id),
        )
        return {
            "chat_id": chat_id,
            "denied_message": denied,
            "welcome_message": welcome,
        }, db.fetchall()


def membership_enabled():
    with cursor() as db:
        db.execute("SELECT chat_id IS NOT NULL FROM quiz_access_settings WHERE singleton")
        return db.fetchone()[0]


def save_telegram_access(fields):
    selected = int(fields["chat_id"]) if fields["chat_id"] else None
    with cursor() as db:
        db.execute(
            """
            UPDATE quiz_access_settings SET chat_id=%s, denied_message=%s, welcome_message=%s
            WHERE singleton AND (%s::bigint IS NULL OR chat_id=%s OR EXISTS (
                SELECT 1 FROM quiz_telegram_chats WHERE chat_id=%s AND bot_status='administrator'
            ))
        """,
            (
                selected,
                fields["denied_message"],
                fields["welcome_message"],
                selected,
                selected,
                selected,
            ),
        )
        return db.rowcount == 1


def access_list(page):
    with cursor() as db:
        db.execute(
            """
            SELECT telegram_user_id, username, first_name, last_name, note FROM quiz_allowed_users
            ORDER BY telegram_user_id LIMIT %s OFFSET %s
        """,
            (PAGE_SIZE + 1, (page - 1) * PAGE_SIZE),
        )
        return db.fetchall()


def get_access(user_id):
    with cursor() as db:
        db.execute(
            """
            SELECT telegram_user_id, username, first_name, last_name, note
            FROM quiz_allowed_users WHERE telegram_user_id=%s
        """,
            (user_id,),
        )
        row = db.fetchone()
    return (
        dict(zip(("user_id", "username", "first_name", "last_name", "note"), row, strict=True))
        if row
        else None
    )


def save_access(fields, *, original_id=None):
    values = tuple(fields[name] or None for name in ("username", "first_name", "last_name", "note"))
    with cursor() as db:
        if original_id is None:
            db.execute(
                """
                INSERT INTO quiz_allowed_users (telegram_user_id, username, first_name, last_name, note)
                VALUES (%s, %s, %s, %s, %s)
            """,
                (fields["user_id"], *values),
            )
        else:
            db.execute(
                """
                UPDATE quiz_allowed_users SET username=%s, first_name=%s, last_name=%s, note=%s,
                    updated_at=NOW() WHERE telegram_user_id=%s
            """,
                (*values, original_id),
            )
        return bool(db.rowcount)


def remove_access(user_id):
    with cursor() as db:
        db.execute("LOCK TABLE quiz_allowed_users IN SHARE ROW EXCLUSIVE MODE NOWAIT")
        db.execute("SELECT count(*) FROM (SELECT 1 FROM quiz_allowed_users LIMIT 2) AS remaining")
        if db.fetchone()[0] <= 1:
            return False
        db.execute("DELETE FROM quiz_allowed_users WHERE telegram_user_id=%s", (user_id,))
        return bool(db.rowcount)


def clear_access():
    with cursor() as db:
        db.execute("DELETE FROM quiz_allowed_users")


def reset_results(*, with_questions):
    with cursor(lock_quiz=True) as db:
        db.execute(
            "SELECT EXISTS (SELECT 1 FROM quiz_draw_result WHERE publication_state='sending')"
        )
        if db.fetchone()[0]:
            raise QuizBusy
        db.execute("DELETE FROM bot_chat_messages")
        db.execute("DELETE FROM successful_users")
        db.execute("DELETE FROM user_answers")
        db.execute("DELETE FROM quiz_attempts")
        db.execute("DELETE FROM quiz_draw_result")
        db.execute("UPDATE quiz_run_settings SET active=FALSE WHERE ends_at IS NOT NULL")
        if with_questions:
            db.execute("DELETE FROM questions")
