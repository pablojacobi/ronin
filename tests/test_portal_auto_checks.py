"""`proposal.auto_send_checks`: comprobar antes de enviar solo en otros portales."""

from __future__ import annotations

import httpx
import pytest

from ronin.http import Http
from ronin.jobs import stated_range
from ronin.portals.freelancer.client import BIDS_URL
from ronin.service import ServiceError
from tests.conftest import (
    build_env,
    draft_payload,
    job_raw,
    make_settings,
    score_payload,
)
from tests.test_email import FakeSmtp, _write_smtp
from tests.test_freelancer import _freelancer_raw, _score, _write_token
from tests.test_portals_third_party import _found, _sender_env

NOT_ALONE = {"es": "No se envía sola", "en": "It is not sent automatically"}
NO_API = {"es": "no disponible por API", "en": "not available via API"}
OFF = "proposal.auto_send_checks: false"
GOOD_HISTORY = {
    "payment_verified": False,
    "feedback_count": 25,
    "feedback_score": 4.9,
    "contracts_total": 30,
    "jobs_with_hires": 20,
    "hire_rate_percent": 90,
    "total_spent": 50000,
}


def _env(tmp_path, *, checks: bool = True, language: str = "es"):
    """Freelancer listo para enviar solo, con las respuestas de la red falsas."""
    env = build_env(tmp_path, mode="live")
    env.settings.auto_send = True
    env.settings.auto_send_checks = checks
    env.settings.ui_language = language
    env.service.sources["freelancer"] = {"enabled": True, "bids_enabled": True}
    _write_token(env.settings)
    env.db.set_kv("freelancer_bidder_id", "9876543")
    env.llm.score_data = _score()
    posts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url).startswith(BIDS_URL)
        posts.append(str(request.url))
        result = {"id": 777001, "status": "active"}
        return httpx.Response(200, json={"status": "success", "result": result})

    env.service.http = Http(transport=httpx.MockTransport(handler))
    return env, posts


async def _ingest(env, **changes):
    raw = {**_freelancer_raw(), **changes}
    return await env.service.ingest_job(raw, source="freelancer")


@pytest.mark.parametrize(
    "changes",
    [
        {},
        {"client_record": GOOD_HISTORY},
        {"job_activity": {"total_hired": 0}},
        {"job_activity": {"total_hired": 1}, "freelancers_to_hire": 3},
        {"bid_count": None, "proposals_tier": "5 to 10"},
        {"bid_count": 19},
    ],
)
async def test_a_job_that_passes_is_sent(tmp_path, changes) -> None:
    env, posts = _env(tmp_path)
    lead = await _ingest(env, **changes)
    assert lead.status == "sent"
    assert len(posts) == 1


HELD = [
    ({"bid_count": 20}, "crowded", "ya tiene 20 propuestas", "has 20 proposals"),
    (
        {"bid_count": 3, "proposals_tier": "20 to 50"},
        "crowded",
        "ya tiene 20 propuestas",
        "has 20 proposals",
    ),
    ({"bid_count": None}, "crowded_unknown", "no dice cuántas", "does not say how"),
    (
        {"job_activity": {"total_hired": 1}},
        "hired_unknown_openings",
        "no sé si quedan cupos",
        "cannot tell whether",
    ),
    (
        {"client_record": {"payment_verified": False}},
        "client_unverified",
        "no tiene el pago verificado",
        "payment is not verified",
    ),
    ({"client_record": {}}, "client_unknown", "no significa", "does not mean"),
    ({"client_record": None}, "client_unknown", "no significa", "does not mean"),
    (
        {"client_record": {"payment_verified": "yes"}},
        "client_unknown",
        "no significa",
        "does not mean",
    ),
    (
        {"client_record": {"payment_verified": True, "feedback_count": 1}},
        "client_floor",
        "no llega al piso",
        "does not reach",
    ),
]


@pytest.mark.parametrize("language", ["es", "en"])
@pytest.mark.parametrize(("changes", "hold", "spanish", "english"), HELD)
async def test_a_held_job_keeps_its_card_with_the_reason(
    tmp_path, changes, hold, spanish, english, language
) -> None:
    env, posts = _env(tmp_path, language=language)
    lead = await _ingest(env, **changes)

    assert lead.status == "carded"
    assert posts == []
    assert env.service._auto_send_hold(lead) == hold
    card = env.notifier.messages[-1]
    assert (spanish if language == "es" else english) in card
    # Solo lo que falta por el portal dice cómo dejar de exigirlo.
    assert card.count(OFF) == hold.endswith("_unknown")
    assert card.count(NOT_ALONE[language]) == 1
    assert "no se envía sola" not in card
    assert (NO_API[language] in card) is (hold == "client_unknown")
    assert env.notifier.buttons[-1][0][0][1] == f"prepare:{lead.id}"

    # Lo automático se niega con el motivo; el botón del dueño sigue enviando.
    with pytest.raises(ServiceError):
        await env.service.prepare(lead.id, None, automatic=True, auto_send=True)
    assert (await env.service.confirm(lead.id, None, automatic=True)).status == "carded"
    assert (await env.service.prepare(lead.id, 1)).status == "preview_ready"
    assert (await env.service.confirm(lead.id, 1)).status == "sent"
    assert len(posts) == 1


