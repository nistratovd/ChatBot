#!/usr/bin/env python3
"""Interactive, repeatable installation of QuizBot on Ubuntu 24.04."""

import argparse
import fcntl
import getpass
import grp
import hashlib
import ipaddress
import json
import os
import pwd
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import time
from datetime import UTC, datetime
from http.client import HTTPException, HTTPSConnection
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
CONFIG = Path.home() / ".config" / "quizbot"
BOT_ENV = ROOT / ".env"
RUNTIME = Path("/etc/quizbot/web-runtime.env")
UNITS = Path("/etc/systemd/system")
WEB_SERVICE = "quizbot-web.service"
TOKEN = re.compile(r"[0-9]+:[A-Za-z0-9_-]+")
DOMAIN = re.compile(
    r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?"
)
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+")
ACCOUNT = re.compile(r"[A-Za-z0-9_.@+-]{1,100}")
CADDY_REPO = "https://dl.cloudsmith.io/public/caddy/stable"


class InstallError(Exception):
    pass


def ask(label, default="", *, validate=None):
    while True:
        value = input(f"{label}{f' [{default}]' if default else ''}: ").strip() or default
        if validate is None or validate(value):
            return value
        print("Проверьте формат значения.")


def yes(label, *, default=False):
    return (
        ask(f"{label} (да/нет)", "да" if default else "нет", validate={"да", "нет"}.__contains__)
        == "да"
    )


def read_private(path):
    info = path.lstat()
    if (
        path.is_symlink()
        or not path.is_file()
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
    ):
        raise InstallError(f"Файл {path} должен принадлежать вам и иметь права 0600.")
    return path.read_text(encoding="utf-8")


def write_private(path, data):
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def run(*command, env=None, capture=False, check=True, stdin=None):
    result = subprocess.run(
        command, cwd=ROOT, env=env, input=stdin, capture_output=capture, text=True, check=False
    )
    if check and result.returncode:
        raise InstallError(
            f"Команда {Path(command[0]).name} завершилась с кодом {result.returncode}."
        )
    return result


def https_get(host, path, timeout):
    connection = HTTPSConnection(host, timeout=timeout)
    try:
        connection.request("GET", path)
        with connection.getresponse() as response:
            return response.status, response.read(65_536)
    finally:
        connection.close()


def verify_token(token):
    if not TOKEN.fullmatch(token):
        raise InstallError("Укажите токен от BotFather.")
    try:
        status, data = https_get("api.telegram.org", f"/bot{token}/getMe", 8)
        result = json.loads(data) if status == 200 else {}
    except (OSError, ValueError, HTTPException):
        raise InstallError(
            "Telegram не подтвердил токен. Проверьте токен и доступ к api.telegram.org."
        ) from None
    if not result.get("ok") or not result.get("result", {}).get("is_bot"):
        raise InstallError("Telegram не подтвердил, что токен принадлежит боту.")


def bot_credentials(config):
    if not BOT_ENV.exists() and not BOT_ENV.is_symlink():
        token = getpass.getpass("Токен бота от BotFather: ").strip()
        verify_token(token)
        config["verified_token_sha256"] = hashlib.sha256(token.encode()).hexdigest()
        password = secrets.token_hex(32)
        write_private(
            BOT_ENV,
            f"BOT_TOKEN={token}\nPOSTGRES_PASSWORD={password}\n"
            f"DATABASE_URL=postgresql://quiz:{password}@127.0.0.1:5432/quiz_bot\n",
        )
        return password
    variables = {}
    for line in read_private(BOT_ENV).splitlines():
        name, separator, value = line.partition("=")
        if separator and name.strip() in {"BOT_TOKEN", "POSTGRES_PASSWORD"}:
            variables[name.strip()] = value.strip().strip("'\u0022")
    token = variables.get("BOT_TOKEN", "")
    digest = hashlib.sha256(token.encode()).hexdigest()
    if config.get("verified_token_sha256") != digest:
        verify_token(token)
        config["verified_token_sha256"] = digest
    password = variables.get("POSTGRES_PASSWORD", "")
    if not re.fullmatch(r"[A-Za-z0-9_.~-]+", password):
        raise InstallError(
            "Для существующей установки укажите действующий POSTGRES_PASSWORD в .env в формате, безопасном для URI."
        )
    return password


