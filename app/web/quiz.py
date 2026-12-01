import json
from base64 import b64encode
from contextlib import contextmanager
from io import BytesIO

from django.db import connections, transaction

from app.locks import QUIZ_TRY_EXCLUSIVE_LOCK
from app.web.question_media import MAX_IMPORT_QUESTIONS, MAX_QUESTION_IMPORT_BYTES

PAGE_SIZE = 25

REPORTS = {
    "attempts": (
        "Попытки",
        (
            "ID Telegram",
            "Статус",
            "Ответов дано",
            "Всего вопросов",
            "Правильные",
            "Начало",
            "ID попытки",
            "Ник Telegram",
            "Имя",
            "Фамилия",
            "Завершение",
            "Все ответы верны",
        ),
    ),
    "answers": (
        "Ответы",
        (
            "ID Telegram",
            "Вопрос",
            "Ответ",
            "Верно",
            "Дата",
            "ID попытки",
            "Ник Telegram",
            "Имя",
            "Фамилия",
            "Порядок вопроса",
        ),
    ),
    "winners": (
        "Без ошибок",
        (
            "ID Telegram",
            "Дата завершения",
            "ID попытки",
            "Ник Telegram",
            "Имя",
            "Фамилия",
        ),
    ),
}
ATTEMPT_STATUS = "CASE WHEN a.completed_at IS NULL THEN 'В процессе' ELSE 'Завершена' END"
ATTEMPT_ANSWER_COUNT = "(SELECT count(*) FROM user_answers WHERE attempt_id=a.id)"
RECORDED_ATTEMPT = """(a.total_questions > 0 OR a.completed_at IS NOT NULL OR
    EXISTS (SELECT 1 FROM user_answers WHERE attempt_id=a.id))"""

DASHBOARD_COUNTS = f"""
    SELECT (SELECT count(*) FROM questions WHERE is_active),
           count(*), count(completed_at),
           (SELECT count(*) FROM successful_users),
           (SELECT count(*) FROM quiz_allowed_users),
           (SELECT COALESCE(pending_chat_id, chat_id) IS NOT NULL FROM quiz_access_settings WHERE singleton)
    FROM quiz_attempts a WHERE {RECORDED_ATTEMPT}
"""

DASHBOARD_ATTEMPTS = f"""
    SELECT a.telegram_user_id, {ATTEMPT_STATUS},
           {ATTEMPT_ANSWER_COUNT}::text || ' / ' || a.total_questions::text,
           a.correct_answers, a.started_at
    FROM quiz_attempts a WHERE {RECORDED_ATTEMPT}
    ORDER BY a.started_at DESC, a.id DESC LIMIT 5
"""

REPORT_QUERIES = {
    "attempts": f"""
        SELECT a.telegram_user_id, {ATTEMPT_STATUS}, {ATTEMPT_ANSWER_COUNT},
               a.total_questions, a.correct_answers, a.started_at, a.id,
               a.username, a.first_name, a.last_name,
               a.completed_at, a.is_all_correct, a.started_at, a.id
        FROM quiz_attempts a
    """,
    "answers": """
        SELECT a.telegram_user_id, q.text, o.text, a.is_correct, a.answered_at,
               a.attempt_id, attempt.username, attempt.first_name, attempt.last_name,
               q.sort_order, a.answered_at, a.id
        FROM {source} a
        JOIN quiz_attempts attempt ON attempt.id=a.attempt_id
        JOIN questions q ON q.id=a.question_id
        JOIN answer_options o ON o.id=a.option_id
    """,
    "winners": """
        SELECT telegram_user_id, completed_at, attempt_id, username, first_name, last_name,
               completed_at, telegram_user_id
        FROM successful_users
    """,
}


REPORT_SORT = {
    "attempts": ("a.started_at", "a.id"),
    "answers": ("a.answered_at", "a.id"),
    "winners": ("completed_at", "telegram_user_id"),
}
REPORT_EXPORT_LIMIT = 250_000
MAINTENANCE_STATEMENT_TIMEOUT = "120s"


