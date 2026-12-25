from __future__ import annotations

import asyncio
import re
import socket
from pathlib import Path
from types import SimpleNamespace

import pytest

from ronin import telegram_bot
from ronin.config import DEFAULT_CONFIG_DIR, DEFAULT_DATA_DIR, ConfigError
from ronin.demo import (
    DEMO_MARKER,
    JOB_BILLING,
    JOB_GUIDE,
    JOB_RAG,
    JOB_RECORDS,
    PLACEHOLDER_CHAT_ID,
    DemoError,
    DemoHttp,
    DemoLlm,
    any_trade_jobs,
    assert_demo_fakes,
    build_demo_application,
    build_demo_settings,
    create_demo_service,
    guard_demo_dirs,
    make_demo_handler,
    prepare_demo_dirs,
    push_demo_jobs,
    read_demo_chat_id,
    run_demo,
    synthetic_jobs,
)
from ronin.models import Lead
from ronin.portals.upwork.ratelimit import LocalRateLimit
from ronin.service import AlreadySent, LimitRefused, ServiceError, render_report
from ronin.telegram_bot import TelegramNotifier, start_text
from tests.conftest import FakeNotifier, build_env

CHAT_ID = 424242


def _first_run(config_dir: Path, data_dir: Path) -> None:
    """Los archivos del primer arranque, con el chat id ya escrito."""
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "telegram_token").write_text("123:demo-token", encoding="utf-8")
    prepare_demo_dirs(config_dir, data_dir)
    path = config_dir / "ronin.yaml"
    text = path.read_text(encoding="utf-8")
    assert str(PLACEHOLDER_CHAT_ID) in text
    path.write_text(
        text.replace(str(PLACEHOLDER_CHAT_ID), str(CHAT_ID)), encoding="utf-8"
    )


def _settings(tmp_path: Path):
    config_dir = tmp_path / "config"
    data_dir = tmp_path / "data"
    _first_run(config_dir, data_dir)
    (config_dir / "ronin.yaml").write_text(
        f"mode: live\ntelegram_chat_id: {CHAT_ID}\nproposal:\n  auto_send: false\n",
        encoding="utf-8",
    )
    return build_demo_settings(config_dir, data_dir)


def _service(tmp_path: Path):
    notifier = FakeNotifier()
    return notifier, create_demo_service(_settings(tmp_path), notifier=notifier)


SOFTWARE = re.compile(
    r"python|django|fastapi|postgres|stripe|chatbot|\brag\b|\btests?\b"
    r"|\bbug\b|webhook|software",
    re.IGNORECASE,
)