def future_date(value):
    try:
        return datetime.fromisoformat(value) > datetime.now(UTC)
    except (TypeError, ValueError):
        return False


def chat_id(value):
    return bool(re.fullmatch(r"-[1-9][0-9]{0,18}", value)) and int(value) >= -(2**63)


def quiz_options():
    result = []
    if yes("Настроить автоматический розыгрыш"):
        start = ask(
            "Начало ISO 8601 со смещением, например 2027-01-10T12:00+03:00", validate=future_date
        )
        end = ask(
            "Окончание ISO 8601 со смещением",
            validate=lambda s: (
                future_date(s) and datetime.fromisoformat(s) > datetime.fromisoformat(start)
            ),
        )
        threshold = ask(
            "Минимум правильных ответов в процентах",
            "100",
            validate=lambda s: s.isascii() and s.isdecimal() and len(s) <= 3 and int(s) <= 100,
        )
        count = ask(
            "Число победителей",
            "1",
            validate=lambda s: s.isascii() and s.isdecimal() and len(s) <= 3 and 1 <= int(s) <= 100,
        )
        result.extend(
            ("--starts-at", start, "--ends-at", end, "--threshold", threshold, "--winners", count)
        )
    for label, flag in (
        ("Telegram ID канала или группы для проверки членства", "--membership-chat"),
        ("Telegram ID канала для публикации итогов", "--publication-channel"),
    ):
        if yes(f"Указать {label}"):
            result.extend((flag, ask(label, validate=chat_id)))
    return result


def direct_tls(config):
    cert = ask(
        "Абсолютный путь к сертификату PEM",
        validate=lambda s: Path(s).is_absolute() and Path(s).is_file(),
    )
    key = ask(
        "Абсолютный путь к ключу PEM",
        validate=lambda s: Path(s).is_absolute() and Path(s).is_file(),
    )
    try:
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(cert, key, password=lambda: "")
    except (OSError, ValueError):
        raise InstallError(
            "Проверьте соответствие сертификата и незашифрованного TLS-ключа."
        ) from None
    address = ipaddress.ip_address(ask("IP для панели на порту 8443", "127.0.0.1", validate=is_ip))
    config.update(
        WEB_TLS_CERT=cert,
        WEB_TLS_KEY=key,
        WEB_BIND=f"[{address}]:8443" if address.version == 6 else f"{address}:8443",
    )


def is_ip(value):
    try:
        return (
            ipaddress.ip_address(value).scope_id is None
            if ":" in value
            else bool(ipaddress.IPv4Address(value))
        )
    except ValueError:
        return False


def choose_options():
    if not yes("Установить веб-панель", default=True):
        return {"web": None}
    existing = run("systemctl", "cat", WEB_SERVICE, capture=True, check=False).returncode == 0
    if existing or any((CONFIG / name).exists() for name in ("web-setup.env", "web-runtime.env")):
        raise InstallError(
            "Обнаружена настроенная вручную веб-панель. Для неё используйте существующую конфигурацию."
        )
    mode = ask(
        "Режим HTTPS (acme/proxy/cert)", "acme", validate={"acme", "proxy", "cert"}.__contains__
    )
    domain = ask("Домен веб-панели", validate=lambda s: bool(DOMAIN.fullmatch(s.lower()))).lower()
    config = {
        "WEB_ALLOWED_HOSTS": domain,
        "WEB_BIND": "127.0.0.1:8443",
        "WEB_ALLOW_RESET": "1"
        if yes("Разрешить архивирование и очистку после публикации")
        else "0",
    }
    if mode == "acme":
        config.update(
            WEB_ACME_DOMAIN=domain,
            WEB_ACME_EMAIL=ask("Email для Let’s Encrypt", validate=EMAIL.fullmatch),
            WEB_ACME_DATA_DIR="/var/lib/quizbot-web",
        )
    elif mode == "proxy":
        config["WEB_TRUST_PROXY"] = "1"
    else:
        direct_tls(config)
    return {
        "web": config,
        "mode": mode,
        "admin": ask("Логин первого администратора", "operator", validate=ACCOUNT.fullmatch),
        "timer": yes("Включить ежечасную очистку истёкших веб-сессий", default=True),
        "quiz": quiz_options(),
    }


