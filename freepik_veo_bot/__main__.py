"""Entrypoint: ``python -m freepik_veo_bot``."""

from __future__ import annotations

import logging

from .bot import build_application
from .config import Settings


def main() -> None:
    settings = Settings.from_env()
    logging.basicConfig(
        level=getattr(logging, settings.log_level, logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("telegram").setLevel(logging.INFO)

    app = build_application(settings)
    app.run_polling(close_loop=False)


if __name__ == "__main__":
    main()
