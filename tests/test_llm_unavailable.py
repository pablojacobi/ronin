"""Sin modelo disponible y sin `llm.fallback`: los avisos esperan en `new`."""

from __future__ import annotations

import json
import subprocess
from datetime import timedelta

import httpx
import pytest

from ronin.config import LlmProvider
from ronin.llm import LlmError, LlmUnavailable, ProfileError
from ronin.llm.claude_cli import ClaudeCli
from ronin.llm.openai_compat import OpenAICompatible
from tests.conftest import job_raw, use_upwork

SEARCH = ("find_jobs", "search")
GET_JOB = ("find_jobs", "get")
INVITATIONS = ("list_freelancer_proposals", "invitations")
REFUSED = "api respondió HTTP 401: revisa la clave"
NOTICE = f"No puedo puntuar: {REFUSED}; reintento en la próxima búsqueda."


JOB_URL = "https://www.upwork.com/jobs/~1234567890"


def _waiting(title: str) -> str:
    return (
        f"Te invitaron a «{title}» y todavía no puedo puntuar el aviso; "
        f"lo reintento solo.\n{JOB_URL}"
    )


def _http(status: int) -> LlmUnavailable:
    return LlmUnavailable(f"HTTP {status}", f"HTTP {status}")


def _refused(*, every_call: bool = True) -> LlmUnavailable:
    return LlmUnavailable(
        REFUSED, "api returned HTTP 401: check the key", every_call=every_call
    )


def _jobs(env, *ids: str) -> None:
    use_upwork(env)
    env.mcp.responses[SEARCH] = {"jobs": [job_raw(id=job_id) for job_id in ids]}


def _statuses(env) -> dict[str, str]:
    return {lead.job_id: lead.status for lead in env.db.list_leads()}


# ----------------------------------------------------------------------------
# Qué error es cada fallo del proveedor
# ----------------------------------------------------------------------------
def _call_http(tmp_path, handler, *, api_key_env: str = "") -> dict:
    provider = LlmProvider(
        name="api",
        type="openai",
        base_url="https://api.example.com/v1",
        api_key_env=api_key_env,
    )
    client = OpenAICompatible(
        provider, config_dir=tmp_path, transport=httpx.MockTransport(handler)
    )
    return client.complete("p", {}, model="m", effort="low", timeout=1)


@pytest.mark.parametrize(
    ("status", "every_call"),
    [
        (302, True),
        (400, False),
        (401, True),
        (402, False),
        (403, False),
        (404, True),
        (429, False),
        (500, False),
        (503, False),
    ],
)
def test_http_refusals_are_unavailability(tmp_path, status, every_call) -> None:
    with pytest.raises(LlmUnavailable) as exc:
        _call_http(tmp_path, lambda request: httpx.Response(status))
    assert exc.value.every_call is every_call


@pytest.mark.parametrize(
    ("failure", "every_call"),
    [(httpx.ConnectError("no"), True), (httpx.ReadTimeout("slow"), False)],
)
def test_network_failures_are_unavailability(tmp_path, failure, every_call) -> None:
    def handler(request):
        raise failure

    with pytest.raises(LlmUnavailable) as exc:
        _call_http(tmp_path, handler)
    assert exc.value.every_call is every_call


def test_missing_key_is_unavailability(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("EXAMPLE_API_KEY", raising=False)
    with pytest.raises(LlmUnavailable) as exc:
        _call_http(
            tmp_path,
            lambda request: httpx.Response(200),
            api_key_env="EXAMPLE_API_KEY",
        )
    assert exc.value.every_call is True


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(413),
        httpx.Response(200, text="<html>"),
        httpx.Response(200, json={"choices": [{"message": {"content": "hola"}}]}),
    ],
    ids=["too-large", "not-json", "no-object"],
)
def test_unusable_answers_are_not_unavailability(tmp_path, response) -> None:
    with pytest.raises(LlmError) as exc:
        _call_http(tmp_path, lambda request: response)
    assert not isinstance(exc.value, LlmUnavailable)