def db_options(config, password):
    def dsn(database, user, secret):
        return f"host=127.0.0.1 port=5432 dbname={database} user={user} password={secret}"

    config["web"].update(
        WEB_AUTH_DSN=dsn("quiz_auth", "quiz_auth_web", secrets.token_hex(32)),
        WEB_QUIZ_DSN=dsn("quiz_bot", "quiz_web", secrets.token_hex(32)),
        WEB_SECRET_KEY=secrets.token_hex(32),
    )
    config["setup"] = {
        "WEB_BOOTSTRAP_DSN": dsn("postgres", "quiz", password),
        "WEB_AUTH_OWNER_DSN": dsn("quiz_auth", "quiz_auth_owner", secrets.token_hex(32)),
    }


def apt(*packages):
    run("sudo", "apt-get", "update")
    run("sudo", "apt-get", "install", "-y", *packages)


def ensure_docker():
    if (
        not shutil.which("docker")
        or run("docker", "compose", "version", capture=True, check=False).returncode
    ):
        apt("docker.io", "docker-compose-v2")
    run("sudo", "systemctl", "enable", "--now", "docker.service")


def ensure_caddy():
    if not shutil.which("caddy"):
        apt("ca-certificates", "curl", "gnupg")
        keyring = Path("/usr/share/keyrings/caddy-stable-archive-keyring.gpg")
        repository = Path("/etc/apt/sources.list.d/caddy-stable.list")
        with TemporaryDirectory() as work:
            if not keyring.exists():
                key = str(Path(work) / "caddy.gpg")
                run("curl", "-fsSL", f"{CADDY_REPO}/gpg.key", "-o", key + ".asc")
                run("gpg", "--batch", "--dearmor", "-o", key, key + ".asc")
                run("sudo", "install", "-m", "0644", key, str(keyring))
            if not repository.exists():
                source = Path(work) / "caddy.list"
                source.write_text(
                    f"deb [signed-by={keyring}] {CADDY_REPO}/deb/debian any-version main\n",
                    encoding="utf-8",
                )
                run("sudo", "install", "-m", "0644", str(source), str(repository))
        apt("caddy")
        run("sudo", "systemctl", "disable", "--now", "caddy.service")
    version = re.search(r"v?(\d+)\.(\d+)", run("caddy", "version", capture=True).stdout)
    if version is None or tuple(map(int, version.groups())) < (2, 10):
        raise InstallError("Обновите установленный Caddy до версии 2.10 или новее.")


def check_ports(config):
    if not config["web"]:
        return
    if run("systemctl", "is-active", "--quiet", WEB_SERVICE, check=False).returncode == 0:
        return
    host, port = config["web"]["WEB_BIND"].rsplit(":", 1)
    targets = [(host.strip("[]"), int(port))]
    if config["mode"] == "acme":
        try:
            socket.getaddrinfo(config["web"]["WEB_ACME_DOMAIN"], 443)
        except OSError:
            raise InstallError("Домен не разрешается. Настройте публичный DNS.") from None
        if run("ss", "-H", "-ltn", "( sport = :80 or sport = :443 )", capture=True).stdout.strip():
            raise InstallError("Освободите порты 80 и 443 или выберите режим proxy.")
    for address, port in targets:
        family = socket.AF_INET6 if ":" in address else socket.AF_INET
        try:
            with socket.socket(family) as connection:
                connection.bind((address, port))
        except OSError as exc:
            raise InstallError(
                f"Проверьте, что адрес {address}:{port} доступен и порт свободен."
            ) from exc