@pytest.mark.parametrize(
    ("answer", "hold", "text"),
    [
        (
            {"core_experience": {"missing": True, "skill": "Rust", "quote": None}},
            "core_experience",
            "«Rust»",
        ),
        ({"core_experience": None}, "core_experience", "No pude comprobar"),
        (
            {
                "requested_details": [
                    {"kind": "cost", "quote": "Senior Python", "answered": False}
                ]
            },
            "requested_details",
            "El anuncio pide",
        ),
    ],
)
async def test_the_draft_answers_are_checked(tmp_path, answer, hold, text) -> None:
    env, posts = _env(tmp_path)
    env.llm.draft_data = draft_payload(**answer)
    lead = await _ingest(env)
    assert lead.status == "carded"
    assert posts == []
    assert env.service._auto_send_hold(lead) == hold
    assert text in env.notifier.messages[-1]


@pytest.mark.parametrize("floor", [18, 6, 1])
@pytest.mark.parametrize(
    ("payment", "hold"),
    [(False, "client_unverified"), (None, "client_unknown"), (True, None)],
)
async def test_a_count_of_zero_is_not_a_history(tmp_path, floor, payment, hold) -> None:
    env, posts = _env(tmp_path)
    decisions = env.service.rubric.raw["scoring"]["decisions"]
    decisions["auto_send_floors"] = {"client": floor, "fit": 15, "autonomy": 20}
    record = {
        "payment_verified": payment,
        "feedback_count": 0,
        "contracts_total": 0,
        "jobs_with_hires": 0,
    }
    lead = await _ingest(env, client_record=record)
    assert env.service._auto_send_hold(lead) == hold
    assert lead.status == ("carded" if hold else "sent")
    assert len(posts) == (hold is None)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, (0, 0)),
        (12.0, (12, 12)),
        ("12.0", (12, 12)),
        ("1.000", None),
        ("2.000 bids", None),
        ("1,500 proposals", (1500, 1500)),
        ("20+", (20, None)),
        ("More than 50", (50, None)),
        ("Less than 5", (0, 4)),
        ("20 to 50", (20, 50)),
        ("5-10", (5, 10)),
        ("10 to 5", None),
        ("less than 0", None),
        ("9" * 50, None),
        (-1, None),
        ("-1", None),
        (True, None),
        (1.5, None),
        ("1.5k", None),
        ("under review", None),
        (None, None),
        ([3], None),
    ],
)
def test_a_count_is_read_whole_or_not_at_all(value, expected) -> None:
    assert stated_range(value) == expected


@pytest.mark.parametrize(
    ("bids", "tier", "hold"),
    [
        (-1, None, "crowded_unknown"),
        ("-1", None, "crowded_unknown"),
        (True, None, "crowded_unknown"),
        ("1.5k", None, "crowded_unknown"),
        (None, -1, "crowded_unknown"),
        (None, "-1", "crowded_unknown"),
        (None, True, "crowded_unknown"),
        (None, "1.5k", "crowded_unknown"),
        (None, "Less than 50", "crowded_unknown"),
        (None, "under review", "crowded_unknown"),
        (None, "10+", "crowded_unknown"),
        # Lo que no se entiende no se descarta en favor de lo que parece bajo.
        ("1.5k", "5 to 10", "crowded_unknown"),
        (3, "under review", "crowded_unknown"),
        (3, "10+", "crowded_unknown"),
        (3, "10 to 50", "crowded_unknown"),
        ("20+", "5 to 10", "crowded"),
        ("20+", None, "crowded"),
        (25, "Less than 5", "crowded"),
        (3, "20 to 50", "crowded"),
        (3, "5 to 10", None),
        (12, "Less than 5", None),
        (3, "Less than 50", None),
        (12, "10+", None),
        ("7", "", None),
        (None, "Less than 5", None),
        ("12.0", None, None),
        (12.0, None, None),
        ("1.000", None, "crowded_unknown"),
        ("2.000 bids", None, "crowded_unknown"),
        (None, "15 to 20", "crowded_unknown"),
        (None, "under 21", "crowded_unknown"),
        (None, "15 to 19", None),
        (None, "under 20", None),
    ],
)
async def test_odd_proposal_counts_are_never_low(tmp_path, bids, tier, hold) -> None:
    env, posts = _env(tmp_path)
    raw = _freelancer_raw() | {"bid_count": bids, "proposals_tier": tier}
    lead = await env.service.ingest_job(raw, source="freelancer", apply_filters=False)
    assert env.service._auto_send_hold(lead) == hold
    assert len(posts) == (hold is None)