def _call_cli(monkeypatch, result) -> dict:
    def run(command, **kwargs):
        if isinstance(result, Exception):
            raise result
        code, stdout = result
        return subprocess.CompletedProcess(command, code, stdout, "")

    monkeypatch.setattr(subprocess, "run", run)
    return ClaudeCli("claude").complete("p", {}, model="m", effort="low", timeout=1)


@pytest.mark.parametrize(
    ("result", "every_call"),
    [
        (FileNotFoundError("claude"), True),
        (subprocess.TimeoutExpired("claude", 1), False),
        ((1, ""), False),
        ((0, json.dumps({"is_error": True})), False),
    ],
    ids=["missing", "timeout", "exit-code", "is-error"],
)
def test_cli_failures_are_unavailability(monkeypatch, result, every_call) -> None:
    with pytest.raises(LlmUnavailable) as exc:
        _call_cli(monkeypatch, result)
    assert exc.value.every_call is every_call


@pytest.mark.parametrize("stdout", ["nada", json.dumps({"result": "nada"}), "{}"])
def test_cli_unusable_output_is_not_unavailability(monkeypatch, stdout) -> None:
    with pytest.raises(LlmError) as exc:
        _call_cli(monkeypatch, (0, stdout))
    assert not isinstance(exc.value, LlmUnavailable)


# ----------------------------------------------------------------------------
# Qué pasa con los avisos
# ----------------------------------------------------------------------------
async def test_refused_key_keeps_the_jobs_and_tells_once(env) -> None:
    _jobs(env, "a", "b", "c")
    env.llm.score_error = _refused()

    await env.service.search_query("python")
    await env.service.search_query("python")

    # Una llamada por búsqueda: las demás fallarían igual.
    assert env.llm.score_calls == 2
    assert env.mcp.count("find_jobs") == 4  # la lista y un detalle, dos veces
    # La segunda pregunta va a un aviso que todavía no falló.
    assert _statuses(env) == {"a": "new", "b": "new"}
    assert env.notifier.messages == [NOTICE]
    assert "3 ofertas" in env.service.last_search_summary
    assert "0 con error · 3 pendientes para la próxima" in (
        env.service.last_search_summary
    )

    env.llm.score_error = None
    await env.service.search_query("python")
    assert _statuses(env) == {"a": "carded", "b": "carded", "c": "carded"}


async def test_failure_that_may_be_of_one_job_does_not_stop_the_rest(env) -> None:
    _jobs(env, "a", "b", "c")
    score = env.llm.score

    def fake(rubric, job, **kwargs):
        if job["job_id"] == "a":
            raise _refused(every_call=False)
        return score(rubric, job, **kwargs)

    env.llm.score = fake
    await env.service.search_query("python")

    assert _statuses(env) == {"a": "new", "b": "carded", "c": "carded"}
    assert "1 pendiente para la próxima" in env.service.last_search_summary


async def test_unusable_answer_still_leaves_the_job_in_error(env) -> None:
    _jobs(env, "a", "b")
    env.llm.score_error = LlmError("JSON inválido")

    await env.service.search_query("python")

    assert _statuses(env) == {"a": "error", "b": "error"}
    assert sum("Queda en error" in text for text in env.notifier.messages) == 2


async def test_missing_profile_waits_without_fallback(env) -> None:
    _jobs(env, "a", "b")
    env.llm.score_error = ProfileError("falta profile.md", "profile.md is missing")

    await env.service.search_query("python")

    assert _statuses(env) == {"a": "new"}
    assert env.notifier.messages == [
        "No puedo puntuar: falta profile.md; reintento en la próxima búsqueda."
    ]


async def test_saved_search_without_a_model_is_not_an_empty_search(env) -> None:
    _jobs(env, "a")
    env.llm.score_error = _refused()

    for _ in range(3):
        await env.service.run_searches(manual=True)

    # Con fallos acumulados la búsqueda se espaciaría.
    assert json.loads(env.db.get_kv("search_state:python"))["failures"] == 0