def test_the_first_demo_config_fits_any_trade(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    _first_run(config_dir, tmp_path / "data")
    settings = build_demo_settings(config_dir, tmp_path / "data")
    service = create_demo_service(settings, notifier=FakeNotifier())
    leads = asyncio.run(push_demo_jobs(service))
    assert [lead.job_id for lead in leads] == [JOB_GUIDE, JOB_RECORDS]


@pytest.mark.parametrize("extra", ["ui_language: en\n", "owner:\n  role: traducción\n"])
def test_demo_for_any_trade_goes_from_card_to_confirm(tmp_path, extra) -> None:
    settings = _settings(tmp_path)
    path = settings.config_dir / "ronin.yaml"
    path.write_text(path.read_text(encoding="utf-8") + extra, encoding="utf-8")
    settings = build_demo_settings(settings.config_dir, settings.data_dir)
    notifier = FakeNotifier()
    service = create_demo_service(settings, notifier=notifier)

    leads = asyncio.run(push_demo_jobs(service))
    assert [lead.job_id for lead in leads] == [JOB_GUIDE, JOB_RECORDS]
    for lead in leads:
        assert lead.status == "carded"
        prepared = asyncio.run(service.start_prepare(lead.id, 42))
        if lead.job_id == JOB_RECORDS:
            assert "How do you want to get paid?" in notifier.messages[-1]
            prepared = asyncio.run(
                service.prepare(lead.id, 42, payment_mode="by_milestone")
            )
        assert prepared.status == "preview_ready"
        token = next(
            data for _, data in notifier.buttons[-1][0] if data.startswith("confirm:")
        ).split(":")[2]
        sent = asyncio.run(service.confirm(lead.id, 42, preview_token=token))
        assert sent.status == "sent"
    asyncio.run(push_demo_jobs(service))
    text = "\n".join(notifier.messages)
    assert not SOFTWARE.search(text), SOFTWARE.search(text)
    email = service.llm.draft_email("", any_trade_jobs()[0], {})
    assert not SOFTWARE.search(email["body"])


def test_guard_refuses_production_dirs(tmp_path: Path) -> None:
    with pytest.raises(DemoError, match="producción"):
        guard_demo_dirs(DEFAULT_CONFIG_DIR, tmp_path / "data")
    with pytest.raises(DemoError, match="producción"):
        guard_demo_dirs(tmp_path / "config", DEFAULT_DATA_DIR)
    guard_demo_dirs(tmp_path / "config", tmp_path / "data")


def test_assert_demo_fakes_refuses_real_clients(tmp_path: Path) -> None:
    env = build_env(tmp_path)
    with pytest.raises(DemoError):
        assert_demo_fakes(env.service)


def test_demo_command_pushes_cards(tmp_path: Path) -> None:
    notifier, service = _service(tmp_path)
    assert service.settings.ui_language == "en"
    update = SimpleNamespace(effective_chat=SimpleNamespace(id=CHAT_ID))
    handler = make_demo_handler(service.settings, service, notifier)

    asyncio.run(handler(update, None))

    cards = [
        buttons
        for buttons in notifier.buttons
        if buttons and "Prepare proposal" in [label for label, _ in buttons[0]]
    ]
    assert len(cards) == 2
    assert any("Score:" in text for text in notifier.messages)
    assert service.upwork.find_calls == 1


def test_other_chat_gets_no_cards(tmp_path: Path) -> None:
    notifier, service = _service(tmp_path)
    update = SimpleNamespace(effective_chat=SimpleNamespace(id=CHAT_ID + 1))
    handler = make_demo_handler(service.settings, service, notifier)

    asyncio.run(handler(update, None))
    assert notifier.messages == []


def test_prepare_edit_confirm_without_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*args, **kwargs):
        raise AssertionError("el demo intentó abrir una conexión de red")

    monkeypatch.setattr(socket.socket, "connect", boom)
    monkeypatch.setattr(socket, "create_connection", boom)

    notifier, service = _service(tmp_path)
    leads = asyncio.run(push_demo_jobs(service))
    lead = next(item for item in leads if item.job_id == JOB_RAG)
    assert lead.status == "carded"
    assert "Score:" in notifier.messages[-1]

    prepared = asyncio.run(service.start_prepare(lead.id, 42))
    assert prepared.status == "preview_ready"
    assert len(service.upwork.preview_calls) == 1
    assert service.upwork.preview_calls[0]["cover_letter"]

    preview_buttons = notifier.buttons[-1][0]
    labels = [label for label, _ in preview_buttons]
    assert "Edit" in labels
    confirm_data = next(
        data for _, data in preview_buttons if data.startswith("confirm:")
    )
    token = confirm_data.split(":")[2]

    edited = asyncio.run(service.apply_edit(lead.id, "Hi, I can deliver this quickly."))
    assert edited.status == "carded"
    assert edited.preview_id is None
    assert edited.preview == {}
    assert "Draft updated" in notifier.messages[-1]
    with pytest.raises(ServiceError, match="most recent preview button"):
        asyncio.run(service.confirm(lead.id, 42, preview_token=token))

    prepared_again = asyncio.run(service.start_prepare(lead.id, 42))
    assert prepared_again.status == "preview_ready"
    assert len(service.upwork.preview_calls) == 2
    new_token = next(
        data for _, data in notifier.buttons[-1][0] if data.startswith("confirm:")
    ).split(":")[2]
    assert new_token != token

    sent = asyncio.run(service.confirm(lead.id, 42, preview_token=new_token))
    assert sent.status == "sent"
    assert len(service.upwork.preview_calls) == 2
    assert len(service.upwork.confirm_calls) == 1
    assert service.upwork.confirm_calls[0]["preview_id"] == "demo-preview-2"
    assert notifier.messages[-1] == "Proposal sent to Upwork."


