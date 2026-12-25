from __future__ import annotations

import logging
import stat

from ronin.logging_setup import configure_logging, reset_logging
from tests.conftest import (
    build_env,
    draft_payload,
    job_raw,
    score_payload,
    use_upwork,
)


def _ronin_handlers() -> list[logging.Handler]:
    return [h for h in logging.getLogger().handlers if getattr(h, "_ronin", False)]


def test_logging_rotates_at_midnight_and_keeps_14_days(tmp_path) -> None:
    data_dir = tmp_path / "data"
    try:
        configure_logging(data_dir, "Etc/GMT+3")
        handlers = _ronin_handlers()
        stream = next(h for h in handlers if not isinstance(h, logging.FileHandler))
        file_handler = next(h for h in handlers if isinstance(h, logging.FileHandler))

        assert stream.level == logging.INFO
        assert file_handler.backupCount == 14
        assert file_handler.when.lower() == "midnight"
        expected_zone = "Etc/GMT+3"
        assert file_handler.timezone.key == expected_zone
        assert file_handler.baseFilename == str(data_dir / "logs" / "ronin.log")
        assert stat.S_IMODE((data_dir / "logs").stat().st_mode) == 0o700
        assert stat.S_IMODE((data_dir / "logs" / "ronin.log").stat().st_mode) == 0o600
        for name in ("httpx", "httpx2", "mcp", "telegram"):
            assert logging.getLogger(name).level == logging.WARNING
    finally:
        reset_logging()


def test_noisy_loggers_do_not_emit_info(tmp_path, caplog) -> None:
    try:
        configure_logging(tmp_path / "data")
        caplog.set_level(logging.INFO)
        for name in ("httpx2", "mcp.client.session"):
            logging.getLogger(name).info("ruido de prueba")
        assert "ruido de prueba" not in caplog.text
    finally:
        reset_logging()


async def test_full_fake_run_logs_events_not_content(tmp_path) -> None:
    env = use_upwork(build_env(tmp_path))
    env.settings.telegram_bot_token = "fake-test"
    env.settings.telegram_chat_id = 987654321
    title = "Titulo Unico Del Job"
    description = "Descripcion unica y confidencial del cliente."
    country = "PaisSecreto"
    cover_letter = "Carta secreta unica que no debe quedar en logs."
    env.llm.draft_data = draft_payload(cover_letter=cover_letter)
    env.mcp.responses[("find_jobs", "search")] = {
        "jobs": [job_raw(title=title, description=description, client_country=country)]
    }
    try:
        configure_logging(env.settings.data_dir)
        await env.service.search_query("python")
        lead = env.db.list_leads()[0]
        await env.service.prepare(lead.id, 42)
        await env.service.confirm(lead.id, 42)

        discard_text = "Motivo del LLM unico que no debe quedar en logs."
        env.llm.score_data = score_payload(discard_reason=discard_text)
        env.mcp.responses[("find_jobs", "search")] = {
            "jobs": [job_raw(id="5555555555", title="Otro Titulo Unico")]
        }
        await env.service.search_query("segunda")

        log = (env.settings.data_dir / "logs" / "ronin.log").read_text(encoding="utf-8")
        assert "busqueda query=python encontrados=1" in log
        assert "puntaje lead=" in log
        assert "estado new -> scored" in log
        assert "envio dry-run" in log
        assert "motivo=puntaje" in log
        for secret in (
            title,
            description,
            country,
            cover_letter,
            discard_text,
            "Otro Titulo Unico",
        ):
            assert secret not in log
        assert "fake-test" not in log
        assert "987654321" not in log
    finally:
        reset_logging()
        env.db.close()