async def test_source_stops_and_keeps_the_rest_for_the_next_run(
    env, monkeypatch
) -> None:
    raws = [job_raw(id=job_id) for job_id in ("a", "b", "c")]

    async def jobs(portal):
        return len(raws), raws, 0

    monkeypatch.setattr("ronin.service.searches._portal_jobs", jobs)
    env.service.sources = {"hn": {"enabled": True}}
    env.llm.score_error = _refused()

    await env.service.run_source_now("hn")

    assert env.llm.score_calls == 1
    assert _statuses(env) == {"a": "new"}
    assert env.notifier.messages == [NOTICE]
    assert "3 pendientes para la próxima" in env.service.last_search_summary

    env.llm.score_error = None
    await env.service.run_source_now("hn")
    assert set(_statuses(env)) == {"a", "b", "c"}
    assert "new" not in _statuses(env).values()


async def test_invitation_is_scored_when_the_model_comes_back(env) -> None:
    use_upwork(env)
    env.mcp.responses[INVITATIONS] = {
        "invitations": [{"id": "inv-1", "jobPosting": {"id": "555", "title": "Job"}}],
        "pageInfo": {"hasNextPage": False, "endCursor": None},
    }
    env.mcp.responses[GET_JOB] = {"job": job_raw(id="555")}
    env.llm.score_error = _refused()

    await env.service.sync_invitations()
    assert _statuses(env) == {"555": "new"}
    assert env.notifier.messages == [_waiting("Python automation"), NOTICE]
    await env.service.sync_invitations()
    assert len(env.notifier.messages) == 2

    env.llm.score_error = None
    (lead,) = await env.service.sync_invitations()
    assert (lead.status, lead.meta["invited"]) == ("carded", True)
    assert await env.service.sync_invitations() == []


@pytest.mark.parametrize("language", ["es", "en"])
async def test_job_sent_by_the_owner_always_gets_an_answer(env, language) -> None:
    env.settings.ui_language = language
    env.llm.score_error = _refused()
    expected = {
        "es": f"No pude puntuar «Mi aviso»: {REFUSED}. Mándamelo de nuevo más tarde.",
        "en": "I could not score “Mi aviso”: api returned HTTP 401: check the key. "
        "Send it to me again later.",
    }[language]

    first = await env.service.ingest_pasted("Mi aviso\nPython y FastAPI")
    await env.service.ingest_pasted("Mi aviso\nPython y FastAPI")

    assert first.status == "new"
    assert env.notifier.messages == [expected, expected]

    env.llm.score_error = None
    again = await env.service.ingest_pasted("Mi aviso\nPython y FastAPI")
    assert (again.id, again.status) == (first.id, "carded")


# ----------------------------------------------------------------------------
# Fallos seguidos: cuándo es un corte y cuándo es el aviso
# ----------------------------------------------------------------------------
def _source(env, monkeypatch, *ids: str, **config) -> list[str]:
    """Una fuente con esos avisos. La lista devuelta se puede cambiar entre corridas."""
    current = list(ids)

    async def jobs(portal):
        raws = [job_raw(id=job_id, title=f"Job {job_id}") for job_id in current]
        return len(raws), raws, 0

    monkeypatch.setattr("ronin.service.searches._portal_jobs", jobs)
    env.service.sources = {"hn": {"enabled": True, **config}}
    return current


def _failing(env, *ids: str, status: int = 400) -> list[str]:
    """El modelo falla con esos avisos y puntúa los demás. Devuelve lo que le piden."""
    asked: list[str] = []
    score = env.llm.score

    def fake(rubric, job, **kwargs):
        asked.append(job["job_id"])
        if job["job_id"] in ids:
            raise _http(status)
        return score(rubric, job, **kwargs)

    env.llm.score = fake
    return asked


