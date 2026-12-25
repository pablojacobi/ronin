"""Guardas que solo se alcanzan con entradas fuera de lo normal."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest
import yaml

from ronin import config
from ronin.config import CONTACT_CHANNEL_DOMAINS, ConfigError, Rubric
from ronin.models import Lead
from ronin.rules import links
from ronin.rules.contact import find_contact
from ronin.rules.links import CONTACT_TLDS, Site
from ronin.service.common import SearchStats
from ronin.terms import propose_milestones
from tests.conftest import build_env, job_raw

UPWORK = Site("Upwork", ("upwork.com",))


def test_every_contact_channel_uses_a_contact_tld() -> None:
    # Las reglas de enlaces rechazan canales por el TLD.
    assert {d.rsplit(".", 1)[-1] for d in CONTACT_CHANNEL_DOMAINS} <= CONTACT_TLDS


def test_encoded_channel_behind_an_upwork_link_is_rejected() -> None:
    link = "https://www.upwork.com/r?u=https%3A%2F%2Fwa.me%2F123"
    assert find_contact(f"Ver {link}", site=UPWORK) is not None


def test_infinite_amount_is_not_split() -> None:
    # «monto 999…» con cientos de dígitos da infinito.
    amount = float("9" * 400)
    assert propose_milestones(amount) == [
        {"description": "Full delivery", "amount": amount}
    ]


@pytest.mark.parametrize("name", ["rate", "competition"])
def test_scoring_block_missing_from_user_and_base_rubric(
    tmp_path, monkeypatch, name: str
) -> None:
    bundled = config._bundled_scoring()
    del bundled[name]
    monkeypatch.setattr(config.rubric, "_bundled_scoring", lambda: bundled)
    data = config._load_yaml(config.BUNDLED_RUBRIC_PATH)
    del data["scoring"][name]
    path = tmp_path / "rubric.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")

    with pytest.raises(ConfigError, match=f"falta scoring.{name}"):
        Rubric.load(path)


def test_user_block_without_a_base_default_is_kept(tmp_path, monkeypatch) -> None:
    bundled = config._bundled_scoring()
    del bundled["rate"]
    monkeypatch.setattr(config.rubric, "_bundled_scoring", lambda: bundled)

    Rubric.load(config.BUNDLED_RUBRIC_PATH)


def test_lane_skips_a_sent_lead_without_dates(env) -> None:
    # Una base reparada a mano puede dejar las fechas vacías.
    env.db.connection.execute(
        "INSERT INTO leads (source, job_id, status, created_at, updated_at) "
        "VALUES ('upwork', 'j', 'sent', '2026-01-01T00:00:00+00:00', '')"
    )
    lead = env.db.find_lead("upwork", "j")
    env.service._lane_leads = lambda: [lead]
    now = env.service.clock()

    assert env.service._lane_sent_between(now - timedelta(days=7), now) == []


async def test_invitation_for_a_lead_deleted_meanwhile_is_ignored(
    env, monkeypatch
) -> None:
    lead = await env.service.ingest_job(job_raw(), source="upwork")
    # Otro proceso (limpieza del demo) puede borrar la fila entre lecturas.
    monkeypatch.setattr(env.db, "get_lead", lambda _lead_id: None)

    assert (
        await env.service._upgrade_invitation(lead, job_raw(), "u1", SearchStats())
        is None
    )


@pytest.mark.parametrize(
    "text",
    ["archivo script.py listo", "dominio example.zzz raro", "ver upwork.com"],
)
def test_harmless_domains_are_not_contact(text: str) -> None:
    assert find_contact(text, site=UPWORK) is None


def test_held_lead_is_not_allowed_to_auto_send(env) -> None:
    env.settings.auto_send = True
    lead = Lead(id=1, source="upwork", job_id="j")
    assert env.service._source_auto_send_allowed(lead) is True

    lead.meta["contact_removed"] = [{"kind": "email"}]

    assert env.service._source_auto_send_allowed(lead) is False


async def test_held_lead_never_reaches_prepare(tmp_path, monkeypatch) -> None:
    # Con prepare_priority la única barrera es la de la ingesta.
    env = build_env(tmp_path, mode="live")
    env.settings.auto_send = True
    env.settings.prepare_priority = True
    prepared: list[int] = []

    async def prepare(lead_id: int, **_kwargs: object) -> SimpleNamespace:
        prepared.append(lead_id)
        return env.db.get_lead(lead_id)

    monkeypatch.setattr(env.service, "prepare", prepare)
    monkeypatch.setattr(env.service, "_is_priority", lambda _lead: True)
    monkeypatch.setattr(env.service, "_auto_send_floor_failure", lambda _lead: None)
    monkeypatch.setattr(env.service, "_auto_send_hold", lambda _lead: "crowded")

    await env.service.ingest_job(job_raw(), source="upwork")

    assert prepared == []


def test_offending_url_match_rejects_a_channel_behind_upwork() -> None:
    text = "https://www.upwork.com/r?u=https%3A%2F%2Fwa.me%2F123"
    assert next(links._offending_url_matches(text), None) is not None


@pytest.mark.parametrize("name", ["domain", "path"])
def test_channels_are_rejected_without_their_tld(monkeypatch, name: str) -> None:
    monkeypatch.setattr(links, "CONTACT_TLDS", frozenset())
    if name == "domain":
        assert next(links._offending_domain_matches("wa.me"), None) is not None
    else:
        assert links._path_segments_allowed("/wa.me") is False


def test_posting_link_with_a_channel_is_not_allowed() -> None:
    assert links._posting_link_allowed("wa.me/123", ["wa.me/123"]) is False


def test_own_letter_is_never_a_client_reply(env) -> None:
    lead = Lead(id=1, source="upwork", job_id="j", cover_letter="Hello  there")
    message = {"id": "m1", "sender": "other", "text": "Hello there"}

    assert env.service._client_reply_candidates(lead, [message], set(), None, []) == []


def test_unsavable_row_does_not_stop_maintenance(env) -> None:
    env.db.connection.execute(
        "INSERT INTO leads (source, job_id, status, created_at, updated_at, "
        "sent_at, meta_json) VALUES ('upwork', 'j', 'sent', ?, ?, ?, ?)",
        (*["2020-01-01T00:00:00+00:00"] * 3, '{"x":"\\ud800"}'),
    )
    lead = env.db.find_lead("upwork", "j")

    assert env.service._apply_outcome(lead, "no_response", "auto") is False
    assert env.service.mark_no_response() == 0