def setup_web(config):
    runner = ROOT / ".venv-web/bin/python"
    if not runner.exists():
        apt("python3-venv")
    environment = {name: value for name, value in os.environ.items() if not name.startswith("WEB_")}
    runtime = {**environment, **config["web"], "WEB_VENV": str(ROOT / ".venv-web")}
    install = {**runtime, **config["setup"]}
    run(str(ROOT / "scripts/web-https.sh"), "setup", env=install)

    owner = {**runtime, "WEB_AUTH_DSN": config["setup"]["WEB_AUTH_OWNER_DSN"]}
    existing = run(
        str(runner),
        "manage.py",
        "shell",
        "-c",
        "from django.contrib.auth import get_user_model; import os;"
        "from django_otp.plugins.otp_totp.models import TOTPDevice;"
        "user = get_user_model().objects.filter(username=os.environ['QUIZBOT_INSTALL_ADMIN']).first();"
        "print('new' if user is None else 'ready' if user.is_active and user.is_staff "
        "and user.has_usable_password() and TOTPDevice.objects.filter(user=user, confirmed=True).exists() "
        "else 'invalid')",
        env={**owner, "QUIZBOT_INSTALL_ADMIN": config["admin"]},
        capture=True,
    ).stdout.splitlines()
    if existing[-1:] not in (["ready"], ["new"]):
        raise InstallError(
            "Найдена учётная запись администратора без рабочего доступа. Проверьте её в панели."
        )
    if existing[-1:] == ["new"]:
        if not sys.stdin.isatty():
            raise InstallError(
                "Для создания первого администратора запустите установщик в терминале."
            )
        run(
            str(runner),
            "manage.py",
            "enroll_web_admin",
            config["admin"],
            "--create",
            "--output",
            str(CONFIG / "operator-otp.txt"),
            env=owner,
        )

    if config["quiz"]:
        result = run(
            str(runner),
            "manage.py",
            "configure_initial_quiz",
            *config["quiz"],
            env=runtime,
            check=False,
        )
        return result.returncode == 0
    return True


PANEL_USER = "quizbot-panel"


def prepare_panel_account():
    try:
        account = pwd.getpwnam(PANEL_USER)
    except KeyError:
        run(
            "sudo",
            "useradd",
            "--system",
            "--user-group",
            "--no-create-home",
            "--home-dir",
            "/nonexistent",
            "--shell",
            "/usr/sbin/nologin",
            PANEL_USER,
        )
        account = pwd.getpwnam(PANEL_USER)
    if (
        account.pw_uid in (0, os.getuid())
        or grp.getgrgid(account.pw_gid).gr_name != PANEL_USER
        or account.pw_shell != "/usr/sbin/nologin"
        or account.pw_dir != "/nonexistent"
        or os.getgrouplist(PANEL_USER, account.pw_gid) != [account.pw_gid]
    ):
        raise InstallError("Для службы требуется отдельная системная учётная запись quizbot-panel.")
    if not shutil.which("setfacl"):
        apt("acl")
    for directory in (*reversed(ROOT.parents), ROOT, ROOT / "scripts"):
        if run("sudo", "-u", PANEL_USER, "test", "-x", str(directory), check=False).returncode:
            run("sudo", "setfacl", "-m", f"u:{PANEL_USER}:--x", str(directory))
    run(
        "sudo",
        "setfacl",
        "-R",
        "-m",
        f"u:{PANEL_USER}:rX",
        str(ROOT / "app"),
        str(ROOT / ".venv-web"),
        str(ROOT / "manage.py"),
        str(ROOT / "scripts/web-https.sh"),
    )


