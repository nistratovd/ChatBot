"""Provision PostgreSQL roles and deploy the HTTPS panel using server variables."""

import argparse
import ipaddress
import os
import re
import ssl
import sys
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from app.web import acme

AUTH_SETUP_DSN = "WEB_AUTH_OWNER_DSN"
QUIZ_BOOTSTRAP_DSN = "WEB_QUIZ_BOOTSTRAP_DSN"
PRIVILEGED_VARIABLES = (
    "WEB_BOOTSTRAP_DSN",
    AUTH_SETUP_DSN,
    QUIZ_BOOTSTRAP_DSN,
    "WEB_ADMIN_USERNAME",
    "WEB_ADMIN_PASSWORD_FILE",
    "WEB_OTP_OUTPUT",
)
QUIZ_TABLES = (
    "questions",
    "answer_options",
    "quiz_attempts",
    "user_answers",
    "successful_users",
    "bot_chat_messages",
    "quiz_allowed_users",
)
ROOT = Path(__file__).resolve().parents[2]
ROLE_NAME = re.compile(r"[a-z_][a-z_0-9]{0,62}")


class DeployError(Exception):
    pass


def read_dsn(variable, *, create_role=False):
    try:
        options = conninfo_to_dict(os.environ[variable])
    except (KeyError, ValueError, psycopg.Error):
        raise DeployError(f"Укажите корректный DSN в {variable}.") from None
    if not all(options.get(key) for key in ("host", "dbname", "user")):
        raise DeployError(f"Укажите host, dbname и user в {variable}.")
    if (
        options.get("service")
        or options.get("hostaddr")
        or options.get("options")
        or "," in options["host"]
    ):
        raise DeployError(f"Укажите один адрес PostgreSQL напрямую в {variable}.")
    if create_role and (not options.get("password") or not ROLE_NAME.fullmatch(options["user"])):
        raise DeployError(f"Укажите пароль и имя роли из строчных букв, цифр и _ в {variable}.")
    host = options["host"]
    remote = host not in {"localhost", "127.0.0.1", "::1"} and not host.startswith("/")
    if remote and (options.get("sslmode") != "verify-full" or not options.get("sslrootcert")):
        raise DeployError(f"Для удалённого {variable} задайте sslmode=verify-full и sslrootcert.")
    options.setdefault("connect_timeout", "5")
    return options


def endpoint(dsn):
    return dsn["host"], dsn.get("port", "5432")


def connect(dsn, *, database=None, autocommit=False):
    options = dict(dsn)
    if database is not None:
        options["dbname"] = database
    return psycopg.connect(make_conninfo(**options), autocommit=autocommit)


def ensure_role(connection, spec):
    name = spec["user"]
    role = connection.execute(
        """
        SELECT rolcanlogin, rolvaliduntil IS NULL OR rolvaliduntil > now(),
               rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls,
               EXISTS (SELECT 1 FROM pg_auth_members WHERE member = r.oid)
        FROM pg_roles r WHERE rolname = %s
        """,
        (name,),
    ).fetchone()
    if role is None:
        connection.execute(
            sql.SQL(
                "CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                "NOREPLICATION NOBYPASSRLS PASSWORD {}"
            ).format(
                sql.Identifier(name),
                sql.Literal(spec["password"]),
            )
        )
    elif role != (True, True, False, False):
        raise DeployError(f"Роль {name} уже существует и не подходит для изолированного доступа.")


def database_owner(connection, name):
    row = connection.execute(
        "SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = %s",
        (name,),
    ).fetchone()
    return row[0] if row else None


def database_grant(connection, database, role):
    connection.execute(
        sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
            sql.Identifier(database),
            sql.Identifier(role),
        )
    )


def apply_grants(connection, file, role):
    template = (ROOT / "app/web/sql" / file).read_text(encoding="utf-8")
    connection.execute(template.replace(':"web_role"', sql.Identifier(role).as_string(connection)))


