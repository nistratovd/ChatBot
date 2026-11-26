-- Run with psql -v web_role=... as the migration owner, against the auth database.
GRANT USAGE ON SCHEMA public TO :"web_role";
GRANT SELECT ON auth_user TO :"web_role";
GRANT UPDATE (password, last_login) ON auth_user TO :"web_role";
GRANT SELECT, UPDATE ON otp_totp_totpdevice TO :"web_role";
GRANT SELECT, INSERT, UPDATE, DELETE ON django_session, web_requestwindow TO :"web_role";
GRANT SELECT, INSERT, DELETE ON web_usedconfirmation TO :"web_role";
