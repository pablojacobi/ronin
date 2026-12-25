"""Llamadas a Upwork en jornadas completas del bot, contra una referencia guardada.

`tests/fixtures/upwork_calls.json` se grabó antes de que Upwork fuera un portal: la
misma config tiene que producir las mismas llamadas, en el mismo orden y con los
mismos argumentos. Para volver a grabar: `RONIN_RECORD_CALLS=1 uv run pytest <este>`.
"""

from __future__ import annotations

import json
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from ronin import telegram_bot
from ronin.config import load_search_defaults, load_searches
from ronin.models import Lead
from ronin.portals.upwork.oauth import CredentialsError, McpToolError
from ronin.portals.upwork.ratelimit import LocalRateLimit, RateLimiter
from tests.conftest import build_env, job_raw, save_session

REFERENCE = Path(__file__).parent / "fixtures" / "upwork_calls.json"
OWNER = 4242

SEARCHES = """\
defaults:
  verified_payment_only: true
  proposals_max: 30
searches:
  - name: paged
    query: python api
    pages: 2
  - name: smart
    action: smart_search
    mode: best_match
    days_posted: 3
  - name: closed
    query: closed jobs
    sort: recency
    limit: 5
  - name: broken
    query: broken page
  - query: without a name
    proposals_max: 5
"""


def _tool_error(code: str, **extra) -> McpToolError:
    return McpToolError({"error": {"code": code, "message": code, **extra}})


class Upwork:
    """Respuestas del servidor MCP. `fail` responde un error a una acción dada."""

    def __init__(self, env) -> None:
        self.fail: dict[str, Exception] = {}
        self.jobs: dict[str, dict] = {}
        responses = env.mcp.responses
        responses[("find_jobs", "search")] = self._guard("search", self.search)
        responses[("find_jobs", "smart_search")] = self._guard("smart", self.smart)
        responses[("find_jobs", "get")] = self._guard("get", self.get)
        proposals = "list_freelancer_proposals"
        responses[(proposals, "invitations")] = self._guard("invitations", self.invited)
        responses[(proposals, "list")] = self._guard("list", self.listed)
        responses[(proposals, "get_room")] = self._guard("room", self.room)
        self.round = 0

    def _guard(self, name, answer):
        def respond(arguments):
            if name in self.fail:
                raise self.fail[name]
            return answer(arguments["params"])

        return respond

    def _row(self, job_id: str, **extra) -> dict:
        self.jobs[job_id] = job_raw(
            id=job_id,
            title=f"Python API {job_id}",
            url=f"https://www.upwork.com/jobs/~{job_id}",
            **extra,
        )
        return self.jobs[job_id]

    def search(self, params):
        base = {
            "python api": 1000,
            "closed jobs": 2000,
            "without a name": 3000,
            "free text": 4000,
        }.get(params.get("query"))
        if base is None:
            raise _tool_error("BAD_PAGE")
        base += self.round * 100
        second = params.get("cursor") is not None
        rows = [
            self._row(str(base + second * 10 + 1), proposals_tier="20 to 50"),
            self._row(str(base + second * 10 + 2), proposals_tier="Less than 5"),
            self._row(str(base + second * 10 + 3), proposals_tier="50+"),
            self._row("1002"),
        ]
        return {
            "jobs": rows,
            "pageInfo": {"hasNextPage": not second, "endCursor": f"c{base}"},
        }

    def smart(self, params):
        base = 5000 + self.round * 100
        return {"jobs": [self._row(str(base + 1)), self._row(str(base + 2))]}

    def get(self, params):
        job_id = str(params["id"])
        if job_id.endswith("1") and job_id.startswith("2"):
            raise _tool_error("JOB_CLOSED")
        if job_id.endswith("2") and job_id.startswith("3"):
            raise _tool_error("INTERNAL")
        return {"job": self.jobs.get(job_id) or self._row(job_id)}

    def invited(self, params):
        base = 7000 + self.round * 100
        second = params.get("cursor") is not None
        return {
            "invitations": [
                {
                    "id": f"inv-{base + second * 10 + n}",
                    "jobPosting": {"id": str(base + second * 10 + n), "title": "x"},
                }
                for n in range(1, 4)
            ],
            "pageInfo": {"hasNextPage": not second, "endCursor": f"i{base}"},
        }

    def listed(self, params):
        return {"proposals": [], "pageInfo": {"hasNextPage": False}}

    def room(self, params):
        return {"room": {"id": "room-1"}, "messages": []}


def _callback(application, name: str):
    return next(
        job.callback
        for job in application.job_queue.jobs()
        if job.callback.__name__ == name
    )


