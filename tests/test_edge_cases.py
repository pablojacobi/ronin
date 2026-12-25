"""Casos límite que ningún otro archivo cubre."""

from __future__ import annotations

import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from ronin import preflight
from ronin.config import ConfigError, LlmProvider, Rubric, Settings, read_yaml
from ronin.models import Lead
from ronin.portals.base import (
    Portal,
    PortalAuthNeeded,
    PortalContext,
    PortalError,
    PortalInfo,
    PortalRateLimited,
    PortalRejected,
    PortalStore,
)
from ronin.portals.upwork.client import UpworkError
from ronin.rules import links
from ronin.rules.contact import _Sentences
from ronin.rules.sentences import split_sentences
from ronin.service.common import SearchStats
from ronin.service.invitations import INVITATION_ACTIVE_STATUSES
from ronin.service.report import render_report

REPO = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 1, 15, 12, tzinfo=UTC)


class _Bare(Portal):
    info = PortalInfo(name="bare", label="Bare")


def _bare() -> _Bare:
    values: dict[str, str] = {}
    store = PortalStore("bare", get=values.get, set=values.__setitem__)
    return _Bare(PortalContext({}, {}, None, lambda: NOW, store))


# Portales


@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("fetch", ()),
        ("query", ("python",)),
        ("get_job", ("1",)),
        ("invitations", ()),
        ("prepare", (None, "")),
        ("confirm", (None, {})),
        ("outcomes", ()),
        ("replies", (None,)),
        ("login", ()),
    ],
)
async def test_a_portal_must_implement_what_it_declares(method, args) -> None:
    with pytest.raises(NotImplementedError):
        await getattr(_bare(), method)(*args)


def test_a_portal_without_overrides_keeps_every_job() -> None:
    portal = _bare()
    jobs = [{"id": "1"}]

    assert portal.prefilter(jobs) == (jobs, 0)
    assert portal.validate_config({}) == []
    with pytest.raises(NotImplementedError):
        portal.job_id_from_url("https://example.com/1")


def test_portal_errors_carry_what_the_core_needs() -> None:
    assert PortalRateLimited("espera", wait_seconds=30).wait_seconds == 30
    assert PortalRejected("no", code="closed").code == "closed"
    assert PortalRejected("no").code is None
    assert PortalError("no", code="sin_servicio").code == "sin_servicio"
    assert PortalError("no").code is None
    assert str(PortalError("no", code="sin_servicio")) == "no"
    assert PortalAuthNeeded("no", code="bloqueada").code == "bloqueada"
    assert PortalRateLimited("no", wait_seconds=1, code="cuota").code == "cuota"
    assert UpworkError("no", code="X").code == "X"


def test_a_portal_error_keeps_the_code_of_its_class() -> None:
    class Blocked(PortalError):
        code = "bloqueada"

    assert Blocked("no").code == "bloqueada"
    assert Blocked("no", code="otra").code == "otra"


def test_the_code_of_a_portal_error_goes_by_name() -> None:
    # Un segundo texto por posición no se toma por el código.
    assert PortalError("no", "not").code is None


# Config


def _rubric(tmp_path: Path, change) -> Rubric:
    data = yaml.safe_load((REPO / "config" / "rubric.yaml").read_text("utf-8"))
    change(data["scoring"])
    path = tmp_path / "rubric.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return Rubric.load(path)


def _signal(scoring: dict) -> dict:
    return next(iter(scoring["client"]["signals"].values()))


HUGE = 10**400


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda s: _signal(s).update(weight=HUGE), "demasiado grande"),
        (lambda s: _signal(s).update(weight=float("inf")), "número finito"),
        (lambda s: _signal(s).update(full=HUGE), "demasiado grande"),
        (
            lambda s: s["rate"]["bands"][0].update(min=HUGE, max=HUGE),
            "demasiado grande",
        ),
        (lambda s: s.update(rate=[1]), "scoring.rate debe ser un objeto"),
        (lambda s: s["competition"].update(age=[1]), "scoring.competition.age"),
        (lambda s: s["client"].update(feedback=[1]), "scoring.client.feedback"),
    ],
)
def test_a_rubric_that_would_break_scoring_is_refused(
    tmp_path, change, message
) -> None:
    with pytest.raises(ConfigError, match=message):
        _rubric(tmp_path, change)


def test_a_text_weight_is_ignored_as_scoring_does(tmp_path) -> None:
    rubric = _rubric(tmp_path, lambda s: _signal(s).update(weight="alto"))

    assert _signal(rubric.raw["scoring"])["weight"] == "alto"


def test_a_directory_instead_of_a_yaml_is_a_config_error(tmp_path) -> None:
    with pytest.raises(ConfigError, match="no se puede leer"):
        read_yaml(tmp_path)


