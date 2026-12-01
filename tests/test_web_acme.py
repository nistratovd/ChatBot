import os
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from app.web.acme import LE_DIRECTORY, AcmeConfig, AcmeError
from app.web.deploy import DeployError, gunicorn_args
from app.web.question_media import MAX_QUESTION_IMPORT_REQUEST_BYTES, MAX_QUESTION_REQUEST_BYTES


class AutomaticHTTPSTests(TestCase):
    @patch.dict(
        os.environ,
        {
            "WEB_ACME_DOMAIN": "quiz.example.org",
            "WEB_ACME_EMAIL": "admin@example.org",
            "WEB_ACME_DATA_DIR": "/var/lib/quizbot-web",
        },
        clear=True,
    )
    @patch("app.web.acme.shutil.which", return_value="/usr/bin/caddy")
    def test_managed_https_keeps_backend_on_loopback(self, _which):
        config = AcmeConfig.from_env()
        self.assertEqual(config.data_dir, Path("/var/lib/quizbot-web"))
        caddyfile = config.caddyfile("127.0.0.1:8443")
        self.assertIn(f"dir {LE_DIRECTORY}", caddyfile)
        self.assertIn("max_size 270000", caddyfile)
        self.assertIn(f"max_size {MAX_QUESTION_IMPORT_REQUEST_BYTES}", caddyfile)
        self.assertIn(f"max_size {MAX_QUESTION_REQUEST_BYTES}", caddyfile)
        self.assertIn("header_up X-Quiz-Client-IP {http.request.remote.host}", caddyfile)
        self.assertEqual(config.app_environment({})["WEB_TRUST_PROXY"], "1")
        self.assertIn("quiz.example.org", config.app_environment({})["WEB_ALLOWED_HOSTS"])
        self.assertNotIn("--certfile", gunicorn_args(auto_https=True))
        with patch.dict(os.environ, {"WEB_BIND": "0.0.0.0:8443"}), self.assertRaises(DeployError):
            gunicorn_args(auto_https=True)
        with (
            patch.dict(os.environ, {"WEB_TLS_CERT": "/etc/ssl/cert.pem"}),
            self.assertRaises(AcmeError),
        ):
            AcmeConfig.from_env()

    @patch.dict(
        os.environ,
        {"WEB_ACME_DOMAIN": "quiz.example.org\nadmin on", "WEB_ACME_EMAIL": "admin@example.org"},
        clear=True,
    )
    def test_rejects_caddyfile_syntax_in_domain(self):
        with self.assertRaises(AcmeError):
            AcmeConfig.from_env()
