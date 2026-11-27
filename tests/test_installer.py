import json
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from stat import S_IMODE
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from django.core.management import CommandError, call_command

from scripts import install
from tests.web_support import WebTestCase


class InstallerTests(TestCase):
    def test_bot_only_keeps_settings_and_never_installs_web(self):
        with (
            TemporaryDirectory() as folder,
            patch.object(install, "CONFIG", Path(folder)),
            patch.object(install.sys.stdin, "isatty", return_value=True),
            patch.object(install, "choose_options", return_value={"web": None}) as options,
            patch.object(install, "bot_credentials", return_value="synthetic-db"),
            patch.object(install, "run", return_value=SimpleNamespace(returncode=0)) as command,
            patch.object(install, "ensure_docker"),
            patch.object(install, "setup_web") as web,
        ):
            args = SimpleNamespace(build_ca=None, skip_quiz_settings=False)
            install.install(args, "operator")
            install.install(args, "operator")
            options.assert_called_once()
            web.assert_not_called()
            self.assertIn(
                (
                    "sudo",
                    "docker",
                    "compose",
                    "up",
                    "-d",
                    "--build",
                    "--wait",
                    "--wait-timeout",
                    "120",
                ),
                [call.args for call in command.call_args_list],
            )
            self.assertIsNone(json.loads((Path(folder) / "installer.json").read_text())["web"])

    def test_systemd_receives_runtime_credentials_only(self):
        files = {}

        def capture(*command, **kwargs):
            if command[:2] == ("sudo", "install") and command[-1].endswith("web-runtime.env"):
                path = Path(command[-2])
                files["runtime"] = path.read_text()
                files["mode"] = S_IMODE(path.stat().st_mode)
            elif command[:2] == ("sudo", "install") and command[-1].endswith(install.WEB_SERVICE):
                files["unit"] = Path(command[-2]).read_text()
            return SimpleNamespace(returncode=1, stdout="")

        config = {
            "web": {"WEB_AUTH_DSN": "synthetic auth", "WEB_BIND": "127.0.0.1:8443"},
            "setup": {"WEB_BOOTSTRAP_DSN": "synthetic privileged"},
            "mode": "proxy",
            "timer": False,
        }
        with patch.object(install, "run", side_effect=capture):
            install.install_systemd(config, "operator")
        self.assertEqual(files["mode"], 0o600)
        self.assertIn('WEB_AUTH_DSN="synthetic auth"', files["runtime"])
        self.assertNotIn("WEB_BOOTSTRAP_DSN", files["runtime"])
        self.assertNotIn("AmbientCapabilities", files["unit"])
        self.assertIn("User=operator", files["unit"])

    def test_pending_quiz_settings_retry_then_are_applied_only_once(self):
        with (
            TemporaryDirectory() as folder,
            patch.object(install, "CONFIG", Path(folder)),
            patch.object(install.sys.stdin, "isatty", return_value=True),
            patch.object(
                install,
                "choose_options",
                return_value={
                    "web": {"WEB_BIND": "127.0.0.1:8443"},
                    "mode": "proxy",
                    "quiz": ["--membership-chat", "-100111"],
                },
            ),
            patch.object(install, "bot_credentials", return_value="synthetic-db"),
            patch.object(install, "run", return_value=SimpleNamespace(returncode=1)),
            patch.object(install, "ensure_docker"),
            patch.object(install, "check_ports"),
            patch.object(install, "setup_web", side_effect=(False, True, True)),
            patch.object(install, "install_systemd") as systemd,
            patch.object(install, "verify_web"),
        ):
            args = SimpleNamespace(build_ca=None, skip_quiz_settings=False)
            state = Path(folder) / "installer.json"
            with self.assertRaises(install.InstallError):
                install.install(args, "operator")
            initial = json.loads(state.read_text())
            self.assertEqual(initial["quiz"], ["--membership-chat", "-100111"])
            install.install(args, "operator")
            latest = json.loads(state.read_text())
            self.assertEqual(latest["quiz"], [])
            self.assertEqual(initial["web"], latest["web"])
            self.assertEqual(initial["setup"], latest["setup"])
            install.install(args, "operator")
            self.assertEqual(systemd.call_count, 3)


class InitialQuizTests(WebTestCase):
    def test_initial_settings_apply_atomically_after_chat_permissions_are_present(self):
        self.sql("""
            INSERT INTO quiz_telegram_chats
                (chat_id, title, chat_type, bot_status, event_date, update_id, can_post_messages)
            VALUES (-1001, 'Synthetic channel', 'channel', 'administrator', NOW(), 1, true)
        """)
        start = datetime.now(UTC) + timedelta(days=1)
        end = start + timedelta(hours=1)
        args = (
            "--starts-at",
            start.isoformat(),
            "--ends-at",
            end.isoformat(),
            "--threshold",
            "90",
            "--winners",
            "2",
            "--publication-channel",
            "-1001",
        )
        with self.assertRaisesMessage(CommandError, "администратором"):
            call_command("configure_initial_quiz", *args, "--membership-chat", "-1002")
        self.assertEqual(
            self.sql("SELECT automatic_draw, publication_chat_id FROM quiz_run_settings"),
            [(False, None)],
        )
        for _ in range(2):
            call_command(
                "configure_initial_quiz", *args, "--membership-chat", "-1001", stdout=StringIO()
            )
        self.assertEqual(
            self.sql(
                "SELECT automatic_draw, min_correct_percent, winner_count, publication_chat_id FROM quiz_run_settings"
            ),
            [(True, 90, 2, -1001)],
        )
        self.assertEqual(self.sql("SELECT chat_id FROM quiz_access_settings"), [(-1001,)])
