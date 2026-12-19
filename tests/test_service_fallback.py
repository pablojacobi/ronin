from __future__ import annotations

from ronin.config import FallbackProvider
from ronin.llm import LlmError
from tests.conftest import job_raw

QUOTA_MESSAGE = (
    "No hay modelo disponible para puntuar; reintento en la próxima búsqueda."
)


def _enable_fallback(env) -> None:
    env.settings.llm_fallback = [
        FallbackProvider(
            name="hive",
            base_url="https://api.thehive.ai",
            model="hive-model",
            api_key_env="HIVE_API_KEY",
            sources=("upwork", "hn", "wwr"),
        )
    ]


async def test_all_providers_fail_scoring_leaves_new_and_notifies_once(env) -> None:
    _enable_fallback(env)
    env.llm.score_error = LlmError("sin cupo")

    first = await env.service.ingest_job(job_raw())

    assert first.status == "new"
    assert env.db.get_lead(first.id).status == "new"
    assert env.notifier.messages.count(QUOTA_MESSAGE) == 1
    assert not any("Queda en error" in message for message in env.notifier.messages)

    second = await env.service.ingest_job(job_raw())
    assert second.id == first.id
    assert env.db.get_lead(first.id).status == "new"
    assert env.notifier.messages.count(QUOTA_MESSAGE) == 1


async def test_successful_score_clears_quota_notification(env) -> None:
    _enable_fallback(env)
    env.llm.score_error = LlmError("sin cupo")
    await env.service.ingest_job(job_raw())
    assert env.notifier.messages.count(QUOTA_MESSAGE) == 1
    assert env.db.get_kv("score_unavailable_notified") == "1"

    env.llm.score_error = None
    carded = await env.service.ingest_job(job_raw())
    assert carded.status == "carded"
    assert env.db.get_kv("score_unavailable_notified") == "0"

    env.llm.score_error = LlmError("sin cupo")
    await env.service.ingest_job(job_raw(id="other"))
    assert env.notifier.messages.count(QUOTA_MESSAGE) == 2


async def test_non_llm_score_error_still_marks_error_with_fallback(env) -> None:
    _enable_fallback(env)
    env.llm.score_error = TypeError("boom")
    lead = await env.service.ingest_job(job_raw())
    assert lead.status == "error"
    assert any("Error inesperado al puntuar" in m for m in env.notifier.messages)


async def test_draft_from_fallback_marks_card(env) -> None:
    _enable_fallback(env)
    env.llm.last_fallback_provider = "hive"
    lead = await env.service.ingest_job(job_raw())
    assert lead.status == "carded"
    assert env.notifier.messages[0].count("Borrador de respaldo") == 1


async def test_draft_from_primary_does_not_mark_card(env) -> None:
    lead = await env.service.ingest_job(job_raw())
    assert lead.status == "carded"
    assert "Borrador de respaldo" not in env.notifier.messages[0]


async def test_caller_passes_source_down(env) -> None:
    lead = await env.service.ingest_job(job_raw())
    assert lead.status == "carded"
    assert env.llm.score_sources == ["upwork"]
    assert env.llm.draft_sources == ["upwork"]

    await env.service._answer_step(
        env.db.get_lead(lead.id),
        {"messages": [], "pending_proposal": None},
    )
    assert env.llm.answer_sources[-1] == "upwork"


async def test_fallback_configured_but_source_not_covered_stays_new(env) -> None:
    env.settings.llm_fallback = [
        FallbackProvider(
            name="free",
            base_url="https://opencode.ai/zen/v1",
            model="free-model",
            api_key_env="OPENCODE_API_KEY",
            sources=("hn", "wwr"),
        )
    ]
    env.llm.score_error = LlmError("sin cupo")
    lead = await env.service.ingest_job(job_raw())
    assert lead.status == "new"
    assert env.notifier.messages.count(QUOTA_MESSAGE) == 1


async def test_search_retries_lead_left_new_after_quota_failure(env) -> None:
    _enable_fallback(env)
    env.mcp.responses[("find_jobs", "search")] = {"jobs": [job_raw()]}
    env.llm.score_error = LlmError("sin cupo")
    first = await env.service.search_query("python")
    assert [lead.status for lead in first] == ["new"]

    env.llm.score_error = None
    await env.service.search_query("python")
    stored = env.db.list_leads()[0]
    assert stored.status == "carded"
