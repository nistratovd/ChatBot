-- Optional, only for an installation that explicitly enables WEB_ALLOW_RESET.
GRANT DELETE ON quiz_attempts, user_answers, successful_users, bot_chat_messages, quiz_draw_result TO :"web_role";
GRANT INSERT ON quiz_round_archive, quiz_round_archive_entries TO :"web_role";