def report_query(kind, before=None, *, paged=False):
    by_time, by_id = REPORT_SORT[kind]
    conditions = [RECORDED_ATTEMPT] if kind == "attempts" else []
    if before:
        conditions.append(f"({by_time}, {by_id}) < (%s, %s)")
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    ordering = f" ORDER BY {by_time} DESC, {by_id} DESC"
    query = REPORT_QUERIES[kind]
    if kind == "answers":
        if paged:
            # Pick the page by its index before joining question and option text.
            page = "WITH answer_page AS MATERIALIZED (SELECT a.* FROM user_answers a"
            page += where + ordering + " LIMIT %s) "
            return page + query.format(source="answer_page") + ordering
        query = query.format(source="user_answers")
    limit = " LIMIT %s" if paged else ""
    return query + where + ordering + limit


class ContentInUse(Exception):
    pass


class StaleQuestion(Exception):
    pass


class QuizBusy(Exception):
    pass


@contextmanager
def cursor(*, lock_quiz=False, statement_timeout="5s"):
    with transaction.atomic(using="quiz"), connections["quiz"].cursor() as db:
        db.execute("SELECT set_config('statement_timeout', %s, true)", (statement_timeout,))
        db.execute("SET LOCAL lock_timeout = '1s'")
        if lock_quiz:
            db.execute(QUIZ_TRY_EXCLUSIVE_LOCK)
            if not db.fetchone()[0]:
                raise QuizBusy
        yield db


def dashboard():
    with cursor() as db:
        db.execute(DASHBOARD_COUNTS)
        questions, attempts, finished, winners, access_count, membership_enabled = db.fetchone()
        db.execute(DASHBOARD_ATTEMPTS)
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


def report_rows(kind, before=None):
    with cursor() as db:
        db.execute(report_query(kind, before, paged=True), (*(before or ()), PAGE_SIZE + 1))
        return db.fetchall()


def stream_report(kind):
    with cursor() as db, db.connection.cursor(name="quiz_report") as stream:
        stream.execute(report_query(kind) + " LIMIT %s", (REPORT_EXPORT_LIMIT,))
        for row in stream:
            yield row[:-2]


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


class QuestionExportTooLarge(Exception):
    pass


def export_questions(question_id=None, *, page=None):
    limit = PAGE_SIZE if page else MAX_IMPORT_QUESTIONS + 1
    offset = (page - 1) * PAGE_SIZE if page else 0
    output = BytesIO()
    output.write(b"[")
    count = 0
    with cursor() as db, db.connection.cursor(name="questions_export") as stream:
        stream.itersize = 1
        stream.execute(
            """
            SELECT q.sort_order, q.text, q.photo_url, q.photo_file_id, q.is_active,
                   q.media_format, q.media_data,
                   COALESCE((
                       SELECT jsonb_agg(jsonb_build_object('text', o.text, 'is_correct', o.is_correct)
                                        ORDER BY o.sort_order, o.id)
                       FROM answer_options o WHERE o.question_id=q.id
                   ), '[]'::jsonb)::text
            FROM questions q
            WHERE (%s::bigint IS NULL OR q.id=%s)
            ORDER BY q.sort_order, q.id LIMIT %s OFFSET %s
            """,
            (question_id, question_id, limit, offset),
        )
        for (
            sort_order,
            text,
            photo_url,
            photo_file_id,
            active,
            media_format,
            media_data,
            options,
        ) in stream:
            if count == MAX_IMPORT_QUESTIONS:
                raise QuestionExportTooLarge
            media = None
            if media_format:
                if output.tell() + 4 * ((len(media_data) + 2) // 3) > MAX_QUESTION_IMPORT_BYTES:
                    raise QuestionExportTooLarge
                media = {"format": media_format, "base64": b64encode(media_data).decode("ascii")}
            item = {
                "sort_order": sort_order,
                "text": text,
                "photo_url": photo_url,
                "photo_file_id": photo_file_id,
                "is_active": active,
                "media": media,
                "options": json.loads(options),
            }
            encoded = json.dumps(item, ensure_ascii=False).encode("utf-8")
            if output.tell() + len(encoded) + 5 > MAX_QUESTION_IMPORT_BYTES:
                raise QuestionExportTooLarge
            output.write(b",\n" if count else b"\n")
            output.write(encoded)
            count += 1
    if not count:
        return None
    output.write(b"\n]\n")
    return output.getvalue()


def get_question(question_id):
    with cursor() as db:
        db.execute(
            """
            SELECT sort_order, text, photo_url, photo_file_id, is_active, xmin::text, media_format
            FROM questions WHERE id=%s
            """,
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
            (
                "sort_order",
                "text",
                "photo_url",
                "photo_file_id",
                "is_active",
                "version",
                "media_format",
            ),
            question,
            strict=True,
        )
    ), options


