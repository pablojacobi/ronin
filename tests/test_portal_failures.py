"""Un portal que se limita, se cuelga o falla, junto a otros que siguen bien.

Todo pasa por el bot armado de verdad, con portales instalados aparte que tienen
búsquedas guardadas, igual que Upwork.
"""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest
import yaml

from ronin.config import load_searches, load_sources
from ronin.models import Lead
from ronin.portals.base import (
    Capability,
    Notice,
    Portal,
    PortalAuthNeeded,
    PortalError,
    PortalInfo,
    PortalPolicyRefused,
    PortalRateLimited,
    PortalRejected,
    SearchBatch,
    SearchRun,
)
from ronin.portals.registry import load_registry
from ronin.portals.upwork.oauth import CredentialsError, McpToolError
from ronin.portals.upwork.ratelimit import RateLimiter
from ronin.service import RoninService, common
from tests.conftest import FakeEntryPoint, build_env, job_raw, score_payload
from tests.test_portal_isolation import OWNER, Bot

SECRET = "tok-secreto-de-prueba"
MAIL = "ana@cliente.example"
LEAK = f"fallo con {SECRET} de {MAIL}"
ALL = frozenset(
    {
        Capability.SAVED_SEARCHES,
        Capability.QUERY,
        Capability.FETCH_JOB,
        Capability.INVITATIONS,
        Capability.OUTCOMES,
        Capability.REPLIES,
    }
)


class Saved(Portal):
    """Portal con búsquedas guardadas que falla o se cuelga donde se le pida."""

    faults: dict[str, object]
    """Método → excepción que lanza, evento que espera, o función que llama."""
    seen: list[str]
    runs: list[bool]
    """El `resume` de cada corrida."""

    async def _step(self, method: str) -> None:
        self.seen.append(method)
        fault = self.faults.get(method)
        if callable(fault):
            await fault()
        if isinstance(fault, asyncio.Event):
            await fault.wait()
        if isinstance(fault, BaseException):
            raise fault

    def _row(self) -> dict:
        name = self.info.name
        return {
            "id": f"{name}-1",
            "title": "API contract",
            "url": f"https://{name}.example/jobs/1",
            "description": "Remote contract, Python and FastAPI.",
            "created_at": datetime.now(UTC).isoformat(),
        }

    def search_run(self, *, manual=False, resume=False):
        self.runs.append(resume)
        run = SearchRun()
        run.batches = self._batches
        return run

    async def _batches(self):
        await self._step("search")
        yield SearchBatch(label=self.info.name, rows=[self._row()])

    async def query(self, text):
        await self._step("query")
        return SearchBatch(label=text, rows=[self._row()])

    def job_id_from_url(self, url):
        return url.rsplit("/", 1)[-1]

    async def get_job(self, job_id):
        await self._step("get_job")
        return {**self._row(), "id": job_id}

    async def invitations(self):
        await self._step("invitations")
        yield [{**self._row(), "id": f"{self.info.name}-inv", "invitation_id": "i"}]

    async def outcomes(self):
        await self._step("outcomes")
        yield []

    async def replies(self, lead):
        await self._step("replies")
        return []


def saved_portal(name: str, capabilities=ALL) -> type[Saved]:
    info = PortalInfo(
        name=name,
        label=name.title(),
        hosts=(f"{name}.example",),
        capabilities=frozenset(capabilities),
        secrets=("ACME_TOKEN",),
    )
    return type(
        name.title(), (Saved,), {"info": info, "faults": {}, "seen": [], "runs": []}
    )