def provision_auth(connection, owner, runtime):
    database = owner["dbname"]
    current_owner = database_owner(connection, database)
    if current_owner and current_owner != owner["user"]:
        raise DeployError("База авторизации уже существует и принадлежит другой роли.")
    ensure_role(connection, owner)
    ensure_role(connection, runtime)
    if current_owner is None:
        connection.execute(
            sql.SQL("CREATE DATABASE {} OWNER {}").format(
                sql.Identifier(database),
                sql.Identifier(owner["user"]),
            )
        )
    connection.execute(
        sql.SQL("REVOKE CONNECT, TEMPORARY ON DATABASE {} FROM PUBLIC").format(
            sql.Identifier(database)
        ),
    )
    database_grant(connection, database, runtime["user"])


def check_quiz_schema(connection):
    missing = connection.execute(
        "SELECT name FROM unnest(%s::text[]) AS t(name) "
        "WHERE to_regclass('public.' || name) IS NULL",
        (list(QUIZ_TABLES),),
    ).fetchall()
    if missing:
        raise DeployError("Схема квиза отсутствует. Укажите действующую базу Telegram-бота.")


def provision_quiz(connection, database, runtime):
    database_grant(connection, database, runtime["user"])
    connection.execute("SET LOCAL search_path TO pg_catalog, public")
    (schema_owner,) = connection.execute(
        "SELECT pg_get_userbyid(relowner) FROM pg_class WHERE oid='public.questions'::regclass",
    ).fetchone()
    connection.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(schema_owner)))
    for filename in (
        "002_telegram_access.sql",
        "003_quiz_schedule.sql",
        "004_draw_publication.sql",
        "005_round_archive.sql",
        "006_question_media.sql",
        "007_participant_statistics.sql",
    ):
        migration = ROOT / "app/sql" / filename
        connection.execute(migration.read_text(encoding="utf-8"))
    connection.execute("RESET ROLE")
    apply_grants(connection, "grant_quiz.sql", runtime["user"])
    if os.environ.get("WEB_ALLOW_RESET") == "1":
        apply_grants(connection, "grant_reset.sql", runtime["user"])
    else:
        connection.execute(
            sql.SQL(
                "REVOKE DELETE ON quiz_attempts, user_answers, successful_users, bot_chat_messages, quiz_draw_result FROM {}; "
                "REVOKE INSERT ON quiz_round_archive, quiz_round_archive_entries FROM {}",
            ).format(sql.Identifier(runtime["user"]), sql.Identifier(runtime["user"])),
        )


def admin_options():
    names = ("WEB_ADMIN_USERNAME", "WEB_ADMIN_PASSWORD_FILE", "WEB_OTP_OUTPUT")
    values = tuple(os.environ.get(name) for name in names)
    if any(values) and not all(values):
        raise DeployError(
            "Задайте вместе WEB_ADMIN_USERNAME, WEB_ADMIN_PASSWORD_FILE и WEB_OTP_OUTPUT."
        )
    return values if all(values) else None


def enroll_admin(call_command, admin):
    from django.contrib.auth import get_user_model
    from django_otp.plugins.otp_totp.models import TOTPDevice

    username, password_file, output = admin
    user = get_user_model().objects.filter(username=username).first()
    if user is not None:
        if (
            not user.is_active
            or not user.is_staff
            or not user.has_usable_password()
            or not TOTPDevice.objects.filter(user=user, confirmed=True).exists()
        ):
            raise DeployError(
                "Указанный администратор уже существует без рабочего доступа. Проверьте его вручную."
            )
        print("Администратор уже настроен.")
        return
    call_command(
        "enroll_web_admin",
        username,
        create=True,
        password_file=Path(password_file),
        output=Path(output),
    )


def migrate(owner, admin):
    import django
    from django.core.management import call_command

    runtime_url = os.environ["WEB_AUTH_DSN"]
    os.environ["WEB_AUTH_DSN"] = make_conninfo(**owner)
    os.environ["DJANGO_SETTINGS_MODULE"] = "app.web.settings"
    try:
        django.setup()
        call_command("migrate", database="default", interactive=False)
        if admin:
            enroll_admin(call_command, admin)
    finally:
        os.environ["WEB_AUTH_DSN"] = runtime_url
        from django.db import connections

        connections.close_all()