def _llm_settings(tmp_path: Path, text: str) -> Settings:
    (tmp_path / "ronin.yaml").write_text(text, encoding="utf-8")
    shutil.copy(REPO / "config" / "rubric.yaml", tmp_path / "rubric.yaml")
    return Settings.load(tmp_path)


LOCAL = """\
llm:
  provider: local
  model: some-model
  providers:
    local:
      type: openai
      base_url: {url}
"""


@pytest.mark.parametrize("host", ["llmbox", "host.docker.internal", "caja.local"])
def test_a_local_host_name_needs_no_key(tmp_path, host) -> None:
    settings = _llm_settings(tmp_path, LOCAL.format(url=f"http://{host}:8080/v1"))

    assert settings.llm_plan().steps["score"].targets[0].provider.api_key_env == ""


def test_a_malformed_base_url_is_a_config_error_without_its_value(tmp_path) -> None:
    with pytest.raises(ConfigError, match="debe ser una URL") as error:
        _llm_settings(tmp_path, LOCAL.format(url='"http://[secreto/v1"')).llm_plan()

    assert "secreto" not in str(error.value)


# Preflight


def test_a_check_speaks_both_languages() -> None:
    text = preflight.Message("hola", "hello", "arregla", "fix it")
    check = preflight.Check("x", "error", text)

    assert (check.message("es"), check.message("en")) == ("hola", "hello")
    assert (check.fix("es"), check.fix("en")) == ("arregla", "fix it")


def test_a_data_directory_that_cannot_be_written_is_an_error(tmp_path) -> None:
    taken = tmp_path / "data"
    taken.write_text("", encoding="utf-8")

    (problem,) = preflight._check_data_dir(taken)

    assert "no es escribible" in problem