async def test_whole_days_make_the_same_calls_as_before(tmp_path, monkeypatch) -> None:
    env = build_env(tmp_path)
    save_session(env)
    path = env.settings.config_dir / "searches.yaml"
    path.write_text(SEARCHES, encoding="utf-8")
    env.service.searches = load_searches(path)
    env.service.search_defaults = load_search_defaults(path)
    env.settings.active_hours = ["00:00", "23:59"]
    env.settings.search_interval_minutes = 45
    env.settings.telegram_bot_token = "123456:test-token"
    env.settings.telegram_chat_id = OWNER
    now = [datetime.now(UTC).replace(microsecond=0)]
    env.service.clock = lambda: now[0]
    server = Upwork(env)
    slept = [0.0]

    async def sleep(seconds: float) -> None:
        slept[0] += seconds

    env.upwork.limiter = RateLimiter(
        clock=lambda: now[0].timestamp() + slept[0], sleep=sleep
    )

    async def send(_self, text, buttons=None, url_buttons=None):
        return await env.notifier.send(text, buttons, url_buttons)

    monkeypatch.setattr(telegram_bot.TelegramNotifier, "send", send)
    monkeypatch.setattr(telegram_bot, "within_active_hours", lambda *_: True)
    application = telegram_bot.build_application(env.settings, env.service)

    lead = Lead(id=None, source="upwork", job_id="9001", title="Sent")
    env.db.add_lead(lead)
    lead.status = "sent"
    lead.sent_at = now[0] - timedelta(days=2)
    lead.meta = {"proposal_id": "prop-9001", "room_id": "room-1"}
    env.db.update_lead(lead)

    seen: dict[str, list] = {}
    texts: dict[str, list[str]] = {}

    async def step(name: str, callback, *, data=None, minutes: int = 46, args=None):
        calls, messages = len(env.mcp.calls), len(env.notifier.messages)
        context = SimpleNamespace(
            application=application,
            bot_data=application.bot_data,
            job_queue=application.job_queue,
            job=SimpleNamespace(data=data),
            args=args,
        )
        if args is None:
            await callback(context)
        else:
            chat = SimpleNamespace(id=OWNER)
            await callback(SimpleNamespace(effective_chat=chat), context)
        seen[name] = [
            [tool.removeprefix("upwork__"), arguments]
            for tool, arguments in env.mcp.calls[calls:]
        ]
        texts[name] = [
            re.sub(r"\d\d:\d\d", "HH:MM", text)
            for text in env.notifier.messages[messages:]
            if any(word in text for word in ("sesión", "org_uid", "cuota", "Error"))
        ]
        now[0] += timedelta(minutes=minutes)
        server.round += 1

    tick = _callback(application, "run_tick")
    await step("first", tick)
    await step("second", tick)

    # Límite local a mitad del detalle, y la corrida que lo retoma.
    wait = env.upwork.limiter.wait
    allowed = [14]

    async def limited(category):
        allowed[0] -= 1
        if allowed[0] == 0:
            raise LocalRateLimit(120, category)
        return await wait(category)

    monkeypatch.setattr(env.upwork.limiter, "wait", limited)
    await step("local limit", tick, minutes=2)
    retry = next(
        job
        for job in application.job_queue.jobs()
        if (job.data or {}) == {"resume_search": True}
    )
    await step("resume", retry.callback, data=retry.data)

    for name, error in {
        "rate limit": _tool_error("RATE_LIMIT_EXCEEDED", retry_after=60),
        "server error": _tool_error("INTERNAL"),
        "session": CredentialsError("sin sesión"),
    }.items():
        server.fail = {"get": error}
        await step(f"detail: {name}", tick)
        server.fail = dict.fromkeys(("get", "search", "invitations", "room"), error)
        await step(f"everything: {name}", tick)
        server.fail = {}
        await step(f"after {name}", tick)

    await step("maintenance", _callback(application, "run_maintenance"))
    handler = next(
        handler
        for group in application.handlers.values()
        for handler in group
        if "buscar" in getattr(handler, "commands", ())
    )
    await step("buscar", handler.callback, args=[])
    await step("buscar text", handler.callback, args=["free", "text"])

    result = json.loads(json.dumps({"calls": seen, "notices": texts}))
    if os.environ.get("RONIN_RECORD_CALLS"):
        REFERENCE.write_text(
            json.dumps(result, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
        )
    expected = json.loads(REFERENCE.read_text(encoding="utf-8"))
    assert list(result["calls"]) == list(expected["calls"])
    for name, calls in expected["calls"].items():
        assert result["calls"][name] == calls, name
    assert result["notices"] == expected["notices"]
