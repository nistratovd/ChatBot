import asyncio
import json
import os
import time
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from stat import S_IMODE
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock, patch

from aiogram.methods import GetMe, GetUpdates
from django.core.management import CommandError, call_command

from app.bot import record_poll
from app.bot_health import is_ready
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
            args = SimpleNamespace(
                build_ca=None,
                skip_quiz_settings=False,
                enable_reset=False,
                membership_chat=None,
                starts_at=None,
                ends_at=None,
            )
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
                    "postgres",
                ),
                [call.args for call in command.call_args_list],
            )
            self.assertIsNone(json.loads((Path(folder) / "installer.json").read_text())["web"])

    def test_readiness_tracks_successful_polling(self):
        with TemporaryDirectory() as folder:
            marker = Path(folder) / "ready"
            request = AsyncMock(return_value=[])
            with patch.dict(os.environ, {"BOT_READY_FILE": str(marker)}):
                asyncio.run(record_poll(request, None, GetMe()))
                self.assertFalse(is_ready())
                request.side_effect = TimeoutError
                with self.assertRaises(TimeoutError):
                    asyncio.run(record_poll(request, None, GetUpdates()))
                self.assertFalse(is_ready())
                request.side_effect = None
                self.assertEqual(asyncio.run(record_poll(request, None, GetUpdates())), [])
                self.assertTrue(is_ready())
                expired = time.time() - 61
                os.utime(marker, (expired, expired))
                self.assertFalse(is_ready())

    def test_bot_readiness_requires_successful_probe(self):
        command = ["sudo", "docker", "compose"]
        with (
            patch.object(install, "run", return_value=SimpleNamespace(returncode=1)) as probe,
            patch.object(install.time, "sleep"),
        ):
            with self.assertRaisesRegex(install.InstallError, "не получает обновления"):
                install.verify_bot(command)
            self.assertEqual(probe.call_count, 15)
            probe.return_value.returncode = 0
            install.verify_bot(command)
            self.assertEqual(probe.call_count, 16)

    def test_revised_options_replace_only_the_requested_values(self):
        config = {
            "web": {"WEB_BIND": "127.0.0.1:8443"},
            "quiz": ["--membership-chat", "-100111", "--threshold", "90"],
        }
        args = SimpleNamespace(
            membership_chat="-100222", starts_at=None, ends_at=None, enable_reset=True
        )
        self.assertTrue(install.revise_quiz_options(args, config))
        self.assertEqual(config["web"]["WEB_ALLOW_RESET"], "1")
        self.assertEqual(config["quiz"], ["--membership-chat", "-100222", "--threshold", "90"])

    def test_cached_token_survives_outage_but_rotation_requires_validation(self):
        config = {}
        with (
            TemporaryDirectory() as folder,
            patch.object(install, "BOT_ENV", Path(folder) / ".env"),
            patch.object(install, "verify_token") as validate,
        ):
            install.write_private(install.BOT_ENV, "BOT_TOKEN=1:old\nPOSTGRES_PASSWORD=test\n")
            install.bot_credentials(config)
            validate.side_effect = install.InstallError("Telegram unavailable")
            install.bot_credentials(config)
            validate.assert_called_once_with("1:old")
            install.BOT_ENV.write_text("BOT_TOKEN=1:new\nPOSTGRES_PASSWORD=test\n")
            with self.assertRaises(install.InstallError):
                install.bot_credentials(config)
            validate.assert_called_with("1:new")

    def test_systemd_receives_runtime_credentials_only(self):
        files = {}

        def capture(*command, **kwargs):
            if command[:2] == ("sudo", "install") and command[-1].endswith("web-runtime.env"):
                path = Path(command[-2])
                files["runtime"] = path.read_text()
                files["mode"] = S_IMODE(path.stat().st_mode)
            elif command[:2] == ("sudo", "install") and command[-1].endswith(install.WEB_SERVICE):
                files["unit"] = Path(command[-2]).read_text()
            elif command[:2] == ("sudo", "install") and command[-1].endswith(
                "quizbot-cleanup.service"
            ):
                files["cleanup"] = Path(command[-2]).read_text()
            return SimpleNamespace(returncode=1, stdout="")

        config = {
            "web": {"WEB_AUTH_DSN": "synthetic auth", "WEB_BIND": "127.0.0.1:8443"},
            "setup": {"WEB_BOOTSTRAP_DSN": "synthetic privileged"},
            "mode": "cert",
            "timer": True,
        }
        config["web"].update(WEB_TLS_CERT="/private/cert.pem", WEB_TLS_KEY="/private/key.pem")
        with (
            patch.object(install, "run", side_effect=capture),
            patch.object(install, "prepare_panel_account"),
        ):
            install.install_systemd(config, "operator")
        self.assertEqual(files["mode"], 0o600)
        self.assertIn('WEB_AUTH_DSN="synthetic auth"', files["runtime"])
        self.assertNotIn("WEB_BOOTSTRAP_DSN", files["runtime"])
        self.assertNotIn("AmbientCapabilities", files["unit"])
        self.assertIn("User=quizbot-panel", files["unit"])
        self.assertIn('LoadCredential="WEB_TLS_KEY:/private/key.pem"', files["unit"])
        self.assertIn(f"/run/credentials/{install.WEB_SERVICE}/WEB_TLS_KEY", files["runtime"])
        self.assertIn("User=quizbot-panel", files["cleanup"])
        for unit in ("unit", "cleanup"):
            self.assertIn(f"InaccessiblePaths=-{install.BOT_ENV} -{install.CONFIG}", files[unit])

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
                    "quiz": ["--starts-at", "2035-01-01T12:00+03:00"],
                },
            ),
            patch.object(install, "bot_credentials", return_value="synthetic-db"),
            patch.object(install, "run", return_value=SimpleNamespace(returncode=1)) as command,
            patch.object(install, "ensure_docker"),
            patch.object(install, "check_ports"),
            patch.object(install, "setup_web", side_effect=(False, True, True)),
            patch.object(install, "install_systemd") as systemd,
            patch.object(install, "verify_web"),
            patch.object(install, "verify_bot"),
        ):
            args = SimpleNamespace(
                build_ca=None,
                skip_quiz_settings=False,
                enable_reset=False,
                membership_chat=None,
                starts_at=None,
                ends_at=None,
            )
            state = Path(folder) / "installer.json"
            with self.assertRaises(install.InstallError):
                install.install(args, "operator")
            commands = command.call_args_list
            guard = next(i for i, c in enumerate(commands) if "psql" in c.args)
            self.assertIn("pending_schedule", commands[guard].kwargs["stdin"])
            self.assertIn("has_schedule=true", commands[guard].args)
            self.assertIn("target=0", commands[guard].args)
            self.assertTrue(any("stop" in c.args and "bot" in c.args for c in commands[:guard]))
            self.assertTrue(
                any("up" in c.args and c.args[-1] == "bot" for c in commands[guard + 1 :])
            )
            initial = json.loads(state.read_text())
            self.assertEqual(initial["quiz"], ["--starts-at", "2035-01-01T12:00+03:00"])
            install.install(args, "operator")
            latest = json.loads(state.read_text())
            self.assertEqual(latest["quiz"], [])
            self.assertEqual(initial["web"], latest["web"])
            self.assertEqual(initial["setup"], latest["setup"])
            args.enable_reset = True
            install.install(args, "operator")
            self.assertEqual(json.loads(state.read_text())["web"]["WEB_ALLOW_RESET"], "1")
            self.assertEqual(systemd.call_args.args[0]["web"]["WEB_ALLOW_RESET"], "1")
            self.assertEqual(systemd.call_count, 3)