def test_an_unreadable_key_file_is_one_problem(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("EXAMPLE_API_KEY", raising=False)
    (tmp_path / "llm.env").write_bytes(b"EXAMPLE_API_KEY=\xff\n")
    (tmp_path / "llm.env").chmod(0o600)
    provider = LlmProvider(name="api", type="openai", api_key_env="EXAMPLE_API_KEY")

    (problem,) = preflight._check_api_key(tmp_path, provider)

    assert "llm.env" in problem


def test_a_binary_shared_by_two_providers_is_reported_once(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(preflight, "_check_binary", lambda binary: [f"sin {binary}"])
    used = {
        LlmProvider(name="uno", type="claude_cli", binary="cli"): True,
        LlmProvider(name="dos", type="claude_cli", binary="cli"): False,
    }
    settings = Settings(config_dir=tmp_path, data_dir=tmp_path)

    assert preflight._check_providers(settings, used) == (["sin cli"], [])


def test_without_smtp_there_is_nothing_to_check(tmp_path) -> None:
    assert preflight._check_smtp(tmp_path) == []


def test_a_failing_check_without_its_own_fix_gets_the_generic_one() -> None:
    check = preflight.Check("x", "error", "texto suelto")

    assert check.message("en") == "texto suelto"
    assert check.fix("en") == preflight.GENERIC_FIX[1]
    assert preflight.Check("x", "ok", "bien").fix("es") == ""


# Reglas


@pytest.mark.parametrize(
    ("text", "offending"),
    [
        ("Usé https://malo.example/x para eso", "https://malo.example/x"),
        ("Está en https://www.upwork.com/jobs/1", None),
        ("Sin enlaces", None),
    ],
)
def test_the_first_offending_url_is_named(text, offending) -> None:
    site = links.Site("Upwork", ("upwork.com",))
    match = next(links._offending_url_matches(text, site=site), None)

    assert (match.group(0) if match else None) == offending


def test_a_link_encoded_too_many_times_counts_as_contact() -> None:
    value = "https://example.com/%"
    for _ in range(7):
        value = value.replace("%", "%25")

    assert links._contains_contact_channel(value)


@pytest.mark.parametrize("path", ["/a//b", "/a/../b", "/a b"])
def test_an_odd_path_is_not_allowed(path) -> None:
    assert not links._path_segments_allowed(path)


@pytest.mark.parametrize("path", ["", "/", "/docs/guia"])
def test_a_plain_path_is_allowed(path) -> None:
    allowed = ["https://example.com"]

    assert links._configured_link_allowed(f"https://example.com{path}", allowed)


def test_a_url_with_a_contact_channel_is_offending() -> None:
    text = "Escríbeme en https://t.me/alguien"

    assert next(links._offending_url_matches(text)).group(0) == "https://t.me/alguien"
    assert not links._path_segments_allowed("/t.me")
    assert not links._posting_link_allowed("https://t.me/x", ["https://t.me/x"])


def test_a_contact_domain_without_scheme_is_offending() -> None:
    match = next(links._offending_domain_matches("Escríbeme en t.me/alguien"))

    assert match.group(0) == "t.me/alguien"


def test_a_tool_name_counts_as_code_only_when_bare() -> None:
    (bare,) = links.DOMAIN_RE.finditer("Uso n8n.io a diario")
    (path,) = links.DOMAIN_RE.finditer("Mira n8n.io/a/b ahora")

    assert links._is_tool_name(bare)
    assert not links._is_tool_name(path)
    assert not links._domain_is_code("n8n.io")


def test_an_empty_link_is_never_allowed() -> None:
    assert not links._link_allowed("https://", ["https://example.com"])
    assert not links._link_allowed("https://example.com", ["https://"])
    assert not links._posting_link_allowed("https://", ["https://"])


def test_only_two_sentences_after_the_match_are_read() -> None:
    text = "Uno aquí. Dos aquí. Tres aquí. Cuatro aquí. Cinco aquí."

    near = _Sentences(text).nearby(text.index("Dos") + 3)

    assert "Tres" in near
    assert "Cinco" not in near


def test_punctuation_alone_is_not_an_empty_sentence() -> None:
    assert all(split_sentences("Hola. . Chao. "))


# Servicio


def _lead(env, **values) -> Lead:
    lead = Lead(id=None, source="upwork", job_id="1", title="API")
    env.db.add_lead(lead)
    for name, value in values.items():
        setattr(lead, name, value)
    env.db.update_lead(lead)
    return lead


def test_auto_send_off_never_sends_a_lead(env) -> None:
    env.settings.auto_send = False

    assert not env.service._source_auto_send_allowed(_lead(env))


def test_a_draft_with_contact_removed_is_not_sent_alone(env) -> None:
    env.settings.auto_send = True

    assert not env.service._source_auto_send_allowed(
        _lead(env, meta={"contact_removed": True})
    )


def test_core_experience_belongs_to_upwork(env) -> None:
    meta = {"core_experience": {"missing": True}}
    lead = Lead(id=None, source="hn", job_id="1", meta=meta)

    assert not env.service._core_experience_holds(lead)
    assert env.service._core_experience_line(lead) is None


def test_an_unknown_outcome_is_not_applied(env) -> None:
    lead = _lead(env, status="sent", sent_at=NOW)

    assert env.service._apply_outcome(lead, "inventado", "auto") is False
    assert env.db.get_lead(lead.id).outcome == "none"


async def test_an_empty_client_message_notifies_nothing(env) -> None:
    lead = _lead(env, status="sent", sent_at=NOW, meta={"proposal_id": "p-1"})
    rooms: list[str] = []

    async def get_room(proposal_id: str, *, paced: bool = False) -> list[dict]:
        rooms.append(proposal_id)
        later = NOW + timedelta(hours=1)
        return [{"id": "1", "sender": "Cliente", "text": "  ", "timestamp": later}]

    env.upwork.get_room = get_room
    env.service.clock = lambda: NOW + timedelta(hours=2)

    assert await env.service.poll_client_replies(force=True) == 0

    assert rooms == ["p-1"]
    assert env.notifier.messages == []
    assert env.db.get_lead(lead.id).outcome == "none"


def test_an_empty_or_own_message_is_not_a_client_reply(env) -> None:
    lead = _lead(env, status="sent", sent_at=NOW, cover_letter="Hola, puedo ayudar")
    later = NOW + timedelta(hours=1)
    messages = [
        {"id": "1", "sender": "Cliente", "text": " ", "timestamp": later},
        {"id": "2", "sender": "Yo", "text": "hola", "timestamp": later},
        {"id": "3", "sender": "Cliente", "text": "¿Cuándo?", "timestamp": later},
        {
            "id": "4",
            "sender": "Otra cuenta",
            "text": "Hola, puedo ayudar",
            "timestamp": later,
        },
    ]

    found = env.service._client_reply_candidates(lead, messages, {"yo"}, None, [])

    assert [message["id"] for message in found] == ["3"]


async def test_an_invitation_for_a_deleted_lead_is_ignored(env) -> None:
    status = next(iter(INVITATION_ACTIVE_STATUSES))
    lead = Lead(id=999, source="upwork", job_id="9", status=status)

    assert await env.service._upgrade_invitation(lead, {}, "uid", SearchStats()) is None


def test_a_report_without_sends_says_so(env) -> None:
    assert "sin envíos" in render_report(env.db, now=NOW)
    assert "no sends" in render_report(env.db, now=NOW, language="en")
