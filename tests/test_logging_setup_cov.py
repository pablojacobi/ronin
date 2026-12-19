from __future__ import annotations

import logging

from ronin import logging_setup
from ronin.logging_setup import configure_logging, reset_logging


def test_chmod_failure_is_ignored(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        logging_setup.os,
        "chmod",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("denied")),
    )
    try:
        configure_logging(tmp_path / "data")
        handler = logging.getLogger().handlers[-1]
        assert getattr(handler, "_ronin", False)
    finally:
        reset_logging()
