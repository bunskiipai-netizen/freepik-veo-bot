"""Runtime configuration loaded from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from dotenv import load_dotenv


def _split_ids(raw: str) -> set[int]:
    ids: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            ids.add(int(part))
        except ValueError:
            continue
    return ids


@dataclass(frozen=True)
class Settings:
    telegram_bot_token: str
    admin_user_ids: frozenset[int] = field(default_factory=frozenset)
    shared_freepik_api_key: str | None = None
    db_path: str = "data/bot.sqlite3"
    log_level: str = "INFO"
    poll_interval: float = 5.0
    poll_timeout: float = 600.0

    @classmethod
    def from_env(cls) -> Settings:
        load_dotenv()

        token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        if not token:
            raise RuntimeError("TELEGRAM_BOT_TOKEN is not set")

        shared_key = os.environ.get("FREEPIK_API_KEY", "").strip() or None

        return cls(
            telegram_bot_token=token,
            admin_user_ids=frozenset(_split_ids(os.environ.get("ADMIN_USER_IDS", ""))),
            shared_freepik_api_key=shared_key,
            db_path=os.environ.get("DB_PATH", "data/bot.sqlite3"),
            log_level=os.environ.get("LOG_LEVEL", "INFO").upper(),
            poll_interval=float(os.environ.get("POLL_INTERVAL", "5")),
            poll_timeout=float(os.environ.get("POLL_TIMEOUT", "600")),
        )