def _after(env, hours: float) -> None:
    now = env.service.clock() + timedelta(hours=hours)
    env.service.clock = lambda: now


def _notices(env, text: str) -> list[str]:
    return [message for message in env.notifier.messages if text in message]


async def test_exhausted_quota_costs_one_call_per_run(env, monkeypatch) -> None:
    ids = [str(number) for number in range(100)]
    _source(env, monkeypatch, *ids, max_new_per_run=15)
    asked = _failing(env, *ids, status=429)

    calls = []
    for _ in range(3):
        before = len(asked)
        await env.service.run_source_now("hn")
        calls.append(len(asked) - before)

    assert calls == [3, 1, 1]
    assert set(_statuses(env).values()) == {"new"}
    assert env.notifier.messages == [
        "No puedo puntuar: HTTP 429; reintento en la próxima búsqueda."
    ]
    assert "100 pendientes para la próxima" in env.service.last_search_summary


async def test_job_that_always_fails_ends_in_error(env, monkeypatch) -> None:
    current = _source(env, monkeypatch, "bad")
    asked = _failing(env, "bad")

    statuses = []
    for number in range(6):
        current[:] = ["bad", f"good{number}"]
        await env.service.run_source_now("hn")
        statuses.append(_statuses(env)["bad"])

    # El primer fallo no cuenta: todavía no hay otro anterior con qué compararlo.
    assert statuses == ["new", "new", "new", "error", "error", "error"]
    assert asked.count("bad") == 4
    assert _notices(env, "No puedo puntuar") == []
    assert _notices(env, "Queda en error") == [
        "Error al puntuar «Job bad»: HTTP 400. Queda en error."
    ]


async def test_alternating_failures_are_not_an_outage(env, monkeypatch) -> None:
    ids = [f"{kind}{number}" for number in range(5) for kind in ("bad", "good")]
    _source(env, monkeypatch, *ids)
    asked = _failing(env, *(job_id for job_id in ids if "bad" in job_id), status=429)

    await env.service.run_source_now("hn")

    assert asked == ids
    assert _notices(env, "puntuar") == []
    assert "5 pendientes para la próxima" in env.service.last_search_summary


async def test_each_outage_is_told_once(env, monkeypatch) -> None:
    current = _source(env, monkeypatch, "a", "b", "c", "d")
    for hours, ids in ((0, ["a", "b", "c", "d"]), (6, ["e", "f", "g"])):
        _after(env, hours)
        current[:] = ids
        env.llm.score_error = _http(429)
        await env.service.run_source_now("hn")
        await env.service.run_source_now("hn")
        env.llm.score_error = None
        await env.service.run_source_now("hn")
        assert "new" not in _statuses(env).values()

    assert len(_notices(env, "No puedo puntuar")) == 2


async def test_outage_adds_no_tries(env, monkeypatch) -> None:
    _source(env, monkeypatch, "a")
    env.llm.score_error = _http(429)
    for _ in range(10):
        await env.service.run_source_now("hn")
    assert _statuses(env) == {"a": "new"}
    assert "tries" not in env.db.list_leads()[0].meta["score_retry"]


async def test_retries_are_asked_after_the_cap_of_new_jobs(env, monkeypatch) -> None:
    current = _source(env, monkeypatch, "bad", max_new_per_run=1)
    asked = _failing(env, "bad")
    await env.service.run_source_now("hn")

    current[:] = ["bad", "x", "y"]
    await env.service.run_source_now("hn")

    assert asked == ["bad", "x", "bad"]
    assert "2 pendientes para la próxima" in env.service.last_search_summary


def _two_searches(env, first: list[str], second: list[str]) -> None:
    use_upwork(env)
    env.service.searches = [
        {"name": name, "query": name, "enabled": True} for name in ("one", "two")
    ]

    def rows(args):
        ids = first if "one" in json.dumps(args) else second
        return {"jobs": [job_raw(id=job_id) for job_id in ids]}

    env.mcp.responses[SEARCH] = rows