class World:
    """El bot con Upwork, opcional, y los portales `acme` y `beta`."""

    def __init__(
        self,
        tmp_path,
        install_portals,
        monkeypatch,
        *,
        upwork: int,
        enabled=(True, True),
    ) -> None:
        self.acme = saved_portal("acme")
        self.beta = saved_portal("beta")
        install_portals(
            FakeEntryPoint("acme", self.acme), FakeEntryPoint("beta", self.beta)
        )
        self.env = env = build_env(tmp_path)
        path = env.settings.config_dir / "searches.yaml"
        searches = [{"name": f"u{i}", "query": f"q{i}"} for i in range(upwork)]
        searches += [
            {"name": name, "query": "python", "portal": name}
            for name in ("acme", "beta")
        ]
        sources = {
            name: {"enabled": value}
            for name, value in zip(("acme", "beta"), enabled, strict=True)
        }
        path.write_text(
            yaml.safe_dump({"searches": searches, "sources": sources}),
            encoding="utf-8",
        )
        (env.settings.config_dir / "acme.env").write_text(
            f"ACME_TOKEN={SECRET}\n", encoding="utf-8"
        )
        env.settings.telegram_bot_token = "123456:test-token"
        env.settings.telegram_chat_id = OWNER
        env.settings.search_interval_minutes = 45
        env.llm.score_data = score_payload(autonomy=0, fit=0)
        self.service = env.service = RoninService(
            settings=env.settings,
            db=env.db,
            rubric=env.service.rubric,
            upwork=env.upwork,
            llm=env.llm,
            notifier=env.notifier,
            crypto=env.crypto,
            portals=load_registry(load_sources(path)),
        )
        assert self.service.searches == load_searches(path)
        self.now = datetime.now(UTC)
        self.service.clock = lambda: self.now
        slept = [0.0]

        async def sleep(seconds: float) -> None:
            slept[0] += seconds

        env.upwork.limiter = RateLimiter(
            clock=lambda: self.now.timestamp() + slept[0], sleep=sleep
        )
        self.bot = Bot(self.service, monkeypatch)
        # Los reintentos se agendan con el reloj de la prueba, no con el de la máquina.
        queue = type(self.bot.app.job_queue)
        monkeypatch.setattr(queue, "_tz_now", lambda _queue: self.now)

    async def tick(self, **after) -> list[str]:
        self.now += timedelta(**(after or {"hours": 1}))
        return await self.bot.job("run_tick")

    def retries(self) -> list:
        jobs = self.bot.app.job_queue.get_jobs_by_name("search-retry")
        return [job for job in jobs if not job.removed]

    def wait(self) -> float:
        """Segundos hasta el único reintento agendado."""
        (job,) = self.retries()
        return (job.trigger.run_date - self.now).total_seconds()

    async def retry(self) -> list[str]:
        """Pasa la espera y corre el reintento agendado."""
        (job,) = self.retries()
        self.now += timedelta(seconds=self.wait() + 1)
        job.schedule_removal()
        return await self.bot._texts(job.callback(self.bot._context(data=job.data)))

    def sent(self, source: str) -> Lead:
        lead = Lead(id=None, source=source, job_id=f"{source}-s", title="Sent")
        self.env.db.add_lead(lead)
        lead.status = "sent"
        lead.sent_at = self.now - timedelta(days=1)
        lead.meta = {"room_id": f"room-{source}"}
        self.env.db.update_lead(lead)
        return lead

    def upwork_calls(self, action: str) -> int:
        return sum(args.get("action") == action for _, args in self.env.mcp.calls)


@pytest.fixture
def world(tmp_path, install_portals, monkeypatch) -> World:
    return World(tmp_path, install_portals, monkeypatch, upwork=0)


@pytest.fixture
def with_upwork(tmp_path, install_portals, monkeypatch) -> World:
    world = World(tmp_path, install_portals, monkeypatch, upwork=100)
    world.env.mcp.responses[("find_jobs", "search")] = {"jobs": []}
    world.env.mcp.responses[("list_freelancer_proposals", "invitations")] = {
        "invitations": []
    }
    return world


def limited(seconds: float) -> PortalRateLimited:
    return PortalRateLimited("espera", wait_seconds=seconds)


# --- 1 y 2: qué se reintenta y cuándo ----------------------------------------


async def test_the_retry_of_a_portal_does_not_call_upwork_again(with_upwork) -> None:
    world = with_upwork
    world.acme.faults["search"] = limited(60)

    await world.tick()
    searches = world.upwork_calls("search")
    assert 0 < searches < 100
    assert world.upwork_calls("invitations") == 1

    for _ in range(3):
        await world.retry()

    assert world.upwork_calls("search") == searches
    assert world.upwork_calls("invitations") == 1
    assert world.acme.runs == [False, True, True, True]
    assert world.acme.seen.count("invitations") == 4
    assert world.beta.runs == [False]
    assert world.beta.seen.count("invitations") == 1


async def test_nothing_is_searched_when_there_is_nothing_to_resume(
    with_upwork,
) -> None:
    await with_upwork.service.run_searches(paced=True, resume=True)
    assert with_upwork.upwork_calls("search") == 0
    # Y la corrida normal que sigue no queda afectada.
    await with_upwork.service.run_searches(paced=True)
    assert with_upwork.upwork_calls("search") > 0


async def test_upwork_starts_again_after_its_own_limit(with_upwork) -> None:
    world = with_upwork
    code = "RATE_LIMIT_EXCEEDED"
    responses = world.env.mcp.responses
    responses[("find_jobs", "search")] = McpToolError(
        {"error": {"code": code, "message": code, "retry_after": 60}}
    )
    await world.tick()
    assert world.wait() == pytest.approx(60)
    before = world.upwork_calls("search")

    responses[("find_jobs", "search")] = {"jobs": []}
    await world.retry()

    assert world.upwork_calls("search") > before
    assert world.acme.runs == world.beta.runs == [False]
    assert world.retries() == []