def install_systemd(config, account):
    marker = f"# QuizBot installer: {ROOT} ({account})"
    current = run("systemctl", "cat", WEB_SERVICE, capture=True, check=False)
    if current.returncode == 0 and marker not in current.stdout.splitlines():
        raise InstallError("Служба веб-панели управляется другой установкой.")
    prepare_panel_account()
    runtime_settings = config["web"].copy()
    credentials = ""
    if config["mode"] == "cert":
        for key in ("WEB_TLS_CERT", "WEB_TLS_KEY"):
            source = runtime_settings[key]
            if any(ord(char) < 32 for char in source):
                raise InstallError("Некорректный путь к файлу TLS.")
            credentials += (
                "LoadCredential="
                + json.dumps(key + ":" + source.replace("%", "%%"), ensure_ascii=False)
                + "\n"
            )
            runtime_settings[key] = f"/run/credentials/{WEB_SERVICE}/{key}"
    protection = f"ProtectSystem=strict\nPrivateTmp=true\nInaccessiblePaths=-{BOT_ENV} -{CONFIG}"
    capability = "AmbientCapabilities=CAP_NET_BIND_SERVICE\n" if config["mode"] == "acme" else ""
    web = f"""{marker}
[Unit]
Description=QuizBot web panel and HTTPS
After=network-online.target docker.service
Wants=network-online.target

[Service]
Type=simple
User={PANEL_USER}
{protection}
{credentials}WorkingDirectory={ROOT}
EnvironmentFile={RUNTIME}
StateDirectory=quizbot-web
StateDirectoryMode=0700
{capability}NoNewPrivileges=true
ExecStart={ROOT}/scripts/web-https.sh serve
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
"""
    run("sudo", "install", "-d", "-m", "0700", str(RUNTIME.parent))
    with TemporaryDirectory() as work:
        temp = Path(work)
        runtime = temp / RUNTIME.name
        write_private(
            runtime,
            "".join(
                f"{key}={json.dumps(value, ensure_ascii=False)}\n"
                for key, value in runtime_settings.items()
            ),
        )
        run("sudo", "install", "-o", "root", "-g", "root", "-m", "0600", str(runtime), str(RUNTIME))
        unit = temp / WEB_SERVICE
        unit.write_text(web, encoding="utf-8")
        run("sudo", "install", "-m", "0644", str(unit), str(UNITS / WEB_SERVICE))
        if config["timer"]:
            service = "quizbot-cleanup.service"
            timer = "quizbot-cleanup.timer"
            cleanup = (ROOT / "deploy" / service).read_text(encoding="utf-8")
            cleanup = cleanup.replace("/opt/ChatBot", str(ROOT)).replace(
                "NoNewPrivileges=true",
                f"NoNewPrivileges=true\nInaccessiblePaths=-{BOT_ENV} -{CONFIG}",
            )
            (temp / service).write_text(cleanup, encoding="utf-8")
            run("sudo", "install", "-m", "0644", str(temp / service), str(UNITS / service))
            run("sudo", "install", "-m", "0644", str(ROOT / "deploy" / timer), str(UNITS / timer))
    run("sudo", "systemctl", "daemon-reload")
    run("sudo", "systemctl", "enable", WEB_SERVICE)
    run("sudo", "systemctl", "restart", WEB_SERVICE)
    if config["timer"]:
        run("sudo", "systemctl", "enable", "--now", "quizbot-cleanup.timer")


def verify_web(config):
    domain = config["web"]["WEB_ALLOWED_HOSTS"]
    url = f"https://{domain}{':8443' if config['mode'] == 'cert' else ''}/login/"
    print(f"Адрес панели: {url}", flush=True)
    if config["mode"] == "proxy":
        print("Внешний прокси должен передавать запросы в http://127.0.0.1:8443.")
    if config["mode"] == "cert":
        if not shutil.which("curl"):
            apt("curl")
        host = config["web"]["WEB_BIND"].rsplit(":", 1)[0].strip("[]")
        ip = ipaddress.ip_address(host)
        if ip.is_unspecified:
            host = "::1" if ip.version == 6 else "127.0.0.1"
        address = f"[{host}]" if ":" in host else host
        resolve = f"{domain}:8443:{address}"
    for _ in range(15):
        try:
            if config["mode"] == "cert":
                response = run(
                    "curl",
                    "-fsS",
                    "--noproxy",
                    "*",
                    "--max-time",
                    "4",
                    "--resolve",
                    resolve,
                    url,
                    capture=True,
                    check=False,
                )
                confirmed = (
                    response.returncode == 0 and 'name="csrfmiddlewaretoken"' in response.stdout
                )
            else:
                status, data = https_get(domain, "/login/", 4)
                confirmed = status == 200 and b'name="csrfmiddlewaretoken"' in data
            if confirmed:
                print("HTTPS проверен: страница входа открывается.")
                return
        except (OSError, HTTPException):
            pass
        time.sleep(3)
    raise InstallError(
        "Панель запущена как служба, но HTTPS не подтверждён. Проверьте DNS, сертификат и journalctl -u quizbot-web.service."
    )


def verify_platform():
    if os.geteuid() == 0:
        raise InstallError("Запустите установщик обычным пользователем с доступом к sudo.")
    platform = Path("/etc/os-release").read_text(encoding="utf-8")
    if not re.search(r'^ID="?ubuntu"?$', platform, re.M) or not re.search(
        r'^VERSION_ID="?24\.04"?$', platform, re.M
    ):
        raise InstallError(
            "Установщик рассчитан на Ubuntu 24.04 LTS. Для другой системы используйте README."
        )
    if not re.fullmatch(r"/[A-Za-z0-9_./-]+", str(ROOT)):
        raise InstallError("Укажите путь проекта без пробелов и специальных символов.")
    account = pwd.getpwuid(os.getuid()).pw_name
    if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_-]*", account):
        raise InstallError("Имя пользователя системы не подходит для systemd.")
    return account


