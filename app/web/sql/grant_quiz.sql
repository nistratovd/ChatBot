-- Run with psql -v web_role=... as the schema owner, against the quiz database.
GRANT USAGE ON SCHEMA public TO :"web_role";
GRANT SELECT ON questions, answer_options, quiz_attempts, user_answers,
    successful_users, quiz_allowed_users TO :"web_role";
GRANT INSERT, UPDATE, DELETE ON questions, answer_options, quiz_allowed_users TO :"web_role";
GRANT USAGE ON SEQUENCE questions_id_seq, answer_options_id_seq TO :"web_role";
GRANT SELECT ON quiz_telegram_chats, quiz_access_settings TO :"web_role";
GRANT UPDATE (pending_schedule, pending_chat_id, chat_id, denied_message, welcome_message) ON quiz_access_settings TO :"web_role";
GRANT SELECT ON quiz_run_settings, quiz_draw_result TO :"web_role";
GRANT UPDATE (active, starts_at, ends_at, automatic_draw, min_correct_percent, winner_count, announcement_template, publication_chat_id)
    ON quiz_run_settings TO :"web_role";
GRANT UPDATE (revision, completion_message, show_participant_statistics, draw_requested) ON quiz_run_settings TO :"web_role";
GRANT UPDATE (publication_chat_id, publication_state, next_publish_at, rights_checked_at) ON quiz_draw_result TO :"web_role";
GRANT SELECT ON quiz_round_archive, quiz_round_archive_entries TO :"web_role";
