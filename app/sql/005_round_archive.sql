SELECT pg_advisory_xact_lock(75182, 3);

ALTER TABLE public.quiz_run_settings
    ADD COLUMN IF NOT EXISTS completion_message TEXT NOT NULL
        DEFAULT 'Вы ответили на все вопросы. Спасибо за участие!'
        CHECK (char_length(completion_message) BETWEEN 1 AND 1000),
    ADD COLUMN IF NOT EXISTS draw_requested BOOLEAN NOT NULL DEFAULT FALSE;

ALTER TABLE public.quiz_draw_result
    ADD COLUMN IF NOT EXISTS rights_checked_at TIMESTAMPTZ;

CREATE TABLE IF NOT EXISTS public.quiz_round_archive (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    archived_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    drawn_at TIMESTAMPTZ NOT NULL UNIQUE,
    settings JSONB NOT NULL,
    result JSONB NOT NULL
);

CREATE TABLE IF NOT EXISTS public.quiz_round_archive_entries (
    archive_id UUID NOT NULL REFERENCES public.quiz_round_archive(id),
    kind TEXT NOT NULL CHECK (kind IN ('question', 'option', 'attempt', 'answer', 'successful_user')),
    entry_id BIGINT NOT NULL,
    data JSONB NOT NULL,
    PRIMARY KEY (archive_id, kind, entry_id)
);

CREATE INDEX IF NOT EXISTS idx_attempts_reporting ON public.quiz_attempts (started_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_answers_reporting ON public.user_answers (answered_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_successful_reporting ON public.successful_users (completed_at DESC, telegram_user_id DESC);

CREATE INDEX IF NOT EXISTS idx_round_archive_listing ON public.quiz_round_archive (archived_at DESC, id DESC);
