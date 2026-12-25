"""Errores de Upwork al pedir el detalle de un job durante una búsqueda."""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from ronin import telegram_bot
from ronin.portals.upwork.client import (
    OrgUidError,
    UpworkAuthError,
    UpworkError,
    UpworkRateLimit,
)
from tests.conftest import job_raw, save_session, use_upwork

OWNER = 4242

STOPPING = [
    pytest.param(UpworkRateLimit("slow", retry_after=60), id="rate_limit"),
    pytest.param(UpworkAuthError("sin sesión"), id="auth"),
    pytest.param(OrgUidError("sin org_uid"), id="org_uid"),
]


class Upwork:
    """Dos filas de búsqueda; el detalle de «second» falla si hay error."""

    def __init__(self, env, monkeypatch) -> None:
        self.error: Exception | None = None
        self.details: list[str] = []
        monkeypatch.setattr(env.upwork, "search_jobs_page", self.search)
        monkeypatch.setattr(env.upwork, "get_job", self.get_job)

    async def search(self, params, **kwargs):
        return [job_raw(id="first"), job_raw(id="second")], None

    async def get_job(self, job_id, *, paced=False):
        self.details.append(job_id)
        if job_id == "second" and self.error is not None:
            raise self.error
        return job_raw(id=job_id)


async def _run(env, kind: str):
    if kind == "saved":
        env.service.searches = [{"name": "s0", "query": "python"}]
        return await env.service.run_searches(manual=True)
    return await use_upwork(env).service.search_query("python")


def _cards(env, job_id: str) -> int:
    lead = env.db.find_lead("upwork", job_id)
    if lead is None:
        return 0
    return sum(
        1
        for rows in env.notifier.buttons
        if rows
        and any(data.endswith(f":{lead.id}") for row in rows for _, data in row if data)
    )


@pytest.mark.parametrize("kind", ["saved", "query"])
@pytest.mark.parametrize("error", STOPPING)
async def test_detail_error_stops_and_leaves_the_job_unseen(
    env, monkeypatch, kind, error
) -> None:
    upwork = Upwork(env, monkeypatch)
    upwork.error = error

    with pytest.raises(type(error)):
        await _run(env, kind)

    assert env.db.find_lead("upwork", "second") is None
    assert env.db.find_lead("upwork", "first").status == "carded"
    assert _cards(env, "first") == 1

    upwork.error = None
    upwork.details.clear()
    leads = await _run(env, kind)

    assert upwork.details == ["second"]
    assert [lead.job_id for lead in leads] == ["second"]
    assert _cards(env, "first") == 1
    assert _cards(env, "second") == 1


@pytest.mark.parametrize("kind", ["saved", "query"])
async def test_other_detail_error_keeps_the_search_row(env, monkeypatch, kind) -> None:
    upwork = Upwork(env, monkeypatch)
    upwork.error = UpworkError("fallo de red")

    leads = await _run(env, kind)

    assert [lead.job_id for lead in leads] == ["first", "second"]
    assert env.db.find_lead("upwork", "second").status != "new"


OWNER_MESSAGES = [
    pytest.param(
        UpworkRateLimit("slow", retry_after=60),
        "Upwork pidió esperar 60s.",
        id="rate_limit",
    ),
    pytest.param(
        UpworkAuthError("sin sesión"), "La sesión de Upwork venció", id="auth"
    ),
    pytest.param(
        OrgUidError("sin org_uid"),
        "No pude elegir una única cuenta TALENT",
        id="org_uid",
    ),
]


@pytest.mark.parametrize("args", [[], ["python"]], ids=["saved", "query"])
@pytest.mark.parametrize(("error", "expected"), OWNER_MESSAGES)
async def test_buscar_tells_the_owner_why_it_stopped(
    env, monkeypatch, caplog, args, error, expected
) -> None:
    save_session(env)
    upwork = Upwork(env, monkeypatch)
    upwork.error = error
    env.service.searches = [{"name": "s0", "query": "python"}]
    env.settings.telegram_bot_token = "123456:test-token"
    env.settings.telegram_chat_id = OWNER
    owner = env.notifier

    async def send(_self, text, buttons=None, url_buttons=None):
        return await owner.send(text, buttons, url_buttons)

    monkeypatch.setattr(telegram_bot.TelegramNotifier, "send", send)
    application = telegram_bot.build_application(env.settings, env.service)
    handler = next(
        handler
        for group in application.handlers.values()
        for handler in group
        if "buscar" in getattr(handler, "commands", ())
    )
    context = SimpleNamespace(
        application=application,
        bot_data=application.bot_data,
        job_queue=application.job_queue,
        args=args,
    )
    update = SimpleNamespace(effective_chat=SimpleNamespace(id=OWNER))

    with caplog.at_level(logging.INFO):
        await handler.callback(update, context)

    assert owner.messages[-1].startswith(expected)
    assert _cards(env, "first") == 1
    assert "Traceback" not in caplog.text
