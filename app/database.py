import os
from urllib.parse import parse_qs, unquote, urlsplit

import asyncpg

from app.config import get_database_settings


def require_verified_database_url(dsn: str) -> None:
    try:
        url = urlsplit(dsn)
        options = parse_qs(url.query, keep_blank_values=True)
        authority = url.netloc.rsplit("@", 1)[-1]
        if url.scheme not in {"postgresql", "postgres"} or url.netloc.count("@") > 1:
            raise ValueError
        requested = options.get("host", [os.environ.get("PGHOST", "")])
        addresses = [
            unquote(urlsplit(f"//{entry}").hostname or "") if not entry.startswith("/") else entry
            for entry in (authority or requested[0]).split(",")
        ]
        mode = options.get("sslmode", [os.environ.get("PGSSLMODE", "")])
    except ValueError:
        raise ValueError("Некорректный адрес PostgreSQL.") from None
    local = {"", "localhost", "127.0.0.1", "::1"}
    if (
        len(requested) != 1
        or "hostaddr" in options
        or os.environ.get("PGHOSTADDR")
        or "service" in options
        or os.environ.get("PGSERVICE")
    ):
        raise ValueError("Укажите PostgreSQL через host или локальный сокет.")
    if any(host not in local and not host.startswith("/") for host in addresses) and mode != [
        "verify-full"
    ]:
        raise ValueError(
            "Для удалённого PostgreSQL укажите sslmode=verify-full и доверенный sslrootcert."
        )


async def create_pool(
    *,
    database_url: str | None = None,
    min_size: int | None = None,
    max_size: int | None = None,
    application_name: str = "telegram_quiz_bot",
) -> asyncpg.Pool:
    if database_url is None:
        settings = get_database_settings()
        database_url = settings.database_url
        min_size = min_size or settings.db_pool_min_size
        max_size = max_size or settings.db_pool_max_size
    else:
        min_size = min_size or 5
        max_size = max_size or 30

    require_verified_database_url(database_url)
    return await asyncpg.create_pool(
        dsn=database_url,
        min_size=min_size,
        max_size=max_size,
        command_timeout=10,
        server_settings={"application_name": application_name},
    )