@pytest.mark.parametrize("language", ["es", "en"])
@pytest.mark.parametrize("hired", ["1+", True, -1, "some", "0 to 1", "1.000"])
async def test_an_unreadable_hiring_count_holds(tmp_path, hired, language) -> None:
    env, posts = _env(tmp_path, language=language)
    lead = await _ingest(env, job_activity={"total_hired": hired})
    assert lead.status == "carded" and posts == []
    assert env.service._auto_send_hold(lead) == "hired_unknown"
    card = env.notifier.messages[-1]
    assert ("No entiendo" if language == "es" else "I cannot read") in card
    assert card.count(OFF) == 1


@pytest.mark.parametrize("flag", [True, False])
@pytest.mark.parametrize("said", ["false", "no", 0, "unverified", "", "yes", 1])
async def test_an_unreadable_payment_is_unknown(tmp_path, said, flag) -> None:
    env, posts = _env(tmp_path)
    raw = _freelancer_raw() | {"client_record": {"payment_verified": said}}
    lead = await env.service.ingest_job(raw, source="freelancer", payment_verified=flag)
    assert env.service._selection_holds(lead) == ["client_unknown"]
    assert posts == []
    card = env.notifier.messages[-1]
    assert "No entiendo lo que el portal dice del pago" in card
    assert "no dio datos" not in card


async def test_the_payment_filter_is_enough_when_nothing_is_said(tmp_path) -> None:
    env, posts = _env(tmp_path)
    raw = _freelancer_raw() | {"client_record": {"payment_verified": None}}
    lead = await env.service.ingest_job(raw, source="freelancer", payment_verified=True)
    assert lead.status == "sent" and len(posts) == 1


@pytest.mark.parametrize(
    ("search", "detail", "openings", "hold"),
    [
        (2, 0, 2, "filled"),
        (0, 2, 2, "filled"),
        (1, 0, 2, None),
        (1, 0, None, "hired_unknown_openings"),
    ],
)
async def test_the_higher_hiring_count_decides(
    tmp_path, search, detail, openings, hold
) -> None:
    env, posts = _env(tmp_path)
    posting = {"activityStat": {"jobActivity": {"totalHired": detail}}}
    raw = _freelancer_raw() | {
        "job_activity": {"total_hired": search},
        "freelancers_to_hire": openings,
        "data": {"marketplaceJobPosting": posting},
    }
    lead = await env.service.ingest_job(raw, source="freelancer", apply_filters=False)
    assert env.service._auto_send_hold(lead) == hold
    assert len(posts) == (hold is None)
    # Sin la clave decide el detalle, como antes.
    env.settings.auto_send_checks = False
    assert env.service._hired(lead, lead.meta["job"]) == detail


async def test_the_hiring_count_of_the_detail_is_read_too(tmp_path) -> None:
    env, posts = _env(tmp_path)
    posting = {"activityStat": {"jobActivity": {"totalHired": "1+"}}}
    lead = await _ingest(env, data={"marketplaceJobPosting": posting})
    assert env.service._auto_send_hold(lead) == "hired_unknown"
    assert posts == []


async def test_a_job_stored_before_the_key_uses_what_was_kept(tmp_path) -> None:
    env, _posts = _env(tmp_path, checks=False)
    lead = await _ingest(env, bid_count=-1, job_activity={"total_hired": -1})
    assert lead.status == "sent"
    assert "stated_counts" not in lead.meta["job"]
    env.settings.auto_send_checks = True
    assert env.service._selection_holds(lead) == ["crowded_unknown", "hired_unknown"]


