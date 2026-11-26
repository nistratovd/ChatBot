-- Run with psql -v web_role=... as the schema owner, against the quiz database.
GRANT USAGE ON SCHEMA public TO :"web_role";
GRANT SELECT ON questions, answer_options, quiz_attempts, user_answers,
    successful_users, quiz_allowed_users TO :"web_role";
GRANT INSERT, UPDATE, DELETE ON questions, answer_options, quiz_allowed_users TO :"web_role";
GRANT USAGE ON SEQUENCE questions_id_seq, answer_options_id_seq TO :"web_role";