def store_state(path, config):
    with TemporaryDirectory(dir=path.parent) as work:
        temp = Path(work) / path.name
        write_private(temp, json.dumps(config, ensure_ascii=False, indent=2) + "\n")
        temp.replace(path)


def prepare_quiz_gate(command, target, pending_schedule, skip):
    migration = (ROOT / "app/sql/002_telegram_access.sql").read_text(encoding="utf-8")
    run(
        *command,
        "exec",
        "-T",
        "postgres",
        "psql",
        "-X",
        "-1",
        "-v",
        "ON_ERROR_STOP=1",
        "-v",
        f"target={target or 0}",
        "-v",
        f"has_schedule={str(pending_schedule).lower()}",
        "-v",
        f"skip_schedule={str(skip).lower()}",
        "-U",
        "quiz",
        "-d",
        "quiz_bot",
        "-f",
        "-",
        stdin="SELECT pg_advisory_xact_lock(75182, 1);\n"
        + migration
        + """
            UPDATE public.quiz_access_settings
            SET pending_chat_id=CASE
                    WHEN :'target'::bigint <> 0
                     AND (pending_chat_id IS NOT NULL OR chat_id IS DISTINCT FROM :'target'::bigint)
                    THEN :'target'::bigint ELSE pending_chat_id END,
                pending_schedule=CASE WHEN :'has_schedule'::boolean THEN NOT :'skip_schedule'::boolean
                                      ELSE pending_schedule END
            WHERE singleton;
        """,
    )


def verify_bot(command):
    for attempt in range(15):
        result = run(
            *command,
            "exec",
            "-T",
            "bot",
            "python",
            "-m",
            "app.bot_health",
            capture=True,
            check=False,
        )
        if result.returncode == 0:
            return
        if attempt < 14:
            time.sleep(2)
    raise InstallError(
        "Бот пока не получает обновления Telegram. Проверьте журнал: sudo docker compose logs bot."
    )


def revise_quiz_options(args, config):
    overrides = {
        "--membership-chat": args.membership_chat,
        "--starts-at": args.starts_at,
        "--ends-at": args.ends_at,
    }
    if not args.enable_reset and not any(overrides.values()):
        return False
    if not config["web"]:
        raise InstallError("Для настройки квиза нужна установленная веб-панель.")
    if args.enable_reset:
        config["web"]["WEB_ALLOW_RESET"] = "1"
    options = config["quiz"]
    settings = dict(zip(options[::2], options[1::2], strict=True))
    settings.update((flag, value) for flag, value in overrides.items() if value is not None)
    config["quiz"] = [value for item in settings.items() for value in item]
    return True