def test_demo_path_strings_are_english(tmp_path: Path) -> None:
    notifier, service = _service(tmp_path)
    update = SimpleNamespace(effective_chat=SimpleNamespace(id=CHAT_ID))
    asyncio.run(make_demo_handler(service.settings, service, notifier)(update, None))
    lead = service.db.find_lead("upwork", JOB_RAG)
    assert lead is not None
    asyncio.run(service.start_prepare(lead.id, 42))
    asyncio.run(service.apply_edit(lead.id, "Hi, I can deliver this quickly."))
    asyncio.run(service.start_prepare(lead.id, 42))
    token = next(
        data for _, data in notifier.buttons[-1][0] if data.startswith("confirm:")
    ).split(":")[2]
    asyncio.run(service.confirm(lead.id, 42, preview_token=token))

    spanish = (
        "Preparar",
        "Descartar",
        "Enviar",
        "Puntaje",
        "Monto",
        "Borrador",
        "Cancelar",
        "Propuesta",
        "Origen",
        "Riesgos",
        "Cliente:",
        "Tarifa",
        "Presupuesto",
        "No envío",
        "Modo demo",
        "tarjeta",
    )
    for message in notifier.messages:
        for word in spanish:
            assert word not in message, (word, message)
        assert not re.search(r"[áéíóúñÁÉÍÓÚÑ¿¡]", message), message

    start = start_text(service.settings)
    assert "Ronin ready" in start
    assert not re.search(r"[áéíóúñÁÉÍÓÚÑ¿¡]", start), start


def test_synthetic_jobs_are_fresh_and_realistic() -> None:
    jobs = synthetic_jobs()
    assert 1 <= len(jobs) <= 2
    for job in jobs:
        assert job["client"]["country"]
        assert job["client_record"]["feedback_count"] >= 20
        assert job["client_record"]["feedback_score"] >= 4.5
        assert job["client_record"]["hire_rate_percent"] > 50
        assert job["proposals_tier"]
        assert len(job["description"]) > 120


def test_demo_paged_searches_and_guard_use_the_demo_upwork(
    tmp_path: Path,
) -> None:
    _notifier, service = _service(tmp_path)

    run = service._portal("upwork").search_run(manual=True)
    search_rows = asyncio.run(run.read_pages("search", {"limit": 10}, 2))
    smart_rows = asyncio.run(
        run.read_pages("smart_search", {"limit": 10, "mode": "best_match"}, 2)
    )

    expected_ids = {job["id"] for job in synthetic_jobs()}
    assert search_rows and {row["id"] for row in search_rows} == expected_ids
    assert smart_rows and {row["id"] for row in smart_rows} == expected_ids

    asyncio.run(service._mandatory_checks(str(search_rows[0]["id"]), paced=False))


def test_prepare_confirm_label_spends_connects(tmp_path: Path) -> None:
    notifier, service = _service(tmp_path)
    leads = asyncio.run(push_demo_jobs(service))
    lead = next(item for item in leads if item.job_id == JOB_RAG)
    asyncio.run(service.start_prepare(lead.id, 42))
    labels = [label for label, _ in notifier.buttons[-1][0]]
    assert "Confirm (spends 11 Connects)" in labels
    assert all(not label.endswith("Connects))") for label in labels)


def test_demo_llm_covers_every_service_call() -> None:
    llm = DemoLlm()
    job = synthetic_jobs()[0]
    assert llm.score({}, job)
    assert llm.draft("", job, {})
    assert llm.draft_email("", job, {})
    assert llm.draft_email_followup("", job, {}, {})
    assert llm.draft_reply("", job, "hello")
    assert llm.answer({})
    assert llm.research("python")
    assert llm.last_fallback_provider is None


def test_demo_conversation_and_research_are_english(tmp_path: Path) -> None:
    notifier, service = _service(tmp_path)
    leads = asyncio.run(push_demo_jobs(service))
    lead = next(item for item in leads if item.job_id == JOB_RAG)

    asyncio.run(service.converse(lead.id, "Can you start next week?"))
    assert notifier.messages[-1].startswith("Yes, that fits the scope.")

    thread = service._load_thread(lead)
    thread["pending_research"] = ["FastAPI"]
    service._save_thread(lead, thread)
    asyncio.run(service.research(lead.id, 0))
    text = "\n".join(notifier.messages)
    for word in ("No pude", "No supe", "Fuentes:", "Buscar:", "Descartar"):
        assert word not in text, (word, text)
    assert not re.search(r"[áéíóúñÁÉÍÓÚÑ¿¡]", text), text


def test_demo_uses_fake_http_and_no_sources(tmp_path: Path) -> None:
    notifier, service = _service(tmp_path)
    assert isinstance(service.http, DemoHttp)
    assert service.sources == {}

    service.sources = {"hn": {"enabled": True}}
    with pytest.raises(DemoError, match="fuentes"):
        assert_demo_fakes(service)
    service.sources = {}

    from ronin.http import Http

    service.http = Http()
    with pytest.raises(DemoError, match="HTTP"):
        assert_demo_fakes(service)


