from contextlib import contextmanager

from django.db import connections, transaction

from app.locks import QUIZ_TRY_EXCLUSIVE_LOCK

PAGE_SIZE = 25

REPORTS = {
    "attempts": ("Попытки", ("ID Telegram", "Статус", "Ответы", "Правильные", "Начало")),
    "answers": ("Ответы", ("ID Telegram", "Вопрос", "Ответ", "Верно", "Дата")),
    "winners": ("Победители", ("ID Telegram", "Дата завершения")),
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
                   (SELECT count(*) FROM quiz_allowed_users)
            FROM quiz_attempts
        """)
        questions, attempts, finished, winners, access_count = db.fetchone()
        db.execute(REPORT_QUERIES["attempts"] + " LIMIT 5")
        latest = db.fetchall()
    return {
        "question_count": questions,
        "attempt_count": attempts,
        "finished_count": finished,
        "winner_count": winners,
        "access_count": access_count,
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
        db.execute("DELETE FROM bot_chat_messages")
        db.execute("DELETE FROM successful_users")
        db.execute("DELETE FROM user_answers")
        db.execute("DELETE FROM quiz_attempts")
        if with_questions:
            db.execute("DELETE FROM questions")