def verify_runtime(auth, quiz):
    checks = [
        (auth, ("public.auth_user", "public.django_session")),
        (
            quiz,
            (
                "public.questions",
                "public.quiz_allowed_users",
                "public.quiz_access_settings",
                "public.quiz_telegram_chats",
                "public.quiz_run_settings",
                "public.quiz_draw_result",
                "public.quiz_round_archive",
                "public.quiz_round_archive_entries",
            ),
        ),
    ]
    for dsn, tables in checks:
        with connect(dsn) as connection:
            create_allowed = connection.execute(
                "SELECT has_schema_privilege(current_user, 'public', 'CREATE') OR "
                "has_database_privilege(current_user, current_database(), 'CREATE')",
            ).fetchone()[0]
            if create_allowed:
                raise DeployError(
                    f"Роль {dsn['user']} может создавать объекты БД. Ограничьте её права."
                )
            elevated = connection.execute(
                """
                SELECT current_user <> session_user
                       OR rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls
                       OR EXISTS (SELECT 1 FROM pg_auth_members WHERE member = r.oid)
                       OR EXISTS (
                           SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                           WHERE c.relowner = r.oid AND n.nspname = 'public'
                       )
                FROM pg_roles r WHERE rolname = session_user
                """
            ).fetchone()[0]
            if elevated:
                raise DeployError(
                    f"Рабочая роль {dsn['user']} имеет лишние права или владеет объектами."
                )
            for table in tables:
                connection.execute(
                    sql.SQL("SELECT 1 FROM {} LIMIT 0").format(
                        sql.Identifier(*table.split(".")),
                    )
                )


def provision(auth, quiz):
    bootstrap = read_dsn("WEB_BOOTSTRAP_DSN")
    owner = read_dsn(AUTH_SETUP_DSN, create_role=True)
    quiz_bootstrap = (
        read_dsn(QUIZ_BOOTSTRAP_DSN) if os.environ.get(QUIZ_BOOTSTRAP_DSN) else bootstrap
    )
    admin = admin_options()
    if not endpoint(bootstrap) == endpoint(owner) == endpoint(auth):
        raise DeployError("Все DSN для базы авторизации должны вести на один сервер PostgreSQL.")
    if endpoint(quiz_bootstrap) != endpoint(quiz):
        raise DeployError("Укажите WEB_QUIZ_BOOTSTRAP_DSN для сервера базы квиза.")
    if owner["dbname"] != auth["dbname"] or auth["dbname"] == bootstrap["dbname"]:
        raise DeployError("Для авторизации укажите отдельную базу в обоих DSN.")
    if endpoint(auth) == endpoint(quiz) and auth["dbname"] == quiz["dbname"]:
        raise DeployError("У авторизации и квиза должны быть разные базы.")
    roles = {owner["user"], auth["user"], quiz["user"]}
    if len(roles) != 3 or roles.intersection({bootstrap["user"], quiz_bootstrap["user"]}):
        raise DeployError(
            "Задайте отдельные роли владельца, рабочих подключений и учетной записи установки."
        )

    passwords = {role["password"] for role in (owner, auth, quiz)}
    if len(passwords) != 3 or "REPLACE_ME" in passwords:
        raise DeployError("Задайте разные пароли для трёх ролей приложения.")

    print("Проверяю базы PostgreSQL и готовлю роли.", flush=True)
    with connect(bootstrap, autocommit=True) as control:
        control.execute("SELECT pg_advisory_lock(75182, 2)")
        with connect(quiz_bootstrap, database=quiz["dbname"]) as quiz_owner:
            check_quiz_schema(quiz_owner)
            quiz_owner_name = database_owner(quiz_owner, quiz["dbname"])
            if quiz_owner_name == quiz["user"]:
                raise DeployError("Рабочая роль квиза не должна владеть базой.")
            ensure_role(quiz_owner, quiz)
            provision_quiz(quiz_owner, quiz["dbname"], quiz)
        provision_auth(control, owner, auth)
        migrate(owner, admin)
        with connect(owner) as auth_owner:
            auth_owner.execute("SET LOCAL search_path TO pg_catalog, public")
            apply_grants(auth_owner, "grant_auth.sql", auth["user"])
    print("Миграции и выдача прав завершены.", flush=True)