async def test_outage_costs_one_call_for_all_the_saved_searches(env) -> None:
    _two_searches(env, ["a", "b"], ["c", "d"])
    env.llm.score_error = _refused()
    await env.service.run_searches(manual=True)
    assert env.llm.score_calls == 1
    await env.service.run_searches(manual=True)
    assert env.llm.score_calls == 2
    assert env.notifier.messages == [NOTICE]


async def test_bad_jobs_of_one_search_do_not_block_the_next(env) -> None:
    second: list[str] = []
    _two_searches(env, ["a", "b", "c"], second)
    asked = _failing(env, "a", "b", "c")
    await env.service.run_searches(manual=True)
    assert asked == ["a", "b", "c"]

    second.append("good")
    await env.service.run_searches(manual=True)

    # Solo hay una pregunta: va primero al aviso que nunca falló.
    assert asked[3] == "good"
    assert _statuses(env)["good"] == "carded"


async def test_only_retries_left_still_get_the_one_call(env) -> None:
    _two_searches(env, ["a"], ["b"])
    env.llm.score_error = _refused()
    for _ in range(3):
        await env.service.run_searches(manual=True)
    assert env.llm.score_calls == 3

    env.llm.score_error = None
    await env.service.run_searches(manual=True)
    assert _statuses(env) == {"a": "carded", "b": "carded"}


async def test_tries_survive_the_daily_cleanup(env, monkeypatch) -> None:
    _source(env, monkeypatch, "a")
    env.llm.score_error = _http(400)
    await env.service.run_source_now("hn")
    env.db.purge_derived(env.service.clock() + timedelta(days=2))
    assert env.db.list_leads()[0].meta["score_retry"]["failed_at"] == 1


# ----------------------------------------------------------------------------
# Avisos en espera que ninguna búsqueda trae de nuevo
# ----------------------------------------------------------------------------
WAITING = (
    "No pude puntuar estos avisos. Los reintento solo si una búsqueda los trae de "
    "nuevo; si te interesan, revísalos:"
)


async def test_a_waiting_job_keeps_its_title_until_it_is_told(env, monkeypatch) -> None:
    current = _source(env, monkeypatch, "g", "x", max_age_hours=999)
    _failing(env, "x", status=500)
    for _ in range(8):
        await env.service.run_source_now("hn")
        _after(env, 3.5)
    # 28 h después de llegar: la limpieza pasa antes de que toque avisarlo.
    await env.service.maintenance()
    current[:] = []
    titles = {lead.job_id: lead.title for lead in env.db.list_leads()}
    assert titles == {"g": "", "x": "Job x"}
    lead = env.db.find_lead("hn", "x")
    assert env.db.get_raw(lead.id) is None

    _after(env, 3)
    await env.service.maintenance()
    assert _notices(env, WAITING) == [f"{WAITING}\n«Job x»\n{JOB_URL}"]
    assert env.db.get_lead(lead.id).title == ""


async def test_a_title_does_not_wait_forever_for_a_message_that_fails(
    env, monkeypatch
) -> None:
    _source(env, monkeypatch, "x", max_age_hours=999)
    _failing(env, "x", status=500)
    await env.service.run_source_now("hn")

    async def down(*_args, **_kwargs):
        raise RuntimeError("sin red")

    monkeypatch.setattr(env.service.notifier, "send", down)
    _after(env, 23)
    env.db.purge_derived(env.service.clock() - timedelta(hours=1))
    assert env.db.list_leads()[0].title == ""


