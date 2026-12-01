SELECT pg_advisory_xact_lock(75182, 3);

ALTER TABLE public.questions
    ADD COLUMN IF NOT EXISTS media_format TEXT,
    ADD COLUMN IF NOT EXISTS media_data BYTEA;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'public.questions'::regclass AND conname = 'questions_media_valid'
    ) THEN
        ALTER TABLE public.questions ADD CONSTRAINT questions_media_valid CHECK (
            (media_format IS NULL AND media_data IS NULL)
            OR (
                media_format IS NOT NULL AND media_data IS NOT NULL
                AND media_format IN ('jpeg', 'png', 'mp4')
                AND octet_length(media_data) BETWEEN 1 AND 10485760
                AND photo_url IS NULL AND photo_file_id IS NULL
            )
        );
    END IF;
END $$;