def install(args, account):
    state = CONFIG / "installer.json"
    run("sudo", "-v")
    if state.exists() or state.is_symlink():
        config = json.loads(read_private(state))
        if config["project"] != str(ROOT):
            raise InstallError("Настройки установщика относятся к другому каталогу проекта.")
        print("Использую сохранённые настройки установки.")
        previous_digest = config.get("verified_token_sha256")
        password = bot_credentials(config)
        revised = revise_quiz_options(args, config)
        if revised or config.get("verified_token_sha256") != previous_digest:
            store_state(state, config)
    else:
        if args.skip_quiz_settings or args.membership_chat or args.starts_at or args.enable_reset:
            raise InstallError("Изменение отложенных настроек доступно после первого запуска.")
        if not sys.stdin.isatty():
            raise InstallError("Первый запуск выполните в терминале.")
        config = choose_options()
        if config["web"] and run("sudo", "test", "-e", str(RUNTIME), check=False).returncode == 0:
            raise InstallError("Найден существующий файл веб-панели. Продолжите установку вручную.")
        check_ports(config)
        password = bot_credentials(config)
        config["project"] = str(ROOT)
        if config["web"]:
            db_options(config, password)
        store_state(state, config)

    if config["web"] and not config["setup"]["WEB_BOOTSTRAP_DSN"].endswith(f" password={password}"):
        raise InstallError("Пароль PostgreSQL в .env отличается от установочного подключения.")
    check_ports(config)
    ensure_docker()
    if config["web"] and config["mode"] == "acme":
        ensure_caddy()
    command = ["sudo", "docker", "compose"]
    if args.build_ca:
        ca = args.build_ca.resolve(strict=True)
        command = [
            "sudo",
            "env",
            f"QUIZBOT_BUILD_CA={ca}",
            "docker",
            "compose",
            "-f",
            "docker-compose.yml",
            "-f",
            "compose.build-ca.yaml",
        ]
    options = config.get("quiz", [])
    pending_schedule = "--starts-at" in options
    target = (
        options[options.index("--membership-chat") + 1] if "--membership-chat" in options else ""
    )
    if target and not chat_id(target):
        raise InstallError("Некорректный ID чата в настройках установки.")
    if pending_schedule or target:
        run(*command, "stop", "bot")
    run(*command, "up", "-d", "--build", "--wait", "--wait-timeout", "120", "postgres")
    if pending_schedule or target:
        prepare_quiz_gate(command, target, pending_schedule, args.skip_quiz_settings)
    if args.skip_quiz_settings and options:
        config["quiz"] = []
        store_state(state, config)
    run(*command, "up", "-d", "--build", "bot")
    if not config["web"]:
        verify_bot(command)
        print("Бот получает обновления Telegram. Проверьте /start в личном чате с ботом.")
        return

    quiz_configured = setup_web(config)
    if quiz_configured and config["quiz"]:
        config["quiz"] = []
        store_state(state, config)
    install_systemd(config, account)
    if (CONFIG / "operator-otp.txt").is_file():
        print(
            f"Файл для привязки MFA: {CONFIG / 'operator-otp.txt'}. Удалите его после первого успешного входа."
        )
    if not quiz_configured:
        print(
            "Настройки квиза ещё не применены. Проверьте расписание и права бота, затем повторите установку."
        )
    verify_web(config)
    if not quiz_configured:
        raise InstallError("Панель работает. Выбранные настройки квиза пока не применены.")
    verify_bot(command)
    print("Установка завершена. Войдите в панель, загрузите вопросы и проверьте /start в Telegram.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--build-ca", type=Path, help="Доверенный CA корпоративного прокси для сборки Docker."
    )
    parser.add_argument(
        "--skip-quiz-settings",
        action="store_true",
        help="Отбросить ещё не применённые настройки квиза. Уже сохранённые настройки сохраняются.",
    )
    parser.add_argument(
        "--enable-reset",
        action="store_true",
        help="Включить обслуживание и очистку после публикации итогов.",
    )
    parser.add_argument("--membership-chat", help="Новый Telegram ID чата для проверки членства.")
    parser.add_argument("--starts-at", help="Новое начало квиза в ISO 8601 со смещением.")
    parser.add_argument("--ends-at", help="Новое окончание квиза в ISO 8601 со смещением.")
    args = parser.parse_args()
    if args.skip_quiz_settings and any(
        value is not None for value in (args.membership_chat, args.starts_at, args.ends_at)
    ):
        parser.error("--skip-quiz-settings нельзя сочетать с заменой настроек.")
    if args.membership_chat is not None and not chat_id(args.membership_chat):
        parser.error("--membership-chat требует отрицательный числовой ID чата.")
    if (args.starts_at is not None or args.ends_at is not None) and (
        not args.starts_at
        or not args.ends_at
        or not future_date(args.starts_at)
        or not future_date(args.ends_at)
        or datetime.fromisoformat(args.ends_at) <= datetime.fromisoformat(args.starts_at)
    ):
        parser.error("Укажите будущие --starts-at и --ends-at по порядку и со смещением.")
    os.umask(0o077)
    try:
        account = verify_platform()
        CONFIG.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = CONFIG.lstat()
        if CONFIG.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise InstallError(f"Каталог {CONFIG} должен принадлежать вам и иметь права 0700.")
        lock = os.open(CONFIG / "installer.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(lock, "r+") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise InstallError("Установщик уже запущен.") from None
            install(args, account)
    except InstallError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, EOFError) as exc:
        print(
            f"Установка прервана ({type(exc).__name__}). Проверьте файлы и права и повторите запуск.",
            file=sys.stderr,
        )
        return 1
    except KeyboardInterrupt:
        print(
            "\nУстановка прервана. Повторный запуск использует сохранённые настройки.",
            file=sys.stderr,
        )
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