async def test_an_expired_session_leaves_nothing_to_resume(with_upwork) -> None:
    world = with_upwork
    world.env.mcp.responses[("find_jobs", "search")] = CredentialsError("sin sesión")
    world.acme.faults["search"] = limited(60)
    await world.tick()
    before = len(world.env.mcp.calls)

    await world.retry()

    assert len(world.env.mcp.calls) == before


async def test_a_long_limit_does_not_hide_a_short_one(world) -> None:
    world.acme.faults["search"] = limited(7200)
    world.beta.faults["search"] = limited(30)

    await world.tick()
    assert world.wait() == pytest.approx(30)
    world.beta.faults.clear()
    await world.retry()

    assert world.beta.runs == [False, True]
    assert world.acme.runs == [False]
    # La espera de acme pasa del intervalo: la toma la búsqueda siguiente.
    assert world.retries() == []


async def test_each_portal_is_resumed_after_its_own_wait(world) -> None:
    world.acme.faults["search"] = limited(600)
    world.beta.faults["search"] = limited(30)

    await world.tick()
    world.acme.faults.clear()
    world.beta.faults.clear()
    await world.retry()
    assert (world.acme.runs, world.beta.runs) == ([False], [False, True])

    assert world.wait() == pytest.approx(569)
    await world.retry()
    assert (world.acme.runs, world.beta.runs) == ([False, True], [False, True])
    assert world.retries() == []


async def test_the_replies_of_the_other_portals_wait_for_the_next_tick(world) -> None:
    world.sent("acme")
    world.sent("beta")
    world.acme.faults["search"] = limited(60)
    await world.tick()
    world.env.db.set_kv("client_replies_last_poll", "")

    await world.retry()
    assert world.acme.seen.count("replies") == 2
    assert world.beta.seen.count("replies") == 1

    # El reintento no gasta el turno de beta.
    await world.tick(minutes=1)
    assert world.beta.seen.count("replies") == 2


@pytest.mark.parametrize("seconds", [float("inf"), float("nan"), 1e30])
async def test_an_impossible_wait_is_left_to_the_next_search(world, seconds) -> None:
    world.env.settings.search_interval_minutes = None
    error = limited(60)
    error.wait_seconds = seconds
    world.acme.faults["search"] = error
    await world.tick()
    assert world.retries() == []
    assert "search" in world.beta.seen


@pytest.mark.parametrize(
    ("value", "seconds"),
    [
        (30, 30.0),
        ("60", 60.0),
        (" 1.5 ", 1.5),
        (-4, 0.0),
        *((odd, None) for odd in ("", "ya", None, True, [60], {}, object())),
        *((odd, None) for odd in ("nan", "inf", float("nan"), float("-inf"))),
        ("Wed, 21 Oct 2026 07:28:00 GMT", None),
        pytest.param(10**400, None, id="huge"),
    ],
)
def test_the_wait_is_a_number_or_unknown(value, seconds) -> None:
    assert PortalRateLimited("espera", wait_seconds=value).wait_seconds == seconds


class Copied(PortalRateLimited):
    """Calcula su espera al leerla, sin cuidar lo que mandó el portal."""

    def __init__(self) -> None:
        RuntimeError.__init__(self, LEAK)

    @property
    def wait_seconds(self) -> float:
        return float("pronto")


class Unprintable:
    __hash__ = None

    def __str__(self) -> str:
        raise ValueError(SECRET)

    def __bool__(self) -> bool:
        raise ValueError(SECRET)


@dataclass(frozen=True)
class Frozen(PortalError):
    text: str = LEAK


def strange(kind: type[PortalError], **attributes) -> PortalError:
    error = kind(LEAK, wait_seconds=9) if kind is PortalRateLimited else kind(LEAK)
    for name, value in attributes.items():
        setattr(error, name, value)
    return error


ODD = {
    "text wait": lambda: PortalRateLimited("x", wait_seconds="60"),
    "no wait": lambda: PortalRateLimited("x", wait_seconds=None),
    "wait set later": lambda: strange(PortalRateLimited, wait_seconds="60"),
    "wait that raises": Copied,
    "local": lambda: strange(PortalRateLimited, local=Unprintable()),
    "portal list": lambda: strange(PortalError, portal=["acme"]),
    "portal of a limit": lambda: strange(PortalRateLimited, portal=Unprintable()),
    "code": lambda: strange(PortalError, code=Unprintable()),
    "notice": lambda: strange(PortalRejected, notice=Unprintable()),
    "message": lambda: PortalError(Unprintable()),
    "frozen": Frozen,
    "session": lambda: strange(PortalAuthNeeded, portal={"a": 1}),
}


