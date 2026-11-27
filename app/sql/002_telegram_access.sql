SELECT pg_advisory_xact_lock(75182, 3);

CREATE TABLE IF NOT EXISTS public.quiz_telegram_chats (
    chat_id BIGINT PRIMARY KEY CHECK (chat_id < 0),
    title TEXT NOT NULL,
    chat_type TEXT NOT NULL CHECK (chat_type IN ('channel', 'group', 'supergroup')),
    bot_status TEXT NOT NULL CHECK (bot_status IN ('administrator', 'member', 'removed')),
    event_date TIMESTAMPTZ NOT NULL,
    update_id BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS public.quiz_access_settings (
    singleton BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (singleton),
    chat_id BIGINT REFERENCES public.quiz_telegram_chats(chat_id),
    denied_message TEXT NOT NULL DEFAULT '' CHECK (char_length(denied_message) <= 1000),
    welcome_message TEXT NOT NULL DEFAULT '' CHECK (char_length(welcome_message) <= 1000)
);

INSERT INTO public.quiz_access_settings (singleton) VALUES (TRUE) ON CONFLICT DO NOTHING;

-- The installer may select a chat before Telegram reports the bot's membership.
ALTER TABLE public.quiz_access_settings ADD COLUMN IF NOT EXISTS pending_chat_id BIGINT
    CHECK (pending_chat_id < 0);

ALTER TABLE public.quiz_access_settings ADD COLUMN IF NOT EXISTS pending_schedule BOOLEAN NOT NULL DEFAULT FALSE;
