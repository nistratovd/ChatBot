"""Run Caddy as the panel's HTTPS gateway and ACME client."""

import os
import re
import shutil
import signal
import subprocess
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event

from app.web.question_media import (
    MAX_QUESTION_IMPORT_REQUEST_BYTES,
    MAX_QUESTION_REQUEST_BYTES,
    QUESTION_EDITOR_PATH,
    QUESTION_IMPORT_PATH,
    QUESTION_MULTIPART_PATH,
)

LE_DIRECTORY = "https://acme-v02.api.letsencrypt.org/directory"
DOMAIN = re.compile(
    r"(?=.{1,253}\Z)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])"
)
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+")


class AcmeError(Exception):
    pass


@dataclass(frozen=True)
class AcmeConfig:
    domain: str
    email: str
    caddy: str
    data_dir: Path

    @classmethod
    def from_env(cls):
        domain = os.environ.get("WEB_ACME_DOMAIN", "").strip().lower()
        email = os.environ.get("WEB_ACME_EMAIL", "").strip()
        data_dir = os.environ.get("WEB_ACME_DATA_DIR")
        if not (domain or email or data_dir):
            return None
        if not DOMAIN.fullmatch(domain) or not EMAIL.fullmatch(email):
            raise AcmeError("Задайте публичный домен в WEB_ACME_DOMAIN и email в WEB_ACME_EMAIL.")
        if os.environ.get("WEB_TLS_CERT") or os.environ.get("WEB_TLS_KEY"):
            raise AcmeError("Для Let’s Encrypt уберите WEB_TLS_CERT и WEB_TLS_KEY.")
        caddy = shutil.which("caddy")
        if not caddy:
            raise AcmeError("Установите Caddy 2.10 или новее и добавьте caddy в PATH.")
        directory = Path(data_dir) if data_dir else Path.home() / ".local/share/quizbot-caddy"
        if not directory.is_absolute():
            raise AcmeError("Задайте абсолютный путь в WEB_ACME_DATA_DIR.")
        return cls(domain, email, caddy, directory)

    def caddyfile(self, bind):
        return f"""{{
    admin off
    persist_config off
}}
{self.domain} {{
    tls {{
        issuer acme {{
            dir {LE_DIRECTORY}
            email {self.email}
        }}
    }}
    @question_upload {{
        method POST
        path_regexp {QUESTION_EDITOR_PATH}
    }}
    @question_import {{
        method POST
        path {QUESTION_IMPORT_PATH}
    }}
    @ordinary_request {{
        not {{
            method POST
            path_regexp {QUESTION_MULTIPART_PATH}
        }}
    }}
    request_body @question_upload {{
        max_size {MAX_QUESTION_REQUEST_BYTES}
    }}
    request_body @question_import {{
        max_size {MAX_QUESTION_IMPORT_REQUEST_BYTES}
    }}
    request_body @ordinary_request {{
        max_size 270000
    }}
    reverse_proxy {bind} {{
        header_up X-Forwarded-Proto https
        header_up X-Quiz-Client-IP {{http.request.remote.host}}
    }}
}}
"""

    def app_environment(self, env):
        hosts = env.get("WEB_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",")
        if self.domain not in hosts:
            hosts.append(self.domain)
        return {**env, "WEB_ALLOWED_HOSTS": ",".join(hosts), "WEB_TRUST_PROXY": "1"}

    def caddy_environment(self):
        try:
            self.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            info = self.data_dir.stat()
        except OSError:
            raise AcmeError("Не удалось подготовить каталог WEB_ACME_DATA_DIR.") from None
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise AcmeError(
                "WEB_ACME_DATA_DIR должен принадлежать пользователю службы и иметь права 0700."
            )
        names = (
            "HOME",
            "PATH",
            "TMPDIR",
            "SSL_CERT_FILE",
            "SSL_CERT_DIR",
            "HTTPS_PROXY",
            "HTTP_PROXY",
            "NO_PROXY",
            "https_proxy",
            "http_proxy",
            "no_proxy",
        )
        env = {name: os.environ[name] for name in names if name in os.environ}
        return {**env, "XDG_DATA_HOME": str(self.data_dir), "XDG_CONFIG_HOME": str(self.data_dir)}


def supervise(commands):
    stopped = Event()

    def stop(_signum, _frame):
        stopped.set()

    signals = (signal.SIGTERM, signal.SIGINT)
    handlers = {signum: signal.signal(signum, stop) for signum in signals}
    children = []
    try:
        for label, command, env in commands:
            children.append((label, subprocess.Popen(command, env=env)))
        while not stopped.wait(0.25):
            for label, child in children:
                if (status := child.poll()) is not None:
                    raise AcmeError(
                        f"{label} завершился с кодом {status}. Проверьте журнал запуска."
                    )
    finally:
        for _, child in children:
            if child.poll() is None:
                child.terminate()
        for _, child in children:
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        for signum, handler in handlers.items():
            signal.signal(signum, handler)


def serve(config, bind, app_command, app_env):
    caddy_env = config.caddy_environment()
    with TemporaryDirectory(prefix="quizbot-caddy-") as temp:
        caddyfile = Path(temp) / "Caddyfile"
        caddyfile.write_text(config.caddyfile(bind), encoding="utf-8")
        options = ("--config", str(caddyfile), "--adapter", "caddyfile")
        try:
            subprocess.run([config.caddy, "validate", *options], env=caddy_env, check=True)
        except subprocess.CalledProcessError:
            raise AcmeError("Caddy не принял конфигурацию HTTPS. Проверьте версию Caddy.") from None
        print(
            f"Caddy получает и продлевает сертификат Let’s Encrypt для {config.domain}.", flush=True
        )
        supervise(
            (
                ("Gunicorn", app_command, config.app_environment(app_env)),
                ("Caddy", [config.caddy, "run", *options], caddy_env),
            )
        )
