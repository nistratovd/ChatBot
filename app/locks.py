"""PostgreSQL transaction locks shared by the bot, CLI, and web panel."""

QUIZ_SHARED_LOCK = "SELECT pg_advisory_xact_lock_shared(75182, 1)"
QUIZ_EXCLUSIVE_LOCK = "SELECT pg_advisory_xact_lock(75182, 1)"
QUIZ_TRY_EXCLUSIVE_LOCK = "SELECT pg_try_advisory_xact_lock(75182, 1)"