def test_demo_commands_make_no_network_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*args, **kwargs):
        raise AssertionError("el demo intentó abrir una conexión de red")

    monkeypatch.setattr(socket.socket, "connect", boom)
    monkeypatch.setattr(socket, "create_connection", boom)

    notifier, service = _service(tmp_path)
    application = build_demo_application(service.settings, service)
    sent = FakeNotifier()

    async def fake_send(self, text, buttons=None, url_buttons=None):
        return await sent.send(text, buttons=buttons, url_buttons=url_buttons)

    monkeypatch.setattr(TelegramNotifier, "send", fake_send)
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=CHAT_ID),
        effective_message=SimpleNamespace(
            text=None,
            from_user=SimpleNamespace(id=CHAT_ID),
            reply_to_message=None,
        ),
    )

    handlers = [
        handler
        for group in application.handlers.values()
        for handler in group
        if hasattr(handler, "commands")
    ]
    commands = {command for handler in handlers for command in handler.commands}
    assert {"start", "buscar", "hn", "estado", "pausa", "reanudar", "demo"} <= commands

    for handler in handlers:
        args = ["demo"] if "nota" in handler.commands else []
        context = SimpleNamespace(
            args=args, application=application, bot_data=application.bot_data
        )
        asyncio.run(handler.callback(update, context))

    assert sent.messages


