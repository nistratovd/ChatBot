-- Optional, only for an installation that explicitly enables WEB_ALLOW_RESET.
GRANT DELETE ON quiz_attempts, user_answers, successful_users, bot_chat_messages TO :"web_role";