@pytest.mark.parametrize("language", ["es", "en"])
async def test_the_payment_filter_of_the_search_counts(tmp_path, language) -> None:
    env, posts = _env(tmp_path, language=language)
    raw = _freelancer_raw() | {"client_record": {}, "bid_count": 35}
    lead = await env.service.ingest_job(raw, source="freelancer", payment_verified=True)
    assert env.service._selection_holds(lead) == ["crowded"]
    card = env.notifier.messages[-1]
    assert ("Pago verificado" if language == "es" else "Payment verified") in card
    assert "no significa" not in card and "does not mean" not in card

    # Si el anuncio lo niega, la tarjeta no dice las dos cosas.
    raw = raw | {"id": "9002", "client_record": {"payment_verified": False}}
    lead = await env.service.ingest_job(raw, source="freelancer", payment_verified=True)
    assert "client_unverified" in env.service._selection_holds(lead)
    card = env.notifier.messages[-1]
    assert "Pago verificado" not in card and "Payment verified" not in card
    assert NO_API[language] not in card
    assert posts == []


@pytest.mark.parametrize("language", ["es", "en"])
async def test_several_reasons_share_one_ending(tmp_path, language) -> None:
    env, _posts = _env(tmp_path, language=language)
    env.llm.draft_data = draft_payload(core_experience=None)
    lead = await _ingest(
        env, bid_count=None, client_record={}, job_activity={"total_hired": 1}
    )
    assert env.service._selection_holds(lead) == [
        "hired_unknown_openings",
        "core_experience",
        "crowded_unknown",
        "client_unknown",
    ]
    card = env.notifier.messages[-1]
    assert card.lower().count(NOT_ALONE[language].lower()) == 1
    assert card.count(OFF) == 1
    last = "no significa" if language == "es" else "does not mean"
    assert card.index(last) < card.index(NOT_ALONE[language]) < card.index(OFF)


@pytest.mark.parametrize("language", ["es", "en"])
async def test_the_advice_only_depends_on_a_missing_datum(tmp_path, language) -> None:
    env, _posts = _env(tmp_path, language=language)
    lead = await _ingest(env, client_record={})
    lead.score = 74
    lead.meta["contact_removed"] = [{"kind": "email", "fragment": "x"}]
    lead.meta["portal_data_hold"] = True
    card = env.service.render_card(lead)
    advice = (
        "Para no exigir ese dato, pon `proposal.auto_send_checks: false` en "
        "ronin.yaml y reinicia Ronin."
        if language == "es"
        else "To stop requiring that datum, set `proposal.auto_send_checks: false` "
        "in ronin.yaml and restart Ronin."
    )
    assert card.count(f"{NOT_ALONE[language]}. {advice}") == 1
    assert card.count(OFF) == 1
    assert card.count(NOT_ALONE[language]) == 1
    assert "no se envía solo" not in card and "no la envío sola" not in card
    assert "will not be sent" not in card and "I will not send" not in card


AI_LINE = {"ai_line_missing": True}
SEVERAL_LINES = {
    "contact_removed": [
        {"kind": "phone", "fragment": "x"},
        {"kind": "lines", "fragment": "y"},
    ]
}


@pytest.mark.parametrize("language", ["es", "en"])
@pytest.mark.parametrize(
    ("changes", "meta"),
    [
        ({"bid_count": 20}, AI_LINE),
        ({"bid_count": None}, AI_LINE),
        ({"bid_count": 20}, SEVERAL_LINES),
        ({}, AI_LINE | SEVERAL_LINES),
        ({}, AI_LINE | {"answers_dropped": 1}),
    ],
)
async def test_a_reason_that_says_it_midway_does_not_repeat_it(
    tmp_path, changes, meta, language
) -> None:
    env, _posts = _env(tmp_path, language=language)
    lead = await _ingest(env, **changes)
    lead.meta.update(meta)
    lines = env.service._hold_lines(lead)
    said = "no se envía sol" if language == "es" else "sent automatically"
    assert "\n".join(lines).lower().count(said) == 1
    assert lines[-1].startswith(NOT_ALONE[language])
    if "ai_line_missing" in meta:
        kept = "Si ya lo escribiste" if language == "es" else "If you already wrote"
        assert f". {kept}" in lines[0]


@pytest.mark.parametrize("meta", [AI_LINE, SEVERAL_LINES])
async def test_a_single_reason_that_says_it_midway_stays_the_same(
    tmp_path, meta
) -> None:
    env, _posts = _env(tmp_path)
    lead = await _ingest(env)
    lead.meta.update(meta)
    lines = env.service._hold_lines(lead)
    env.settings.auto_send_checks = False
    assert lines == env.service._hold_lines(lead)


async def test_what_the_letter_quotes_is_not_cut(tmp_path) -> None:
    env, _posts = _env(tmp_path)
    lead = await _ingest(env, bid_count=20)
    quote = "Listo. No se envía sola. Escríbeme"
    lead.meta["contact_removed"] = [{"kind": "email", "fragment": quote}]
    assert f"«{quote}»" in env.service.render_card(lead)