@pytest.mark.parametrize("odd", ODD)
@pytest.mark.parametrize("method", ["search", "invitations", "replies", "query"])
async def test_nothing_odd_in_a_portal_error_stops_the_others(
    world, caplog, odd, method
) -> None:
    world.sent("acme")
    world.sent("beta")
    world.acme.faults[method] = ODD[odd]()
    if method == "query":
        texts = await world.bot.command("buscar", "python")
        assert len(texts) > 1
    else:
        texts = await world.tick()
        assert {"search", "invitations", "replies"} <= set(world.beta.seen)
    assert method in world.beta.seen
    assert SECRET not in caplog.text + "".join(texts + world.bot.notifier.messages)


@pytest.mark.parametrize(
    "notice",
    [
        Unprintable(),
        "un texto",
        Notice(["k"], "a", "b"),
        Notice("k", None, None),
        ValueError(SECRET),
    ],
)
@pytest.mark.parametrize("method", ["search", "invitations", "replies"])
async def test_an_odd_notice_does_not_stop_the_others(
    world, monkeypatch, notice, method
) -> None:
    def answer(self, exc):
        if isinstance(notice, Exception):
            raise notice
        return notice

    monkeypatch.setattr(world.acme, "notice", answer)
    world.sent("acme")
    world.sent("beta")
    world.acme.faults[method] = PortalAuthNeeded("sin sesión")
    await world.tick()
    assert {"search", "invitations", "replies"} <= set(world.beta.seen)
    # Y a lo que pide el dueño se le contesta igual.
    world.acme.faults = {"query": PortalAuthNeeded("sin sesión")}
    texts = await world.bot.command("buscar", "python")
    assert "sin sesión" in texts[-1]


async def test_a_limit_without_a_known_wait_is_left_to_the_next_search(world) -> None:
    world.acme.faults["search"] = PortalRateLimited("x", wait_seconds="mañana")
    world.beta.faults["search"] = limited(30)
    await world.tick()
    # El reintento es el de beta; a acme la toma la búsqueda siguiente.
    await world.retry()
    assert world.acme.runs == [False]
    await world.tick()
    assert world.acme.runs == [False, False]


async def test_a_limit_without_a_known_wait_is_told_without_a_time(world) -> None:
    world.acme.faults = {
        "search": PortalRateLimited("x", wait_seconds=None),
        "query": PortalRateLimited("x", wait_seconds=None),
    }
    texts = await world.bot.command("buscar", "python")
    assert texts[-1] == "Acme puso un límite de consultas."
    for _ in range(4):
        await world.tick()
    told = [text for text in world.bot.notifier.messages if "cortó" in text]
    assert told == [
        "Un límite de consultas de Acme cortó la búsqueda. Sigo solo en la próxima "
        "búsqueda; mientras tanto puede haber avisos sin revisar."
    ]


async def test_a_text_wait_is_used_as_its_number(world) -> None:
    world.acme.faults["search"] = PortalRateLimited("x", wait_seconds="60")
    await world.tick()
    assert world.wait() == pytest.approx(60)


async def test_a_normal_search_replaces_the_pending_retries(world) -> None:
    world.acme.faults["search"] = limited(600)
    await world.tick()
    assert len(world.retries()) == 1

    world.acme.faults.clear()
    await world.tick()

    assert world.acme.runs == [False, False]
    assert world.retries() == []


async def _busy(world, running) -> asyncio.Task:
    """Deja corriendo una búsqueda que ya pasó por acme y espera a beta."""
    task = asyncio.ensure_future(running)
    before = world.beta.seen.count("search")
    async with asyncio.timeout(60):
        while world.beta.seen.count("search") == before:
            await asyncio.sleep(0)
    assert world.service.search_in_progress
    return task


