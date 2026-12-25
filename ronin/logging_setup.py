"""Logging de Ronin: consola y archivo diario con 14 días de retención."""

from __future__ import annotations

import logging
from collections.abc import Iterable
from datetime import datetime, timedelta
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from zoneinfo import ZoneInfo

from .private_files import private_dir, private_opener
from .redact import redact
from .zone import local_zone

FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
DATEFMT = "%Y-%m-%dT%H:%M:%S%z"
BACKUP_DAYS = 14
NOISY_LOGGERS = ("httpx", "httpx2", "httpcore", "mcp", "telegram")


class RedactingFormatter(logging.Formatter):
    """Tapa los secretos en la línea ya armada, tracebacks y causas incluidos."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__(FORMAT, datefmt=DATEFMT)
        self.secrets = frozenset(secrets)

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record), self.secrets)


class DailyRotatingFileHandler(TimedRotatingFileHandler):
    """Rota a medianoche en la zona configurada y crea cada archivo en 600."""

    def __init__(self, filename: str, *, timezone: str, backup_count: int) -> None:
        self.timezone = ZoneInfo(timezone)
        super().__init__(
            filename,
            when="midnight",
            interval=1,
            backupCount=backup_count,
            encoding="utf-8",
        )

    def computeRollover(self, currentTime: int) -> int:
        current = datetime.fromtimestamp(currentTime, self.timezone)
        next_midnight = (current + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        return int(next_midnight.timestamp())

    def _open(self):
        return open(
            self.baseFilename,
            self.mode,
            encoding=self.encoding,
            errors=self.errors,
            opener=private_opener,
        )


def configure_logging(
    data_dir: Path,
    timezone: str | None = None,
    *,
    level: int = logging.INFO,
    secrets: Iterable[str] = (),
) -> None:
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, "_ronin", False):
            root.removeHandler(handler)
            handler.close()

    formatter = RedactingFormatter(secrets)

    stream = logging.StreamHandler()
    stream.setLevel(level)
    stream.setFormatter(formatter)
    stream._ronin = True
    root.addHandler(stream)

    log_dir = Path(data_dir) / "logs"
    private_dir(log_dir)

    file_handler = DailyRotatingFileHandler(
        str(log_dir / "ronin.log"),
        timezone=timezone or local_zone()[0],
        backup_count=BACKUP_DAYS,
    )
    file_handler.setLevel(level)
    file_handler.setFormatter(formatter)
    file_handler._ronin = True
    root.addHandler(file_handler)

    root.setLevel(level)
    for name in NOISY_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


def reset_logging() -> None:
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, "_ronin", False):
            root.removeHandler(handler)
            handler.close()


__all__ = ["DailyRotatingFileHandler", "configure_logging", "reset_logging"]
