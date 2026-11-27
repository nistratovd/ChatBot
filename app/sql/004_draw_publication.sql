SELECT pg_advisory_xact_lock(75182, 3);

ALTER TABLE public.quiz_telegram_chats
    ADD COLUMN IF NOT EXISTS can_post_messages BOOLEAN NOT NULL DEFAULT FALSE
        CHECK (NOT can_post_messages OR (chat_type = 'channel' AND bot_status = 'administrator'));

ALTER TABLE public.quiz_run_settings
    ADD COLUMN IF NOT EXISTS publication_chat_id BIGINT REFERENCES public.quiz_telegram_chats(chat_id);

ALTER TABLE public.quiz_draw_result
    ADD COLUMN IF NOT EXISTS publication_chat_id BIGINT REFERENCES public.quiz_telegram_chats(chat_id),
    ADD COLUMN IF NOT EXISTS publication_state TEXT NOT NULL DEFAULT 'draft'
        CHECK (publication_state IN ('draft', 'pending', 'sending', 'published', 'failed', 'uncertain')),
    ADD COLUMN IF NOT EXISTS publication_claim UUID,
    ADD COLUMN IF NOT EXISTS publication_started_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS next_publish_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS telegram_message_id BIGINT;