@pytest.mark.parametrize("holder", ["tick", "buscar"])
@pytest.mark.parametrize("first", ["acme", "upwork"])
async def test_a_retry_that_finds_a_search_running_is_not_lost(
    with_upwork, holder, first
) -> None:
    world = with_upwork
    calls = world.env.mcp.responses
    if first == "acme":
        world.acme.faults["search"] = limited(60)
    else:
        code = "RATE_LIMIT_EXCEEDED"
        calls[("find_jobs", "search")] = McpToolError(
            {"error": {"code": code, "message": code, "retry_after": 60}}
        )
    await world.tick()
    assert len(world.retries()) == 1

    gate = world.beta.faults["search"] = asyncio.Event()
    running = await _busy(
        world,
        world.tick(seconds=30) if holder == "tick" else world.bot.command("buscar"),
    )
    invited = world.acme.seen.count("invitations")
    searched = world.upwork_calls("search")
    for _ in range(3):
        # Ni se pierde, ni consulta nada, ni vuelve a intentarlo enseguida.
        await world.retry()
        assert world.wait() > 30
    assert world.acme.seen.count("invitations") == invited
    assert world.upwork_calls("search") == searched

    gate.set()
    await running
    assert len(world.retries()) == 1

    world.acme.faults.clear()
    calls[("find_jobs", "search")] = {"jobs": []}
    before = world.upwork_calls("search")
    runs = len(world.acme.runs)
    await world.retry()
    assert world.retries() == []
    if first == "acme":
        assert world.acme.runs[runs:] == [True]
    else:
        assert world.upwork_calls("search") > before


async def test_a_retry_that_loses_the_turn_at_the_last_moment_is_kept(world) -> None:
    world.acme.faults["search"] = limited(60)
    await world.tick()
    gate = world.acme.faults["invitations"] = asyncio.Event()
    world.beta.faults["search"] = other = asyncio.Event()

    retry = asyncio.ensure_future(world.retry())
    while world.acme.seen.count("invitations") < 2:
        await asyncio.sleep(0)
    running = await _busy(world, world.bot.command("buscar"))
    gate.set()
    await retry
    assert len(world.retries()) == 1

    other.set()
    await running
    world.acme.faults.clear()
    await world.retry()
    assert world.acme.runs[-1] is True
    assert world.retries() == []


async def test_a_scheduled_search_waits_for_the_retry_in_course(world) -> None:
    world.acme.faults["search"] = limited(60)
    await world.tick()
    gate = world.acme.faults["search"] = asyncio.Event()
    retry = asyncio.ensure_future(world.retry())
    async with asyncio.timeout(60):
        while world.acme.seen.count("search") < 2:
            await asyncio.sleep(0)

    ticks = [asyncio.ensure_future(world.tick(minutes=45)) for _ in range(2)]
    async with asyncio.timeout(60):
        while world.beta.seen.count("invitations") < 3:
            await asyncio.sleep(0)
    for _ in range(20):
        await asyncio.sleep(0)
    assert world.beta.runs == [False]
    # Lo que pide el dueño sigue recibiendo su respuesta enseguida.
    assert "en curso" in (await world.bot.command("buscar"))[-1]

    gate.set()
    await asyncio.gather(retry, *ticks)
    # Corre una vez al terminar el reintento, aunque hayan llegado dos.
    assert world.acme.runs == [False, True, False]
    assert world.beta.runs == [False, False]
    assert not world.service.search_in_progress


async def test_the_retry_does_not_move_the_turn_of_the_next_search(
    with_upwork,
) -> None:
    world = with_upwork
    responses = world.env.mcp.responses
    code = "RATE_LIMIT_EXCEEDED"
    responses[("find_jobs", "search")] = McpToolError(
        {"error": {"code": code, "message": code, "retry_after": 1200}}
    )
    world.service.searches = [
        item for item in world.service.searches if item["name"] == "u0"
    ]
    await world.tick()
    start = world.now
    # El reintento también se corta: la hora que vale es la de la primera corrida.
    await world.retry()
    # Con un aviso nuevo, porque una búsqueda vacía espera el doble.
    responses[("find_jobs", "search")] = {"jobs": [job_raw(id="u-1")]}
    await world.retry()
    assert world.upwork_calls("search") == 3

    world.now = start + timedelta(minutes=45)
    await world.tick(seconds=0.001)
    assert world.upwork_calls("search") == 4


# --- 3: un portal que no vuelve ----------------------------------------------


@pytest.fixture
def hang(portal_limit):
    """Se cuelga donde se ponga como fallo, y el tope común la corta."""
    yield portal_limit.hang
    assert portal_limit.hung == common.PORTAL_CALL_TIMEOUT_SECONDS


async def _within[T](awaitable) -> T:
    return await asyncio.wait_for(awaitable, 60)


async def test_a_hung_search_lets_the_next_portal_run(world, hang) -> None:
    world.acme.faults["search"] = hang
    await _within(world.tick())
    assert "search" in world.beta.seen
    assert world.service.search_in_progress is False


async def test_a_hung_detail_lets_the_next_portal_run(world, hang) -> None:
    world.acme.faults["get_job"] = hang
    await _within(world.tick())
    assert world.env.db.find_lead("beta", "beta-1") is not None
    assert world.service.search_in_progress is False