def _spy_draft(env) -> list[bool]:
    asked: list[bool] = []
    draft = env.llm.draft

    def spy(*args, posting_rules=False, source=None, lead_id=None, **kwargs):
        asked.append(posting_rules)
        return draft(*args, source=source, lead_id=lead_id, **kwargs)

    env.llm.draft = spy
    return asked


async def test_without_the_key_nothing_changes(tmp_path) -> None:
    env, posts = _env(tmp_path, checks=False)
    asked = _spy_draft(env)
    env.llm.draft_data = draft_payload(core_experience=None)
    lead = await _ingest(
        env, bid_count=35, client_record={}, job_activity={"total_hired": 1}
    )
    assert lead.status == "sent"
    assert len(posts) == 1
    assert asked == [False]
    assert "estimated_hours" not in env.llm.draft_jobs[0]
    assert "core_experience" not in lead.meta


@pytest.mark.parametrize("off", ["auto_send", "bids_enabled"])
async def test_the_card_does_not_change_where_nothing_is_sent_alone(
    tmp_path, off
) -> None:
    env, posts = _env(tmp_path)
    if off == "auto_send":
        env.settings.auto_send = False
    else:
        env.service.sources["freelancer"]["bids_enabled"] = False
    asked = _spy_draft(env)
    lead = await _ingest(env, bid_count=None, client_record={})
    assert lead.status == "carded"
    assert posts == [] and asked == [False]
    assert env.service._auto_send_hold(lead) is None
    assert OFF not in env.notifier.messages[-1]


async def test_with_the_key_the_draft_is_asked_but_the_links_are_not(tmp_path) -> None:
    env, _posts = _env(tmp_path)
    env.settings.proposal_allowed_links = ("https://github.com/invented",)
    asked = _spy_draft(env)
    assert (await _ingest(env)).status == "sent"
    assert asked == [True]
    assert env.llm.draft_jobs[0]["estimated_hours"] == 20
    assert not env.llm.draft_links[0]


async def test_a_zero_client_floor_skips_the_client(tmp_path) -> None:
    env, _posts = _env(tmp_path)
    decisions = env.service.rubric.raw["scoring"]["decisions"]
    decisions["auto_send_floors"] = {"client": 0, "fit": 15, "autonomy": 20}
    assert (await _ingest(env, client_record={})).status == "sent"


async def test_an_installed_portal_gets_the_same_checks(
    tmp_path, install_portals
) -> None:
    env, service, sender = _sender_env(tmp_path, install_portals, auto=True)
    env.settings.auto_send_checks = True
    lead = await _found(service)
    assert lead.status == "carded"
    assert sender.sent == []
    assert service._selection_holds(lead) == ["crowded_unknown", "client_unknown"]
    card = env.notifier.messages[-1]
    assert "no dice cuántas" in card and "no significa que sea malo" in card


async def test_a_filled_job_is_held(tmp_path) -> None:
    # Con filtros un anuncio lleno se descarta antes; sin ellos llega hasta aquí.
    env, posts = _env(tmp_path)
    raw = _freelancer_raw() | {
        "job_activity": {"total_hired": 1},
        "freelancers_to_hire": 1,
    }
    lead = await env.service.ingest_job(raw, source="freelancer", apply_filters=False)
    assert lead.status == "carded"
    assert posts == []
    assert env.service._auto_send_hold(lead) == "filled"
    assert "ya contrató para este anuncio" in env.notifier.messages[-1]


async def test_damaged_job_data_holds(tmp_path) -> None:
    env, _posts = _env(tmp_path)
    lead = await _ingest(env, bid_count=35)
    lead.meta["job"] = None
    assert env.service._selection_holds(lead) == ["crowded_unknown", "client_unknown"]


async def test_email_is_sent_as_before(tmp_path) -> None:
    env = build_env(tmp_path, mode="live")
    env.settings.auto_send = True
    env.settings.auto_send_checks = True
    env.llm.score_data = score_payload(autonomy=30, fit=25, recurring=5)
    _write_smtp(env)
    FakeSmtp.instances = []
    env.service.smtp_factory = FakeSmtp
    lead = await env.service.ingest_job(
        job_raw(id="mail", description="Remote contract. Apply at jobs@acme.test"),
        source="wwr",
        apply_filters=False,
    )
    assert lead.status == "sent"
    assert len(FakeSmtp.instances) == 1


def test_the_key_is_off_by_default(tmp_path) -> None:
    assert make_settings(tmp_path).auto_send_checks is False