def gunicorn_args(*, auto_https=False):
    bind = os.environ.get("WEB_BIND", "127.0.0.1:8443")
    try:
        host, port = bind.rsplit(":", 1)
        address = ipaddress.ip_address(host.strip("[]"))
        expected_bind = (
            f"[{address}]:{int(port)}" if address.version == 6 else f"{address}:{int(port)}"
        )
        if not 0 < int(port) <= 65535 or bind != expected_bind:
            raise ValueError
    except ValueError:
        raise DeployError(
            "Задайте WEB_BIND как IP-адрес и порт, например 127.0.0.1:8443."
        ) from None
    proxy = auto_https or os.environ.get("WEB_TRUST_PROXY") == "1"
    cert = os.environ.get("WEB_TLS_CERT")
    key = os.environ.get("WEB_TLS_KEY")
    args = ["-c", str(ROOT / "app/web/gunicorn.conf.py"), "--bind", bind]
    if bool(cert) != bool(key):
        raise DeployError("Задайте вместе WEB_TLS_CERT и WEB_TLS_KEY.")
    if not cert:
        if not proxy or not address.is_loopback:
            raise DeployError("Укажите файлы TLS или настройте HTTPS-прокси и bind на loopback.")
    else:
        if proxy and not address.is_loopback:
            raise DeployError("За HTTPS-прокси Gunicorn должен слушать loopback.")
        try:
            ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(cert, key, password=lambda: "")
        except (OSError, ValueError):
            raise DeployError(
                "Проверьте сертификат и соответствующий незашифрованный TLS-ключ."
            ) from None
        args.extend(("--certfile", cert, "--keyfile", key))
    return [*args, "app.web.wsgi:application"]


def main():
    from django.core.exceptions import ImproperlyConfigured
    from django.core.management import CommandError
    from django.db import DatabaseError

    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("deploy", "setup", "serve"))
    action = parser.parse_args().action
    try:
        if len(os.environ.get("WEB_SECRET_KEY", "")) < 50:
            raise DeployError("Задайте постоянный WEB_SECRET_KEY длиной от 50 символов.")
        acme_config = acme.AcmeConfig.from_env() if action != "setup" else None
        args = gunicorn_args(auto_https=acme_config is not None) if action != "setup" else []
        auth = read_dsn("WEB_AUTH_DSN", create_role=action != "serve")
        quiz = read_dsn("WEB_QUIZ_DSN", create_role=action != "serve")
        if action != "serve":
            provision(auth, quiz)
        verify_runtime(auth, quiz)
        print("Рабочие подключения проверены.", flush=True)
        if action != "setup":
            clean_env = {
                name: value
                for name, value in os.environ.items()
                if name not in PRIVILEGED_VARIABLES
            }
            command = [sys.executable, "-m", "gunicorn", *args]
            if acme_config:
                acme.serve(
                    acme_config, os.environ.get("WEB_BIND", "127.0.0.1:8443"), command, clean_env
                )
            else:
                os.execve(sys.executable, command, clean_env)
    except (DeployError, acme.AcmeError, CommandError, ImproperlyConfigured) as exc:
        sys.exit(str(exc))
    except (psycopg.Error, DatabaseError) as exc:
        cause = exc.__cause__ or exc
        state = getattr(cause, "sqlstate", None) or "нет"
        sys.exit(
            f"Ошибка PostgreSQL (SQLSTATE {state}). Проверьте параметры подключения и права установки."
        )


if __name__ == "__main__":
    main()