async def test_a_hung_query_lets_the_next_portal_run(world, hang) -> None:
    world.acme.faults["query"] = hang
    texts = await _within(world.bot.command("buscar", "python"))
    assert "TimeoutError" in texts[-1]
    assert "query" in world.beta.seen
    assert world.service.search_in_progress is False


async def test_a_hung_link_is_answered(world, hang) -> None:
    world.acme.faults["get_job"] = hang
    texts = await _within(world.bot.message("https://acme.example/jobs/7"))
    assert "TimeoutError" in texts[-1]


@pytest.mark.parametrize(
    ("method", "run"),
    [
        ("invitations", lambda world: world.tick()),
        ("replies", lambda world: world.tick()),
        ("outcomes", lambda world: world.bot.job("run_maintenance")),
    ],
)
async def test_a_hung_follow_up_lets_the_next_portal_run(
    world, hang, method, run
) -> None:
    world.sent("acme")
    world.sent("beta")
    world.acme.faults[method] = hang
    await _within(run(world))
    assert method in world.beta.seen


# --- 4: el mismo fallo no se avisa en cada vuelta -----------------------------


FAILURES = [
    ValueError("x"),
    SystemExit("x"),
    PortalError("x"),
    PortalPolicyRefused("x"),
]


def _about(texts: list[str], label: str) -> list[str]:
    """Los avisos sobre un portal, sin las tarjetas de sus invitaciones."""
    return [text for text in texts if label in text and "📩" not in text]


@pytest.mark.parametrize("error", FAILURES, ids=lambda exc: type(exc).__name__)
async def test_a_lasting_search_failure_is_told_once_a_day(world, error) -> None:
    world.acme.faults["search"] = error

    assert len(_about(await world.tick(), "Acme")) == 1
    for _ in range(22):
        assert await world.tick() == []
    assert len(_about(await world.tick(hours=2), "Acme")) == 1
    assert await world.tick() == []

    # Se recupera y vuelve a fallar: es un episodio nuevo.
    world.acme.faults.clear()
    assert await world.tick() == []
    world.acme.faults["search"] = error
    assert len(_about(await world.tick(), "Acme")) == 1


async def test_a_lasting_upwork_failure_is_told_once_a_day(
    with_upwork, monkeypatch
) -> None:
    world = with_upwork
    page = {"jobs": [job_raw(id="u-1")]}
    world.env.mcp.responses[("find_jobs", "search")] = page

    async def broken(*args, **kwargs):
        raise ValueError("x")

    monkeypatch.setattr(world.service.portals.get("upwork"), "get_job", broken)

    assert len(_about(await world.tick(), "Upwork")) == 1
    assert _about(await world.tick(), "Upwork") == []


async def test_every_portal_that_fails_is_told(world, caplog) -> None:
    world.acme.faults["search"] = ValueError("x")
    world.beta.faults["search"] = PortalError("sin servicio")

    texts = await world.tick()
    assert len(_about(texts, "Acme")) == 1
    assert len(_about(texts, "Beta")) == 1

    caplog.clear()
    assert await world.tick() == []
    assert "ValueError" in caplog.text
    assert "PortalError" in caplog.text


async def test_another_failure_of_the_same_portal_is_told(world) -> None:
    world.acme.faults["search"] = ValueError("x")
    await world.tick()
    world.acme.faults["search"] = KeyError("x")
    assert len(_about(await world.tick(), "KeyError")) == 1
    # Los dos ya se dijeron: alternar entre ellos no vuelve a avisar.
    world.acme.faults["search"] = ValueError("x")
    assert await world.tick() == []


@pytest.mark.parametrize("method", ["invitations", "replies"])
async def test_a_lasting_follow_up_failure_is_told_once_a_day(world, method) -> None:
    world.sent("acme")
    world.sent("beta")
    world.acme.faults[method] = ValueError("x")

    assert len(_about(await world.tick(), "Acme")) == 1
    for _ in range(22):
        assert await world.tick() == []
    assert len(_about(await world.tick(hours=2), "Acme")) == 1

    world.acme.faults.clear()
    assert _about(await world.tick(), "Acme") == []
    world.acme.faults[method] = ValueError("x")
    assert len(_about(await world.tick(), "Acme")) == 1