async def test_job_that_left_the_search_is_named_once(env, monkeypatch) -> None:
    current = _source(env, monkeypatch, "g", "x", max_age_hours=999)
    asked = _failing(env, "x", status=500)
    await env.service.run_source_now("hn")
    current[:] = ["newer"]
    await env.service.run_source_now("hn")

    _after(env, 5.9)
    await env.service.notify_waiting_jobs()
    assert _notices(env, WAITING) == []

    _after(env, 0.2)
    for _ in range(3):
        await env.service.notify_waiting_jobs()
        _after(env, 7)
    assert _notices(env, WAITING) == [f"{WAITING}\n«Job x»\n{JOB_URL}"]

    # Sigue en `new`: si vuelve, se puntúa. Si falla otra vez, no se repite.
    current[:] = ["x"]
    await env.service.run_source_now("hn")
    _after(env, 7)
    await env.service.notify_waiting_jobs()
    assert (asked.count("x"), _statuses(env)["x"]) == (2, "new")
    assert len(_notices(env, WAITING)) == 1


async def test_quota_that_runs_out_every_run(env, monkeypatch) -> None:
    current = _source(env, monkeypatch, max_new_per_run=15)
    score = env.llm.score
    left = 0

    def quota(rubric, job, **kwargs):
        nonlocal left
        if left == 0:
            raise _http(429)
        left -= 1
        return score(rubric, job, **kwargs)

    env.llm.score = quota
    for run in range(8):
        left = 5
        current[:] = [f"{run}-{number}" for number in range(9)]
        await env.service.run_source_now("hn")
        await env.service.notify_waiting_jobs()
        _after(env, 1)

    # Un corte por corrida: se avisa a las 0 y a las 6 horas.
    assert len(_notices(env, "No puedo puntuar")) == 2
    assert len(env.db.list_leads(status="new")) == 24
    assert len(_notices(env, WAITING)) == 1

    _after(env, 7)
    await env.service.notify_waiting_jobs()
    last = env.notifier.messages[-1]
    assert last.count("«") == 10
    assert last.endswith("\nY 11 más (21 en total).")
    assert all(
        lead.meta["score_retry"]["told"] for lead in env.db.list_leads(status="new")
    )


async def test_profile_notice_has_no_gap(env, monkeypatch) -> None:
    current = _source(env, monkeypatch)
    for number in range(2):
        current[:] = [f"bad{number}"]
        env.llm.score_error = ProfileError("falta el perfil", "no profile")
        await env.service.run_source_now("hn")
        current[:] = [f"good{number}"]
        env.llm.score_error = None
        await env.service.run_source_now("hn")
    assert len(_notices(env, "falta el perfil")) == 2


async def test_waiting_jobs_are_named_during_an_outage_and_not_the_untried(
    env, monkeypatch
) -> None:
    _source(env, monkeypatch, "a", "b", "c", "d")
    env.llm.score_error = _http(429)
    await env.service.run_source_now("hn")
    env.settings.ui_language = "en"
    _after(env, 7)
    await env.service.notify_waiting_jobs()
    assert env.notifier.messages[-1] == (
        "I could not score these jobs. I only retry them if a search brings them back; "
        "if they interest you, check them:\n"
        + "\n".join(f"“Job {job_id}”\n{JOB_URL}" for job_id in "abc")
    )


async def test_maintenance_names_the_waiting_jobs_before_the_cleanup(
    env, monkeypatch
) -> None:
    _source(env, monkeypatch, "x")
    env.llm.score_error = _http(500)
    await env.service.run_source_now("hn")
    _after(env, 48)
    await env.service.maintenance()
    assert _notices(env, WAITING) == [f"{WAITING}\n«Job x»\n{JOB_URL}"]
    assert env.db.list_leads()[0].title == ""


async def test_jobs_already_told_by_title_are_not_repeated(env) -> None:
    _invite(env, "i1")
    env.llm.score_error = _http(500)
    await env.service.sync_invitations()
    await env.service.ingest_pasted("Mi aviso\nPython y FastAPI")
    told = list(env.notifier.messages)
    assert len(told) == 2
    _after(env, 7)
    await env.service.notify_waiting_jobs()
    assert env.notifier.messages == told