class InitialQuizTests(WebTestCase):
    def test_expired_schedule_keeps_quiz_closed_and_can_be_replaced(self):
        self.sql("UPDATE quiz_access_settings SET pending_schedule=TRUE")
        now = datetime.now(UTC)
        with self.assertRaisesMessage(CommandError, "Период квиза истёк"):
            call_command(
                "configure_initial_quiz",
                "--starts-at",
                (now - timedelta(hours=2)).isoformat(),
                "--ends-at",
                (now - timedelta(hours=1)).isoformat(),
            )
        self.assertEqual(self.sql("SELECT pending_schedule FROM quiz_access_settings"), [(True,)])
        self.assertEqual(self.sql("SELECT automatic_draw FROM quiz_run_settings"), [(False,)])
        call_command(
            "configure_initial_quiz",
            "--starts-at",
            (now + timedelta(hours=1)).isoformat(),
            "--ends-at",
            (now + timedelta(hours=2)).isoformat(),
            stdout=StringIO(),
        )
        self.assertEqual(self.sql("SELECT pending_schedule FROM quiz_access_settings"), [(False,)])

    def test_initial_settings_apply_atomically_after_chat_permissions_are_present(self):
        self.sql("""
            INSERT INTO quiz_telegram_chats
                (chat_id, title, chat_type, bot_status, event_date, update_id, can_post_messages)
            VALUES (-1001, 'Synthetic channel', 'channel', 'administrator', NOW(), 1, true)
        """)
        self.sql("UPDATE quiz_access_settings SET pending_schedule=TRUE, pending_chat_id=-1001")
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
        self.assertEqual(
            self.sql("SELECT pending_chat_id, pending_schedule FROM quiz_access_settings"),
            [(-1001, True)],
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
        self.assertEqual(
            self.sql("SELECT chat_id, pending_chat_id, pending_schedule FROM quiz_access_settings"),
            [(-1001, None, False)],
        )