async def test_a_failure_that_could_not_be_sent_is_told_later(
    world, monkeypatch
) -> None:
    world.acme.faults["search"] = ValueError("x")
    send = world.env.notifier.send

    async def down(*args, **kwargs):
        raise RuntimeError("telegram caído")

    monkeypatch.setattr(world.service.notifier, "send", down)
    monkeypatch.setattr(world.bot.notifier, "send", down)
    try:
        await world.tick()
    except RuntimeError:
        pass
    monkeypatch.setattr(world.bot.notifier, "send", send)
    monkeypatch.setattr(world.service.notifier, "send", send)

    await world.tick()
    assert len(_about(world.env.notifier.messages, "Acme")) == 1


async def test_what_the_owner_asks_is_always_answered(world) -> None:
    world.acme.faults["search"] = PortalError("sin servicio")
    await world.tick()
    for _ in range(2):
        assert "sin servicio" in (await world.bot.command("buscar"))[-1]


async def test_an_expired_session_is_always_answered(world) -> None:
    world.acme.faults["search"] = world.acme.faults["query"] = PortalAuthNeeded("x")
    for args in ((), (), ("python",), ("python",)):
        texts = await world.bot.command("buscar", *args)
        assert len(_about(texts, "Acme")) == 1


@pytest.mark.parametrize("args", [(), ("python",)])
@pytest.mark.parametrize("language", ["es", "en"])
async def test_every_portal_that_fails_is_in_the_answer(
    world, args, language, caplog
) -> None:
    world.env.settings.ui_language = language
    method = "query" if args else "search"
    asked = {
        "es": ("No pude buscar:", "pidió esperar 60 s"),
        "en": ("Could not search:", "asked to wait 60 s"),
    }[language]
    cases = [
        (limited(60), PortalError(f"sin servicio {MAIL}"), asked[1], "sin servicio"),
        (ValueError(LEAK), PortalAuthNeeded("sin sesión"), "ValueError", "sin sesión"),
    ]
    for first, second, acme, beta in cases:
        world.acme.faults[method], world.beta.faults[method] = first, second
        for _ in range(2):
            answer = (await world.bot.command("buscar", *args))[-1]
            title, *lines = answer.splitlines()
            assert title.strip() == asked[0]
            assert [line.split(":")[0] for line in lines] == ["Acme", "Beta"]
            assert acme in lines[0] and beta in lines[1]
            assert SECRET not in answer + caplog.text
            assert MAIL not in answer + caplog.text


@pytest.mark.parametrize("args", [(), ("python",)])
async def test_each_portal_takes_one_line_of_the_answer(world, args) -> None:
    method = "query" if args else "search"
    world.acme.faults[method] = PortalError("sin servicio\r\n\nBeta: vuelve luego\n")
    world.beta.faults[method] = PortalError("")
    answer = (await world.bot.command("buscar", *args))[-1]
    assert answer.splitlines()[1:] == [
        "Acme: sin servicio Beta: vuelve luego",
        "Beta: PortalError",
    ]


async def test_a_limit_without_a_known_wait_is_in_the_answer(world) -> None:
    world.acme.faults["search"] = PortalRateLimited("x", wait_seconds=None)
    world.beta.faults["search"] = PortalError("caído")
    answer = (await world.bot.command("buscar"))[-1]
    assert answer.splitlines()[1:] == ["Acme: límite de consultas", "Beta: caído"]


async def test_a_failure_with_another_code_is_told(world) -> None:
    for code, told in (("A", 1), ("A", 0), ("B", 1)):
        error = world.acme.faults["search"] = PortalError("x")
        error.code = code
        assert len(_about(await world.tick(), "Acme")) == told


async def test_the_code_separates_two_problems_of_the_same_type(world) -> None:
    async def told(code: str | None) -> int:
        world.acme.faults["search"] = PortalError("falla", code=code)
        return len(_about(await world.tick(), "Acme"))

    codes = ("sin_servicio", "sin_servicio", "bloqueada", "bloqueada", None, None)
    assert [await told(code) for code in codes] == [1, 0, 1, 0, 1, 0]


async def test_unreadable_failure_marks_are_ignored(world) -> None:
    world.acme.faults["search"] = ValueError("x")
    await world.tick()
    for mark in ("{", "[]", '{"a": 1}'):
        world.env.db.set_kv("failure_told:search:acme", mark)
        assert len(_about(await world.tick(), "Acme")) == 1


# --- 5: el texto de un portal llega limpio ------------------------------------


def _clean(world, texts: list[str], logs: str) -> None:
    with contextlib.closing(sqlite3.connect(world.env.settings.db_path)) as db:
        stored = "\n".join(db.iterdump())
    for place in ("\n".join(texts), logs, stored):
        assert SECRET not in place
        assert MAIL not in place


