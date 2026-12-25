"""Modo demo: rechazos, clientes falsos y arranque."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from ronin.db import Database
from ronin.demo import (
    DEMO_MARKER,
    JOB_RAG,
    DemoError,
    DemoHttp,
    DemoUpwork,
    assert_demo_fakes,
    build_demo_settings,
    create_demo_service,
    make_demo_handler,
    prepare_demo_dirs,
    push_demo_jobs,
    read_demo_chat_id,
    read_demo_token,
    reset_demo_leads,
    run_demo,
)
from ronin.service import ServiceError
from tests.conftest import FakeNotifier, build_env

CHAT_ID = 424242


def _settings(tmp_path):
    config_dir = tmp_path / "demo-config"
    data_dir = tmp_path / "demo-data"
    prepare_demo_dirs(config_dir, data_dir)
    (config_dir / "telegram_token").write_text("123:demo-token", encoding="utf-8")
    (config_dir / "ronin.yaml").write_text(
        f"mode: live\ntelegram_chat_id: {CHAT_ID}\n", encoding="utf-8"
    )
    return build_demo_settings(config_dir, data_dir)


def test_prepare_fails_when_a_demo_asset_is_missing(tmp_path, monkeypatch) -> None:
    exists = Path.exists
    monkeypatch.setattr(
        Path,
        "exists",
        lambda path, **kw: path.name != "ronin.demo.yaml" and exists(path, **kw),
    )

    with pytest.raises(DemoError, match="Falta el archivo de demo"):
        prepare_demo_dirs(tmp_path / "config", tmp_path / "data")
    assert not (tmp_path / "config" / "ronin.yaml").exists()


@pytest.mark.parametrize(
    "content", ["telegram_chat_id: abc\n", "- una lista\n", "", "mode: live\n"]
)
def test_chat_id_must_be_numeric(tmp_path, content) -> None:
    (tmp_path / "ronin.yaml").write_text(content, encoding="utf-8")
    with pytest.raises(DemoError, match="telegram_chat_id debe ser numérico"):
        read_demo_chat_id(tmp_path)


def test_chat_id_needs_the_config_file(tmp_path) -> None:
    with pytest.raises(DemoError, match="ronin.yaml"):
        read_demo_chat_id(tmp_path)


def test_token_must_exist_and_not_be_blank(tmp_path) -> None:
    with pytest.raises(DemoError, match="BotFather"):
        read_demo_token(tmp_path)
    (tmp_path / "telegram_token").write_text(" \n", encoding="utf-8")
    with pytest.raises(DemoError, match="está vacío"):
        read_demo_token(tmp_path)


def test_run_demo_exits_with_the_configuration_problem(tmp_path) -> None:
    with pytest.raises(SystemExit, match="BotFather"):
        run_demo(tmp_path / "config", tmp_path / "data")


def test_fresh_service_wipes_demo_leads_and_reused_one_keeps_them(tmp_path) -> None:
    settings = _settings(tmp_path)
    first = create_demo_service(settings, notifier=FakeNotifier())
    asyncio.run(push_demo_jobs(first))
    key = settings.data_key_path.read_bytes()
    first.db.close()

    reused = create_demo_service(settings, notifier=FakeNotifier(), fresh=False)
    assert reused.db.find_lead("upwork", JOB_RAG) is not None
    reused.db.close()

    fresh = create_demo_service(settings, notifier=FakeNotifier())
    assert fresh.db.find_lead("upwork", JOB_RAG) is None
    assert settings.data_key_path.read_bytes() == key


def test_fresh_service_refuses_to_wipe_without_marker(tmp_path) -> None:
    settings = _settings(tmp_path)
    Database(settings.db_path).close()
    (settings.data_dir / DEMO_MARKER).unlink()

    with pytest.raises(DemoError, match="no borra"):
        create_demo_service(settings)
    assert settings.db_path.exists()


def test_default_notifier_prints(tmp_path, capsys) -> None:
    service = create_demo_service(_settings(tmp_path))
    result = asyncio.run(service.notifier.send("hola demo"))
    assert result is None
    assert "hola demo" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("attribute", "message"),
    [
        ("llm", "LLM falso"),
        ("smtp_factory", "SMTP falso"),
        ("http", "HTTP falso"),
        ("sources", "fuentes externas"),
    ],
)
def test_demo_guard_rejects_each_real_dependency(tmp_path, attribute, message) -> None:
    service = create_demo_service(_settings(tmp_path))
    setattr(service, attribute, {"x": object()} if attribute == "sources" else object())
    with pytest.raises(DemoError, match=message):
        assert_demo_fakes(service)


def test_demo_smtp_and_http_refuse_any_network(tmp_path) -> None:
    service = create_demo_service(_settings(tmp_path))
    with pytest.raises(DemoError, match="no envía correo"):
        service.smtp_factory("smtp.example.com", 587)

    async def scenario() -> None:
        http = DemoHttp()
        with pytest.raises(DemoError, match="peticiones de red"):
            await http.get_text("https://example.com")
        with pytest.raises(DemoError, match="peticiones de red"):
            await http.transport.handle_async_request(
                httpx.Request("GET", "https://example.com")
            )

    asyncio.run(scenario())


def test_demo_upwork_answers_locally() -> None:
    async def scenario() -> None:
        upwork = DemoUpwork()
        assert await upwork.list_accounts() == {"accounts": []}
        rows = await upwork.smart_search({})
        assert JOB_RAG in [row["id"] for row in rows]
        assert upwork.find_calls == 1
        assert (await upwork.get_job(JOB_RAG))["id"] == JOB_RAG
        with pytest.raises(ServiceError, match="synthetic jobs"):
            await upwork.get_job("otro")
        assert await upwork.list_proposals() == []
        assert await upwork.proposals_page() == ([], None)
        assert await upwork.get_room("p1") == []
        assert await upwork.list_invitations() == []
        assert (await upwork.invitations_page())["items"] == []
        assert await upwork.dashboard() == {}
        assert await upwork.get_preview("proposal", "p-9") == {
            "preview_id": "p-9",
            "status": "ready",
        }

    asyncio.run(scenario())


def test_reset_refuses_a_production_service(tmp_path) -> None:
    env = build_env(tmp_path)
    with pytest.raises(DemoError, match="base de demo"):
        reset_demo_leads(env.service)


def test_demo_command_reports_a_failure(tmp_path) -> None:
    settings = _settings(tmp_path)
    notifier = FakeNotifier()
    service = create_demo_service(settings, notifier=notifier)
    service.db.close()
    handler = make_demo_handler(settings, service, notifier)
    update = SimpleNamespace(effective_chat=SimpleNamespace(id=CHAT_ID))

    asyncio.run(handler(update, None))

    assert notifier.messages[-1] == "Could not generate the demo: ProgrammingError."
    assert not any("ready" in text for text in notifier.messages)
