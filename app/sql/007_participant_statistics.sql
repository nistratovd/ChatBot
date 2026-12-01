SELECT pg_advisory_xact_lock(75182, 3);

ALTER TABLE public.quiz_run_settings
    ADD COLUMN IF NOT EXISTS show_participant_statistics BOOLEAN NOT NULL DEFAULT FALSE;
