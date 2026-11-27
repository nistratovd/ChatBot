SELECT pg_advisory_xact_lock(75182, 3);

CREATE TABLE IF NOT EXISTS public.quiz_run_settings (
    singleton BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (singleton),
    active BOOLEAN NOT NULL DEFAULT TRUE,
    starts_at TIMESTAMPTZ,
    ends_at TIMESTAMPTZ,
    automatic_draw BOOLEAN NOT NULL DEFAULT FALSE,
    min_correct_percent SMALLINT NOT NULL DEFAULT 100 CHECK (min_correct_percent BETWEEN 0 AND 100),
    winner_count SMALLINT NOT NULL DEFAULT 1 CHECK (winner_count BETWEEN 1 AND 100),
    announcement_template TEXT NOT NULL DEFAULT E'Победители квиза:\n{winners}'
        CHECK (char_length(announcement_template) BETWEEN 1 AND 2000),
    CHECK ((starts_at IS NULL AND ends_at IS NULL) OR
           (starts_at IS NOT NULL AND ends_at IS NOT NULL AND starts_at < ends_at)),
    CHECK (NOT automatic_draw OR ends_at IS NOT NULL)
);

CREATE TABLE IF NOT EXISTS public.quiz_draw_result (
    singleton BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (singleton),
    drawn_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    starts_at TIMESTAMPTZ NOT NULL,
    ends_at TIMESTAMPTZ NOT NULL,
    min_correct_percent SMALLINT NOT NULL CHECK (min_correct_percent BETWEEN 0 AND 100),
    requested_count SMALLINT NOT NULL CHECK (requested_count BETWEEN 1 AND 100),
    eligible_count BIGINT NOT NULL CHECK (eligible_count >= 0),
    winners JSONB NOT NULL CHECK (jsonb_typeof(winners) = 'array'),
    announcement TEXT NOT NULL
);

INSERT INTO public.quiz_run_settings (singleton) VALUES (TRUE) ON CONFLICT DO NOTHING;

CREATE INDEX IF NOT EXISTS idx_quiz_attempts_completed_draw
    ON public.quiz_attempts (completed_at) WHERE completed_at IS NOT NULL;

ALTER TABLE public.quiz_run_settings ADD COLUMN IF NOT EXISTS revision UUID NOT NULL DEFAULT gen_random_uuid();