@pytest.mark.parametrize("error", [PortalError(LEAK), RuntimeError(LEAK)])
@pytest.mark.parametrize(
    "ask",
    [
        lambda world: world.tick(),
        lambda world: world.bot.command("buscar"),
        lambda world: world.bot.command("buscar", "python"),
        lambda world: world.bot.message("https://acme.example/jobs/7"),
        lambda world: world.bot.job("run_maintenance"),
    ],
    ids=["tick", "buscar", "buscar-texto", "enlace", "mantenimiento"],
)
async def test_the_text_of_a_portal_error_is_cleaned(world, caplog, error, ask) -> None:
    caplog.set_level("DEBUG")
    world.sent("acme")
    for method in ("search", "query", "get_job", "invitations", "outcomes", "replies"):
        world.acme.faults[method] = error

    texts = await ask(world)

    _clean(world, texts, caplog.text)


async def test_the_cleaned_text_keeps_the_rest(world) -> None:
    world.acme.faults["search"] = PortalError(LEAK)
    assert "fallo con" in (await world.bot.command("buscar"))[-1]


async def test_a_chained_error_of_a_portal_is_not_logged(world, caplog) -> None:
    error = RuntimeError("limpio")
    error.__cause__ = ValueError(LEAK)
    world.acme.faults["get_job"] = error
    await world.bot.message("https://acme.example/jobs/7")
    assert "RuntimeError" in caplog.text
    assert SECRET not in caplog.text


async def test_a_notice_of_the_portal_hides_its_secrets(world, monkeypatch) -> None:
    monkeypatch.setattr(
        world.acme, "notice", lambda self, exc: Notice("k", str(exc), str(exc))
    )
    world.acme.faults["search"] = PortalAuthNeeded(LEAK)
    texts = await world.tick()
    assert SECRET not in "\n".join(texts)
    assert any("fallo con" in text for text in texts)


async def test_an_error_without_a_known_portal_keeps_only_its_type(world) -> None:
    error = PortalError(LEAK)
    error.portal = "otro"
    assert world.service.portal_error_text(error) == "PortalError"


async def test_the_session_notice_is_not_affected(world) -> None:
    world.acme.faults["search"] = PortalAuthNeeded(LEAK)
    texts = await world.tick()
    assert len(_about(texts, "Acme")) == 1
    assert SECRET not in "\n".join(texts)


# --- `enabled` escrito como número -------------------------------------------


@pytest.mark.parametrize("on", [1, "1"])
@pytest.mark.parametrize("off", [0, "0", 2, -1, 1.5])
async def test_a_tick_searches_the_portal_enabled_with_a_one(
    tmp_path, install_portals, monkeypatch, on, off
) -> None:
    world = World(tmp_path, install_portals, monkeypatch, upwork=0, enabled=(on, off))
    await world.tick()
    assert {"search", "invitations"} <= set(world.acme.seen)
    assert world.beta.seen == []


# --- un `enabled` que no se entiende -----------------------------------------


@pytest.mark.parametrize("language", ["es", "en"])
async def test_an_unreadable_enabled_is_told_at_start_and_in_the_status(
    tmp_path, install_portals, monkeypatch, language
) -> None:
    world = World(
        tmp_path, install_portals, monkeypatch, upwork=0, enabled=("x-privado", "y")
    )
    world.env.settings.ui_language = language
    started = await world.bot._texts(world.bot.app.post_init(world.bot.app))
    expected = {
        "es": "Portal acme apagado: sources.acme.enabled debe ser true/false, yes/no, "
        "y/n, on/off o 1/0",
        "en": "Portal acme is off: sources.acme.enabled must be true/false, yes/no, "
        "y/n, on/off or 1/0",
    }[language]
    assert started == [expected]
    status = world.service.status_text()
    assert expected in status.splitlines()
    assert "x-privado" not in status
    assert "sources.beta" not in status

    await world.tick()
    assert (world.acme.seen, "search" in world.beta.seen) == ([], True)


async def test_a_readable_config_says_nothing_at_start(world, monkeypatch) -> None:
    assert await world.bot._texts(world.bot.app.post_init(world.bot.app)) == []
    assert "sources." not in world.service.status_text()


async def test_the_bot_starts_when_the_warning_cannot_be_sent(
    tmp_path, install_portals, monkeypatch, caplog
) -> None:
    world = World(
        tmp_path, install_portals, monkeypatch, upwork=0, enabled=("quizás", True)
    )

    async def down(*args, **kwargs):
        raise RuntimeError("telegram caído")

    monkeypatch.setattr(world.bot.notifier, "send", down)
    await world.bot.app.post_init(world.bot.app)
    assert "aviso de configuración no salió: RuntimeError" in caplog.text