async def test_waiting_notice_that_could_not_be_sent_is_tried_again(
    env, monkeypatch
) -> None:
    _source(env, monkeypatch, "x")
    env.llm.score_error = _http(500)
    await env.service.run_source_now("hn")
    _after(env, 7)
    with monkeypatch.context() as patch:

        async def fails(*args, **kwargs):
            raise ConnectionError

        patch.setattr(env.notifier, "send", fails)
        await env.service.notify_waiting_jobs()
    await env.service.notify_waiting_jobs()
    assert len(_notices(env, WAITING)) == 1


# ----------------------------------------------------------------------------
# Invitaciones
# ----------------------------------------------------------------------------
def _invite(env, *ids: str) -> None:
    use_upwork(env)
    env.mcp.responses[INVITATIONS] = {
        "invitations": [
            {"id": f"inv-{job_id}", "jobPosting": {"id": job_id}} for job_id in ids
        ],
        "pageInfo": {"hasNextPage": False, "endCursor": None},
    }

    def detail(args):
        text = json.dumps(args)
        job_id = next(job_id for job_id in ids if f'"{job_id}"' in text)
        return {"job": job_raw(id=job_id, title=f"Job {job_id}")}

    env.mcp.responses[GET_JOB] = detail


async def test_failed_invitations_do_not_hold_back_the_new_ones(env) -> None:
    ids = [f"i{number}" for number in range(1, 8)]
    _invite(env, *ids)
    asked = _failing(env, *ids[:5])

    for _ in range(4):
        await env.service.sync_invitations()

    statuses = _statuses(env)
    assert (statuses["i6"], statuses["i7"]) == ("carded", "carded")
    for job_id in ids[:5]:
        assert len(_notices(env, _waiting(f"Job {job_id}"))) == 1
    # 3 hasta el corte; 2 nuevas y 3 reintentos; una por vuelta después.
    assert len(asked) == 3 + 5 + 1 + 1


async def test_invitations_are_told_when_the_outage_was_already_told(env) -> None:
    ids = ["i1", "i2", "i3", "i4"]
    _jobs(env, "a")
    env.llm.score_error = _refused()
    await env.service.search_query("python")
    assert env.notifier.messages == [NOTICE]

    _invite(env, *ids)
    await env.service.sync_invitations()

    assert env.llm.score_calls == 2  # la de la búsqueda y una sola más
    assert env.notifier.messages[1:] == [_waiting(f"Job {job_id}") for job_id in ids]

    env.llm.score_error = None
    await env.service.sync_invitations()
    assert all(_statuses(env)[job_id] == "carded" for job_id in ids)


async def test_retried_invitations_use_the_cap_only_when_scored(env) -> None:
    ids = ["i1", "i2", "i3"]
    _invite(env, *ids)
    env.llm.score_error = _refused()
    await env.service.sync_invitations()
    env.llm.score_error = None
    env.settings.invitations_max_new_per_tick = 2

    assert len(await env.service.sync_invitations()) == 2
    assert len(await env.service.sync_invitations()) == 1


async def test_invitation_to_a_waiting_job_sends_its_card_in_an_outage(env) -> None:
    _jobs(env, "i1", "i2")
    env.llm.score_error = _http(429)
    await env.service.search_query("python")
    _invite(env, "i1", "i2")

    await env.service.sync_invitations()

    # La tercera falla y ahí se corta: la segunda tarjeta sale sin preguntar.
    assert env.llm.score_calls == 3
    assert _statuses(env) == {"i1": "carded", "i2": "carded"}
    assert len(_notices(env, "No puedo puntuar")) == 1
    assert "score_retry" not in env.db.list_leads()[0].meta


async def test_waiting_invitation_text_in_english(env) -> None:
    env.settings.ui_language = "en"
    _invite(env, "i1")
    env.llm.score_error = _http(429)
    await env.service.sync_invitations()
    assert env.notifier.messages == [
        "You were invited to “Job i1” and I cannot score the job yet; "
        f"I will retry on my own.\n{JOB_URL}"
    ]