def test_only_resets_db_with_demo_marker(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    service = create_demo_service(settings)
    asyncio.run(push_demo_jobs(service))
    marker = settings.data_dir / DEMO_MARKER
    assert marker.exists()
    assert settings.db_path.exists()

    marker.unlink()
    with pytest.raises(DemoError, match=DEMO_MARKER):
        create_demo_service(settings)


def test_guard_refuses_env_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    production = tmp_path / "prod"
    monkeypatch.setenv("RONIN_CONFIG_DIR", str(production / "config"))
    with pytest.raises(DemoError, match="producción"):
        guard_demo_dirs(production / "config", tmp_path / "data")
    monkeypatch.delenv("RONIN_CONFIG_DIR")
    monkeypatch.setenv("RONIN_DATA_DIR", str(production / "data"))
    with pytest.raises(DemoError, match="producción"):
        guard_demo_dirs(tmp_path / "config", production / "data")


def test_invited_card_english_url_line(tmp_path: Path) -> None:
    _notifier, service = _service(tmp_path)
    lead = Lead(
        id=None,
        source="upwork",
        job_id="invited-demo",
        title="Invited demo",
        url="https://www.upwork.com/jobs/~invited",
    )
    service.db.add_lead(lead)
    lead.meta = {"invited": True}
    service.db.update_lead(lead)
    text = service.render_card(lead)
    assert "Reply to the invitation on Upwork" in text
    assert "Responde la invitación" not in text
    assert "Responde la invitación en Upwork" not in text


def test_demo_command_resets_leads_and_pushes_fresh_cards(tmp_path: Path) -> None:
    notifier, service = _service(tmp_path)
    update = SimpleNamespace(effective_chat=SimpleNamespace(id=CHAT_ID))
    handler = make_demo_handler(service.settings, service, notifier)

    asyncio.run(handler(update, None))
    first = service.db.find_lead("upwork", JOB_RAG)
    assert first is not None
    first_id = first.id
    assert "2 card(s) ready." in notifier.messages[-1]

    asyncio.run(handler(update, None))
    second = service.db.find_lead("upwork", JOB_RAG)
    assert second is not None
    assert second.id != first_id
    assert second.status == "carded"
    assert "2 card(s) ready." in notifier.messages[-1]
    cards = [
        buttons
        for buttons in notifier.buttons
        if buttons and "Prepare proposal" in [label for label, _ in buttons[0]]
    ]
    assert len(cards) == 4
    assert service.db.find_lead("upwork", JOB_BILLING) is not None


def test_demo_apply_edit_accepts_english_amount_word(tmp_path: Path) -> None:
    _notifier, service = _service(tmp_path)
    leads = asyncio.run(push_demo_jobs(service))
    lead = next(item for item in leads if item.job_id == JOB_RAG)
    updated = asyncio.run(service.apply_edit(lead.id, "amount 500"))
    assert updated.charged_amount == 500


def test_demo_amount_edit_invalidates_the_preview(tmp_path: Path) -> None:
    notifier, service = _service(tmp_path)
    leads = asyncio.run(push_demo_jobs(service))
    lead = next(item for item in leads if item.job_id == JOB_RAG)
    asyncio.run(service.start_prepare(lead.id, 42))
    token = next(
        data for _, data in notifier.buttons[-1][0] if data.startswith("confirm:")
    ).split(":")[2]

    updated = asyncio.run(service.apply_edit(lead.id, "amount 500"))

    assert updated.status == "carded"
    assert updated.preview_id is None
    assert updated.preview == {}
    assert "Amount updated to 500." in notifier.messages[-1]
    assert "previous preview is stale" in notifier.messages[-1]
    assert notifier.buttons[-1] == [[("Prepare proposal", f"prepare:{lead.id}")]]
    with pytest.raises(ServiceError, match="most recent preview button"):
        asyncio.run(service.confirm(lead.id, 42, preview_token=token))

    asyncio.run(service.start_prepare(lead.id, 42))
    assert service.upwork.preview_calls[-1]["charged_amount"] == 500


def test_demo_second_confirm_is_silent(tmp_path: Path) -> None:
    notifier, service = _service(tmp_path)
    leads = asyncio.run(push_demo_jobs(service))
    lead = next(item for item in leads if item.job_id == JOB_RAG)
    prepared = asyncio.run(service.start_prepare(lead.id, 42))
    token = next(
        data for _, data in notifier.buttons[-1][0] if data.startswith("confirm:")
    ).split(":")[2]
    asyncio.run(service.confirm(lead.id, 42, preview_token=token))
    assert notifier.messages[-1] == "Proposal sent to Upwork."
    before = len(notifier.messages)

    with pytest.raises(AlreadySent, match="Already sent."):
        asyncio.run(
            service.confirm(lead.id, 42, preview_token=token, silent_if_sent=True)
        )

    assert len(notifier.messages) == before
    assert prepared.preview_id is not None


def test_demo_preview_rendering_is_english_and_clean(tmp_path: Path) -> None:
    _notifier, service = _service(tmp_path)
    lead = Lead(
        id=None,
        source="upwork",
        job_id=JOB_BILLING,
        title="Fix duplicate Stripe charges in our Django billing flow",
        charged_amount=700.0,
        preview={
            "charged_amount": 700.0,
            "payment": "by_milestone",
            "milestones": [
                {"description": "Reproduce the bug", "amount": 700.0},
            ],
        },
    )

    text = service.render_preview(lead)

    assert text.splitlines()[0] == (
        "Proposal preview: Fix duplicate Stripe charges in our Django billing flow"
    )
    assert "*" not in text
    assert "Proposed amount: 700 USD" in text
    assert "Payment method: By milestones" in text
    assert "- Reproduce the bug: 700" in text

    lead.preview = {"charged_amount": 350.5, "payment": "by_project"}
    text = service.render_preview(lead)
    assert "Proposed amount: 350.50 USD" in text
    assert "Payment method: By project" in text


def test_demo_remaining_texts_are_english(tmp_path: Path) -> None:
    notifier, service = _service(tmp_path)
    leads = asyncio.run(push_demo_jobs(service))
    lead = next(item for item in leads if item.job_id == JOB_RAG)

    asyncio.run(service.confirm_followup(lead.id, 42))
    assert notifier.messages[-1] == "There is no pending follow-up for that lead."

    discarded = Lead(id=None, source="upwork", job_id="demo-weird", status="weird")
    service.db.add_lead(discarded)
    with pytest.raises(ServiceError, match="cannot discard a lead in status weird"):
        asyncio.run(service.discard(discarded.id))

    service.rubric.raw.setdefault("limits", {})["stop_loss_proposals"] = 0
    with pytest.raises(LimitRefused, match="stop-loss: 0 proposals"):
        asyncio.run(service.prepare(lead.id, 42))


def _handler_by_command(application, command: str):
    for group in application.handlers.values():
        for handler in group:
            if getattr(handler, "commands", None) and command in handler.commands:
                return handler
    raise AssertionError(f"no handler for {command}")


def _message_handler(application):
    for group in application.handlers.values():
        for handler in group:
            if getattr(handler, "callback", None) is not None and not getattr(
                handler, "commands", None
            ):
                name = getattr(handler.callback, "__name__", "")
                if name == "on_message":
                    return handler
    raise AssertionError("no on_message handler")


def test_demo_reachable_texts_are_english(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notifier, service = _service(tmp_path)
    application = build_demo_application(service.settings, service)
    sent = FakeNotifier()

    async def fake_send(self, text, buttons=None, url_buttons=None):
        return await sent.send(text, buttons=buttons, url_buttons=url_buttons)

    monkeypatch.setattr(TelegramNotifier, "send", fake_send)
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=CHAT_ID),
        effective_message=SimpleNamespace(
            text=None,
            from_user=SimpleNamespace(id=CHAT_ID),
            reply_to_message=None,
        ),
    )

    def context(args=()):
        return SimpleNamespace(
            args=list(args), application=application, bot_data=application.bot_data
        )

    asyncio.run(_handler_by_command(application, "demo").callback(update, context()))
    asyncio.run(_handler_by_command(application, "pausa").callback(update, context()))
    asyncio.run(
        _handler_by_command(application, "reanudar").callback(update, context())
    )
    asyncio.run(_handler_by_command(application, "estado").callback(update, context()))
    asyncio.run(_handler_by_command(application, "hn").callback(update, context()))
    service.sources = {"hn": {"enabled": True}}
    asyncio.run(_handler_by_command(application, "hn").callback(update, context()))
    asyncio.run(_handler_by_command(application, "buscar").callback(update, context()))

    message = update.effective_message
    message.text = "Can you start next week?"
    asyncio.run(_message_handler(application).callback(update, context()))

    message.text = "https://www.upwork.com/jobs/~demo-missing"
    asyncio.run(_message_handler(application).callback(update, context()))

    joined = "\n".join(sent.messages)
    for word in (
        "Sending paused.",
        "Sending resumed.",
        "Mode:",
        "Searching HN…",
        "Could not search:",
        "Nothing relevant.",
        "Yes, that fits the scope.",
        "Reading the Upwork job…",
        "Could not process it: The demo only knows its synthetic jobs.",
    ):
        assert word in joined, (word, joined)
    for word in ("Envío pausado", "Envío reanudado", "No pude", "Buscando en"):
        assert word not in joined, (word, joined)
    assert not re.search(r"[áéíóúñÁÉÍÓÚÑ¿¡]", joined), joined