def question_photo(question_id):
    with cursor() as db:
        db.execute(
            """
            SELECT media_format, media_data FROM questions
            WHERE id=%s AND media_format IN ('jpeg', 'png')
            """,
            (question_id,),
        )
        return db.fetchone()


def ensure_content_editable(db):
    db.execute("""
        SELECT EXISTS (SELECT 1 FROM quiz_attempts WHERE total_questions > 0 OR completed_at IS NOT NULL)
            OR EXISTS (SELECT 1 FROM user_answers)
            OR EXISTS (SELECT 1 FROM quiz_draw_result)
            OR EXISTS (SELECT 1 FROM quiz_run_settings
                       WHERE draw_requested OR (active AND automatic_draw AND ends_at <= clock_timestamp()))
    """)
    if db.fetchone()[0]:
        raise ContentInUse


def write_question(db, question, options, *, question_id=None, import_by_order=False):
    media_format, media_data = question.get("media") or (None, None)
    replace_media = bool(
        media_format
        or question.get("remove_media")
        or question["photo_url"]
        or question["photo_file_id"]
    )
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
            UPDATE questions SET sort_order=%s, text=%s, photo_url=%s, photo_file_id=%s, is_active=%s,
                media_format=CASE WHEN %s THEN %s ELSE media_format END,
                media_data=CASE WHEN %s THEN %s ELSE media_data END
            WHERE id=%s RETURNING id
        """,
            (*fields, replace_media, media_format, replace_media, media_data, question_id),
        )
    elif import_by_order:
        db.execute(
            """
            INSERT INTO questions (sort_order, text, photo_url, photo_file_id, is_active, media_format, media_data)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (sort_order) DO UPDATE SET text=EXCLUDED.text, photo_url=EXCLUDED.photo_url,
                photo_file_id=EXCLUDED.photo_file_id, is_active=EXCLUDED.is_active,
                media_format=CASE WHEN %s THEN EXCLUDED.media_format ELSE questions.media_format END,
                media_data=CASE WHEN %s THEN EXCLUDED.media_data ELSE questions.media_data END
            RETURNING id
        """,
            (
                *fields,
                media_format,
                media_data,
                replace_media or "media" in question,
                replace_media or "media" in question,
            ),
        )
    else:
        db.execute(
            """
            INSERT INTO questions (sort_order, text, photo_url, photo_file_id, is_active, media_format, media_data)
            VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id
        """,
            (*fields, media_format, media_data),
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
    "completion_message",
    "show_participant_statistics",
)


def quiz_schedule():
    with cursor() as db:
        db.execute("""
            SELECT active, starts_at, ends_at, automatic_draw, min_correct_percent,
                   winner_count, announcement_template, publication_chat_id, completion_message,
                   show_participant_statistics, draw_requested, revision::text,
                   (SELECT pending_schedule FROM quiz_access_settings WHERE singleton), CASE
                    WHEN draw_requested THEN 'ended'
                    WHEN NOT active THEN 'paused'
                    WHEN starts_at > clock_timestamp() THEN 'waiting'
                    WHEN ends_at <= clock_timestamp() THEN 'ended'
                    ELSE 'open'
                   END
            FROM quiz_run_settings WHERE singleton
        """)
        *fields, draw_requested, revision, pending_schedule, status = db.fetchone()
        db.execute("""
            SELECT r.drawn_at, r.publication_chat_id, r.eligible_count, jsonb_array_length(r.winners), r.announcement, r.min_correct_percent,
                   r.requested_count, r.publication_state, r.telegram_message_id, c.title, c.can_post_messages,
                   r.publication_chat_id IS NOT NULL AND r.drawn_at < clock_timestamp() - interval '5 minutes',
                   ARRAY(SELECT (w.value->>'telegram_user_id')::bigint
                         FROM jsonb_array_elements(r.winners) AS w(value)
                         WHERE COALESCE(w.value->>'username', '') !~ '^[A-Za-z0-9_]{1,32}$')
            FROM quiz_draw_result r LEFT JOIN quiz_telegram_chats c ON c.chat_id=r.publication_chat_id
        """)
        row = db.fetchone()
    result_fields = (
        "drawn_at",
        "channel_id",
        "eligible",
        "count",
        "announcement",
        "threshold",
        "requested",
        "publication_state",
        "message_id",
        "channel_title",
        "can_post",
        "publication_overdue",
        "unnamed_ids",
    )
    result = dict(zip(result_fields, row, strict=True)) if row else None
    current = dict(zip(SCHEDULE_FIELDS, fields, strict=True))
    current["pending_schedule"] = pending_schedule
    current["revision"] = revision
    current["draw_requested"] = draw_requested
    return current, status, result


def finish_initial_schedule():
    with cursor(lock_quiz=True) as db:
        db.execute("UPDATE quiz_access_settings SET pending_schedule=FALSE WHERE pending_schedule")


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


def save_quiz_schedule(fields, *, expected_revision):
    channel = int(fields["publication_chat_id"]) if fields["publication_chat_id"] else None
    fields = {**fields, "publication_chat_id": channel}
    with cursor(lock_quiz=True) as db:
        db.execute(
            """
            UPDATE quiz_run_settings
            SET revision=gen_random_uuid(), active=%s, starts_at=%s, ends_at=%s, automatic_draw=%s, min_correct_percent=%s,
                winner_count=%s, announcement_template=%s, publication_chat_id=%s, completion_message=%s,
                show_participant_statistics=%s
            WHERE singleton AND revision::text=%s AND NOT draw_requested
              AND NOT COALESCE(active AND automatic_draw AND ends_at <= clock_timestamp(), FALSE)
              AND NOT EXISTS (SELECT 1 FROM quiz_draw_result)
              AND (NOT EXISTS (
                       SELECT 1 FROM quiz_attempts a
                       WHERE a.total_questions > 0 AND (starts_at IS NULL OR a.started_at >= starts_at)
                   )
                   OR ROW(starts_at, ends_at, automatic_draw, min_correct_percent, winner_count, announcement_template)
                      IS NOT DISTINCT FROM ROW(%s::timestamptz, %s::timestamptz, %s::boolean,
                                               %s::smallint, %s::smallint, %s::text))
              AND (%s::bigint IS NULL OR publication_chat_id=%s OR EXISTS (
                  SELECT 1 FROM quiz_telegram_chats WHERE chat_id=%s AND can_post_messages
              ))
        """,
            tuple(fields[name] for name in SCHEDULE_FIELDS)
            + (expected_revision,)
            + tuple(fields[name] for name in SCHEDULE_FIELDS[1:7])
            + (channel, channel, channel),
        )
        return db.rowcount == 1


def telegram_access_settings():
    with cursor() as db:
        db.execute("""
            SELECT chat_id, denied_message, welcome_message, pending_chat_id
            FROM quiz_access_settings WHERE singleton
        """)
        chat_id, denied, welcome, pending = db.fetchone()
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
            "pending_chat_id": pending,
            "denied_message": denied,
            "welcome_message": welcome,
        }, db.fetchall()


def membership_enabled():
    with cursor() as db:
        db.execute(
            "SELECT COALESCE(pending_chat_id, chat_id) IS NOT NULL FROM quiz_access_settings WHERE singleton"
        )
        return db.fetchone()[0]


def save_telegram_access(fields):
    selected = int(fields["chat_id"]) if fields["chat_id"] else None
    with cursor(lock_quiz=True) as db:
        db.execute(
            """
            UPDATE quiz_access_settings SET pending_chat_id=NULL, chat_id=%s, denied_message=%s, welcome_message=%s
            WHERE singleton AND (pending_chat_id IS NULL OR pending_chat_id=%s)
              AND (%s::bigint IS NULL OR (pending_chat_id IS NULL AND chat_id=%s) OR EXISTS (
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
                selected,
            ),
        )
        return db.rowcount == 1


