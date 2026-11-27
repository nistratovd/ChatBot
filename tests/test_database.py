import os
from unittest.mock import patch

from django.test import SimpleTestCase

from app.database import require_verified_database_url


class DatabaseTLS(SimpleTestCase):
    @patch.dict(os.environ, {}, clear=True)
    def test_requires_verified_tls_when_any_target_is_remote(self):
        for dsn in (
            "postgresql://127.0.0.1/quiz",
            "postgresql:///quiz?host=/var/run/postgresql",
            "postgresql://db.example.org/quiz?sslmode=verify-full",
            "postgresql://db.example.org,127.0.0.1/quiz?sslmode=verify-full",
        ):
            with self.subTest(dsn=dsn):
                require_verified_database_url(dsn)
        for dsn in (
            "postgresql://db.example.org/quiz",
            "postgresql://db.example.org/quiz?host=127.0.0.1&sslmode=require",
            "postgresql://127.0.0.1,db.example.org/quiz?sslmode=disable",
            "postgresql:///quiz?host=db.example.org&sslmode=verify-ca",
            "postgresql://db.example.org/quiz?sslmode=verify-full&sslmode=disable",
        ):
            with self.subTest(dsn=dsn), self.assertRaisesMessage(ValueError, "sslmode=verify-full"):
                require_verified_database_url(dsn)

    @patch.dict(os.environ, {"PGHOST": "db.example.org"}, clear=True)
    def test_checks_host_from_environment(self):
        with self.assertRaisesMessage(ValueError, "sslmode=verify-full"):
            require_verified_database_url("postgresql:///quiz")