def test_demo_service_error_texts_are_english(tmp_path: Path) -> None:
    _notifier, service = _service(tmp_path)
    leads = asyncio.run(push_demo_jobs(service))
    lead = next(item for item in leads if item.job_id == JOB_RAG)
    with pytest.raises(Exception, match="use the most recent preview button"):
        asyncio.run(service.confirm(lead.id, 42, preview_token="stale"))


def test_data_dir_with_database_and_no_marker_is_refused(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    data_dir = tmp_path / "data"
    config_dir.mkdir()
    data_dir.mkdir()
    (config_dir / "ronin.yaml").write_text(
        f"telegram_chat_id: {CHAT_ID}\n", encoding="utf-8"
    )
    (config_dir / "telegram_token").write_text("123:demo-token", encoding="utf-8")
    (config_dir / DEMO_MARKER).write_text("ronin demo\n", encoding="utf-8")
    database = data_dir / "ronin.sqlite3"
    database.write_bytes(b"precious")
    wal = data_dir / "ronin.sqlite3-wal"
    wal.write_bytes(b"wal")

    with pytest.raises(DemoError, match=DEMO_MARKER):
        build_demo_settings(config_dir, data_dir)
    with pytest.raises(SystemExit):
        run_demo(config_dir, data_dir)

    assert database.read_bytes() == b"precious"
    assert wal.read_bytes() == b"wal"
    assert not (data_dir / DEMO_MARKER).exists()


def test_config_dir_with_ronin_yaml_and_no_marker_is_refused(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    data_dir = tmp_path / "data"
    config_dir.mkdir()
    (config_dir / "ronin.yaml").write_text(
        f"telegram_chat_id: {CHAT_ID}\n", encoding="utf-8"
    )
    (config_dir / "telegram_token").write_text("123:demo-token", encoding="utf-8")

    with pytest.raises(DemoError, match=DEMO_MARKER) as exc:
        build_demo_settings(config_dir, data_dir)
    assert f"touch {config_dir / DEMO_MARKER}" in str(exc.value)
    assert "--config-dir" in str(exc.value)

    assert (config_dir / "ronin.yaml").read_text(encoding="utf-8") == (
        f"telegram_chat_id: {CHAT_ID}\n"
    )
    assert not (config_dir / DEMO_MARKER).exists()
    assert not (data_dir / DEMO_MARKER).exists()


def test_both_demo_dirs_are_checked_before_any_marker_is_written(
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / "config"
    data_dir = tmp_path / "data"
    config_dir.mkdir()
    data_dir.mkdir()
    (config_dir / "telegram_token").write_text("123:demo-token", encoding="utf-8")
    (data_dir / "ronin.sqlite3").write_bytes(b"precious")

    with pytest.raises(DemoError, match=DEMO_MARKER) as exc:
        build_demo_settings(config_dir, data_dir)

    assert f"touch {data_dir / DEMO_MARKER}" in str(exc.value)
    assert "--data-dir" in str(exc.value)
    assert not (config_dir / DEMO_MARKER).exists()
    assert not (data_dir / DEMO_MARKER).exists()
    assert not (config_dir / "ronin.yaml").exists()


def test_read_demo_chat_id_hint_matches_the_first_run(tmp_path: Path) -> None:
    with pytest.raises(DemoError, match="uv run ronin demo"):
        read_demo_chat_id(tmp_path)


@pytest.mark.parametrize("language", ["es", "en"])
def test_the_placeholder_chat_id_does_not_start(
    tmp_path: Path, monkeypatch, language
) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "telegram_token").write_text("123:demo-token", encoding="utf-8")
    path = config_dir / "ronin.yaml"
    monkeypatch.setattr(
        telegram_bot, "poll", lambda *args: pytest.fail("el demo arrancó")
    )
    with pytest.raises(SystemExit) as first:
        run_demo(config_dir, tmp_path / "data")
    assert "still the example's (123456789)" in str(first.value)
    # El archivo que hay que editar ya quedó creado.
    text = path.read_text(encoding="utf-8")
    path.write_text(
        text.replace("ui_language: en", f"ui_language: {language}"), encoding="utf-8"
    )
    with pytest.raises(SystemExit) as again:
        run_demo(config_dir, tmp_path / "data")
    message = str(again.value)
    assert ("todavía es el del ejemplo" in message) == (language == "es")
    assert f"in {path}" in message or f"en {path}" in message
    assert "`telegram_chat_id: <" in message and "`uv run ronin demo`" in message
    assert "docs/setup.md" in message and "Your chat id" in message
    assert "@" not in message


@pytest.mark.parametrize("name", ["ronin.yaml", "searches.yaml", "rubric.yaml"])
def test_a_broken_yaml_is_told_like_in_the_other_commands(
    tmp_path: Path, monkeypatch, name
) -> None:
    config_dir, data_dir = tmp_path / "config", tmp_path / "data"
    _first_run(config_dir, data_dir)
    path = config_dir / name
    path.write_text("a: [1\nb: 2\n", encoding="utf-8")
    monkeypatch.setattr(
        telegram_bot, "poll", lambda *args: pytest.fail("el demo arrancó")
    )
    with pytest.raises(SystemExit) as caught:
        run_demo(config_dir, data_dir)
    known = "YAML inválido en" if name == "ronin.yaml" else "invalid YAML in"
    assert str(caught.value).startswith(f"{known} {path}: ")
    if name == "ronin.yaml":
        with pytest.raises(ConfigError):
            read_demo_chat_id(config_dir)


def test_fresh_config_dir_gets_the_demo_marker(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    data_dir = tmp_path / "data"
    _first_run(config_dir, data_dir)

    settings = build_demo_settings(config_dir, data_dir)

    assert (config_dir / DEMO_MARKER).exists()
    assert (config_dir / "ronin.yaml").exists()
    assert settings.demo is True
    assert settings.ui_language == "en"


def test_demo_http_transport_raises_on_every_request() -> None:
    import httpx

    http = DemoHttp()
    with pytest.raises(DemoError):
        asyncio.run(http.get_text("https://example.com"))

    async def request() -> None:
        async with httpx.AsyncClient(transport=http.transport) as client:
            await client.get("https://example.com")

    with pytest.raises(DemoError):
        asyncio.run(request())


def _raises(exc_type, call):
    with pytest.raises(exc_type) as info:
        call()
    return str(info.value)


def _service_language_texts(service, notifier, monkeypatch) -> dict[str, str]:
    texts: dict[str, str] = {}
    lead = Lead(id=None, source="upwork", job_id="language-check", title="Language")
    service.db.add_lead(lead)
    lead = service.db.get_lead(lead.id)

    service.db.set_kv("paused", "1")
    texts["paused"] = _raises(LimitRefused, lambda: service._check_limits(lead))
    service.db.set_kv("paused", "0")

    with monkeypatch.context() as patch:
        patch.setattr(service.db, "sent_count_on", lambda *args, **kwargs: 5)
        texts["daily"] = _raises(LimitRefused, lambda: service._check_limits(lead))
    with monkeypatch.context() as patch:
        patch.setattr(service.db, "connects_used_between", lambda *args, **kwargs: 500)
        texts["monthly"] = _raises(LimitRefused, lambda: service._check_limits(lead))

    texts["missing"] = _raises(
        ServiceError, lambda: asyncio.run(service.apply_proposal(10**9))
    )
    texts["amount_bad"] = _raises(
        ServiceError,
        lambda: service._apply_proposal_fields(lead, {"charged_amount": "abc"}),
    )
    texts["amount_negative"] = _raises(
        ServiceError,
        lambda: service._apply_proposal_fields(lead, {"charged_amount": 0}),
    )
    texts["no_changes"] = _raises(
        ServiceError, lambda: service._apply_proposal_fields(lead, {})
    )

    notifier.messages.clear()
    asyncio.run(service._notify_local_limit(LocalRateLimit(7, "upwork")))
    texts["local_limit"] = notifier.messages[-1]
    texts["report"] = service.report()
    return texts


def test_demo_service_texts_keep_spanish(tmp_path: Path, monkeypatch) -> None:
    notifier, service = _service(tmp_path)
    service.settings.ui_language = "es"
    assert _service_language_texts(service, notifier, monkeypatch) == {
        "paused": "el envío está en pausa",
        "daily": "límite diario de propuestas alcanzado",
        "monthly": "presupuesto mensual de Connects agotado",
        "missing": "lead inexistente",
        "amount_bad": "monto inválido",
        "amount_negative": "el monto debe ser positivo",
        "no_changes": "la propuesta no trae cambios válidos",
        "local_limit": "límite local, reintenta en 7 s.",
        "report": "Resultados (28 días): sin envíos en el período.",
    }


def test_demo_service_texts_are_english(tmp_path: Path, monkeypatch) -> None:
    notifier, service = _service(tmp_path)
    assert _service_language_texts(service, notifier, monkeypatch) == {
        "paused": "sending is paused",
        "daily": "daily proposal limit reached",
        "monthly": "monthly Connects budget exhausted",
        "missing": "lead does not exist",
        "amount_bad": "invalid amount",
        "amount_negative": "the amount must be positive",
        "no_changes": "the proposal has no valid changes",
        "local_limit": "local limit, retry in 7 s.",
        "report": "Results (28 days): no sends in the period.",
    }


def test_render_report_english_buckets() -> None:
    lead = Lead(
        id=1,
        source="upwork",
        job_id="report-check",
        title="Report",
        score=80,
        charged_amount=700,
        outcome="replied",
        meta={"job": {"job_type": "fixed"}, "search_name": "demo"},
    )
    db = SimpleNamespace(sent_leads_between=lambda start, now: [lead])
    text = render_report(db, days=28, language="en")
    assert text.startswith("Results (28 days): 1 sent")
    assert "By source:" in text and "- upwork: 1 sent" in text
    assert "By search:" in text and "- demo: 1 sent" in text
    assert "By score:" in text and "75+: 1 sent" in text
    assert "By type and price:" in text and "- fixed, 500-999: 1 sent" in text
    assert not re.search(r"[áéíóúñÁÉÍÓÚÑ¿¡]", text)


def _callback_handler(application):
    for group in application.handlers.values():
        for handler in group:
            callback = getattr(handler, "callback", None)
            if (
                callback is not None
                and getattr(callback, "__name__", "") == "on_callback"
            ):
                return handler
    raise AssertionError("no on_callback handler")


def test_demo_old_card_callback_is_neutral_english(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notifier, service = _service(tmp_path)
    old_id = asyncio.run(push_demo_jobs(service))[0].id
    asyncio.run(push_demo_jobs(service))
    application = build_demo_application(service.settings, service)
    sent = FakeNotifier()

    async def fake_send(self, text, buttons=None, url_buttons=None):
        return await sent.send(text, buttons=buttons, url_buttons=url_buttons)

    monkeypatch.setattr(TelegramNotifier, "send", fake_send)

    async def answer(*args, **kwargs):
        return None

    query = SimpleNamespace(
        data=f"prepare:{old_id}",
        from_user=SimpleNamespace(id=CHAT_ID),
        message=None,
        answer=answer,
    )
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=CHAT_ID),
        callback_query=query,
        effective_message=None,
    )
    context = SimpleNamespace(application=application, bot_data=application.bot_data)
    asyncio.run(_callback_handler(application).callback(update, context))

    joined = "\n".join(sent.messages)
    assert "Could not do that: lead does not exist" in joined, joined
    assert "Not sending" not in joined


def test_demo_service_loads_the_reputation_lane(tmp_path: Path) -> None:
    notifier, service = _service(tmp_path)
    assert service.rubric.reputation["enabled"] is True

    leads = asyncio.run(push_demo_jobs(service))

    assert len(leads) == 2
    assert all(lead.decision == "card" for lead in leads)
    assert all("lane" not in lead.meta for lead in leads)
    assert all("Reputation lane" not in text for text in notifier.messages)