def access_list(page, *, user_id=None):
    with cursor() as db:
        db.execute(
            """
            SELECT telegram_user_id, username, first_name, last_name, note FROM quiz_allowed_users
            WHERE (%s::bigint IS NULL OR telegram_user_id=%s)
            ORDER BY telegram_user_id LIMIT %s OFFSET %s
        """,
            (user_id, user_id, PAGE_SIZE + 1, (page - 1) * PAGE_SIZE),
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
    with cursor(lock_quiz=True) as db:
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
    with cursor(lock_quiz=True) as db:
        db.execute("LOCK TABLE quiz_allowed_users IN SHARE ROW EXCLUSIVE MODE NOWAIT")
        db.execute("SELECT count(*) FROM (SELECT 1 FROM quiz_allowed_users LIMIT 2) AS remaining")
        if db.fetchone()[0] <= 1:
            return False
        db.execute("DELETE FROM quiz_allowed_users WHERE telegram_user_id=%s", (user_id,))
        return bool(db.rowcount)


def clear_access():
    with cursor(lock_quiz=True) as db:
        db.execute("DELETE FROM quiz_allowed_users")


def request_draw(revision):
    with cursor(lock_quiz=True) as db:
        db.execute(
            """
            WITH timing AS (SELECT clock_timestamp() AS now)
            UPDATE quiz_run_settings s
            SET active=FALSE, draw_requested=TRUE,
                starts_at=COALESCE(s.starts_at, (SELECT min(started_at) FROM quiz_attempts),
                                   timing.now - interval '1 microsecond'),
                ends_at=LEAST(s.ends_at, timing.now)
            FROM timing
            WHERE s.singleton AND s.revision::text=%s AND NOT s.draw_requested
              AND NOT (SELECT pending_schedule FROM quiz_access_settings WHERE singleton)
              AND (s.starts_at IS NULL OR s.starts_at < timing.now)
              AND NOT EXISTS (SELECT 1 FROM quiz_draw_result)
              AND (s.starts_at IS NOT NULL OR EXISTS (SELECT 1 FROM quiz_attempts))
        """,
            (revision,),
        )
        return db.rowcount == 1


def queue_publication(chat_id, expected_draw):
    with cursor(lock_quiz=True) as db:
        db.execute(
            """
            UPDATE quiz_draw_result r
            SET publication_chat_id=c.chat_id, publication_state='pending',
                next_publish_at=NULL, rights_checked_at=NULL
            FROM quiz_telegram_chats c
            WHERE c.chat_id=%s AND c.chat_type='channel' AND c.can_post_messages
              AND r.drawn_at=%s AND r.publication_state IN ('draft', 'pending', 'failed')
              AND c.chat_id IS DISTINCT FROM r.publication_chat_id AND r.telegram_message_id IS NULL
            """,
            (chat_id, expected_draw),
        )
        return db.rowcount == 1


def retry_publication(expected_draw):
    with cursor(lock_quiz=True) as db:
        db.execute(
            """
            UPDATE quiz_draw_result SET publication_state='pending', next_publish_at=NULL
            WHERE drawn_at=%s AND publication_state='failed' AND telegram_message_id IS NULL
            """,
            (expected_draw,),
        )
        return db.rowcount == 1


def archives(before=None):
    with cursor() as db:
        db.execute(
            """
            SELECT id, archived_at, drawn_at, result->>'telegram_message_id', result->>'eligible_count'
            FROM quiz_round_archive WHERE (%s::uuid IS NULL OR (archived_at,id) <
                  (SELECT archived_at,id FROM quiz_round_archive WHERE id=%s))
            ORDER BY archived_at DESC, id DESC LIMIT %s
        """,
            (before, before, PAGE_SIZE + 1),
        )
        return db.fetchall()


def archive_metadata(archive_id):
    with cursor() as db:
        db.execute(
            """
            SELECT jsonb_build_object('id', id, 'archived_at', archived_at, 'drawn_at', drawn_at,
                'settings', settings, 'result', result)::text
            FROM quiz_round_archive WHERE id=%s
        """,
            (archive_id,),
        )
        row = db.fetchone()
        return row[0] if row else None


def archive_entries(archive_id):
    with cursor() as db, db.connection.cursor(name="quiz_archive_entries") as stream:
        stream.execute(
            """
            SELECT jsonb_build_object('kind', kind, 'data', data)::text
            FROM quiz_round_archive_entries WHERE archive_id=%s ORDER BY kind, entry_id
        """,
            (archive_id,),
        )
        for (entry,) in stream:
            yield entry


def published_draw():
    with cursor() as db:
        db.execute("""
            SELECT drawn_at FROM quiz_draw_result
            WHERE publication_state='published' AND publication_chat_id IS NOT NULL AND telegram_message_id > 0
        """)
        row = db.fetchone()
        return row[0] if row else None


class UnpublishedResult(Exception):
    pass


def store_archive(db, expected_draw):
    db.execute(
        """
        INSERT INTO quiz_round_archive (drawn_at, settings, result)
        SELECT r.drawn_at, to_jsonb(s), to_jsonb(r)
        FROM quiz_draw_result r CROSS JOIN quiz_run_settings s
        WHERE r.publication_state='published' AND r.publication_chat_id IS NOT NULL
          AND r.telegram_message_id > 0 AND r.drawn_at=%s
        ON CONFLICT (drawn_at) DO NOTHING
        RETURNING id
    """,
        (expected_draw,),
    )
    archive = db.fetchone()
    if archive is None:
        db.execute(
            """
            SELECT 1 FROM quiz_round_archive a JOIN quiz_draw_result r USING (drawn_at)
            WHERE r.publication_state='published' AND r.publication_chat_id IS NOT NULL
              AND r.telegram_message_id > 0 AND r.drawn_at=%s
            """,
            (expected_draw,),
        )
        if db.fetchone() is None:
            raise UnpublishedResult
        return
    db.execute(
        """
        INSERT INTO quiz_round_archive_entries (archive_id, kind, entry_id, data)
        SELECT %s, entries.kind, entries.id, entries.data
        FROM (
            SELECT 'question' AS kind, id,
                   (SELECT to_jsonb(qmeta) FROM (
                       SELECT q.id, q.sort_order, q.text, q.photo_url, q.photo_file_id,
                              q.is_active, q.created_at
                   ) qmeta) ||
                   CASE WHEN q.media_data IS NULL THEN '{}'::jsonb ELSE jsonb_build_object(
                       'media_format', q.media_format,
                       'media_base64', replace(encode(q.media_data, 'base64'), chr(10), '')
                   ) END AS data
            FROM questions q
            UNION ALL SELECT 'option', id, to_jsonb(o) FROM answer_options o
            UNION ALL SELECT 'attempt', id, to_jsonb(a) FROM quiz_attempts a
            UNION ALL SELECT 'answer', id, to_jsonb(a) FROM user_answers a
            UNION ALL SELECT 'successful_user', telegram_user_id, to_jsonb(u) FROM successful_users u
        ) entries
    """,
        (archive[0],),
    )


def archive_round(expected_draw):
    with cursor(lock_quiz=True, statement_timeout=MAINTENANCE_STATEMENT_TIMEOUT) as db:
        store_archive(db, expected_draw)


def reset_results(*, with_questions, expected_draw):
    with cursor(lock_quiz=True, statement_timeout=MAINTENANCE_STATEMENT_TIMEOUT) as db:
        store_archive(db, expected_draw)
        db.execute("DELETE FROM bot_chat_messages")
        db.execute("DELETE FROM successful_users")
        db.execute("DELETE FROM user_answers")
        db.execute("DELETE FROM quiz_attempts")
        db.execute("DELETE FROM quiz_draw_result")
        db.execute(
            "UPDATE quiz_run_settings SET revision=gen_random_uuid(), active=FALSE, draw_requested=FALSE"
        )
        if with_questions:
            db.execute("DELETE FROM questions")
