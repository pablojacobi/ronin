"""Seguimientos por correo: cuándo se ofrecen, se envían, se cancelan."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from ronin.models import Lead
from ronin.service import LimitRefused, ServiceError
from tests.conftest import Env, build_env


class Smtp:
    """SMTP falso que anota lo enviado."""

    sent: list = []

    def __init__(self, host, port, timeout=None) -> None:
        pass

    def ehlo(self) -> tuple[int, bytes]:
        return 250, b"ok"

    def starttls(self, context=None) -> None:
        pass

    def login(self, user, password) -> None:
        pass

    def send_message(self, message) -> None:
        Smtp.sent.append(message)

    def quit(self) -> None:
        pass

    def close(self) -> None:
        pass


@pytest.fixture(autouse=True)
def _clear() -> None:
    Smtp.sent.clear()


def _with_smtp(env: Env) -> Env:
    path = env.settings.smtp_env_path
    path.write_text(
        "SMTP_HOST=smtp.example.com\nSMTP_PORT=587\nSMTP_USER=owner@example.com\n"
        "SMTP_PASSWORD=secret\nSMTP_FROM=owner@example.com\n",
        encoding="utf-8",
    )
    path.chmod(0o600)
    env.service.smtp_factory = Smtp
    return env


@pytest.fixture
def live(tmp_path) -> Env:
    return _with_smtp(build_env(tmp_path, mode="live"))


def _sent_lead(env: Env, *, follow_up=None, **fields) -> Lead:
    lead = Lead(id=None, source="hn", job_id=fields.pop("job_id", "c-1"))
    values = {
        "status": "sent",
        "title": "Acme backend",
        "contact_email": "jobs@acme.test",
        "cover_letter": "Hello, I can build this.",
        "sent_at": datetime.now(UTC) - timedelta(days=5),
    }
    values.update(fields)
    for key, value in values.items():
        setattr(lead, key, value)
    lead.meta = {} if follow_up is None else {"follow_up": follow_up}
    env.db.add_lead(lead)
    return env.db.get_lead(lead.id)


def _offered(**extra) -> dict:
    data = {
        "state": "offered",
        "subject": "Following up",
        "body": "One more idea.",
        "card_sent": True,
    }
    data.update(extra)
    return data


def _break_notifier(env: Env) -> None:
    async def down(text, buttons=None, url_buttons=None):
        raise ConnectionError("sin red")

    env.notifier.send = down


@pytest.mark.parametrize("card_sent", [False, True])
async def test_followup_card_that_could_not_be_sent_is_retried(
    env: Env, card_sent: bool
) -> None:
    lead = _sent_lead(env, follow_up=_offered(card_sent=False) if card_sent else None)
    send = env.notifier.send
    _break_notifier(env)

    assert await env.service.prepare_followups() == []
    assert not env.db.get_lead(lead.id).meta["follow_up"].get("card_sent")

    env.notifier.send = send
    await env.service.prepare_followups()

    assert env.db.get_lead(lead.id).meta["follow_up"]["card_sent"] is True
    assert env.notifier.buttons[-1] == [
        [
            ("Confirmar", f"followup:{lead.id}"),
            ("Cancelar", f"followup_cancel:{lead.id}"),
        ]
    ]
    assert env.llm.email_followup_calls == (0 if card_sent else 1)


async def test_followup_without_owner_profile_counts_an_attempt(env: Env) -> None:
    env.service.profile = ""
    lead = _sent_lead(env)

    assert await env.service.prepare_followups() == []
    assert await env.service.prepare_followups() == []
    assert await env.service.prepare_followups() == []

    assert env.db.get_lead(lead.id).meta["follow_up"]["attempts"] == 2
    assert env.llm.email_followup_calls == 0
    assert env.notifier.messages == []


def test_followup_card_warns_when_a_link_was_removed(env: Env) -> None:
    lead = _sent_lead(env, follow_up=_offered(link_warning=True))

    card = env.service.render_followup(lead)

    assert "Se quitó un enlace no permitido" in card
    assert "Para: jobs@acme.test" in card


@pytest.mark.parametrize("method", ["confirm_followup", "cancel_followup"])
async def test_followup_actions_refuse_an_unknown_lead(live: Env, method: str) -> None:
    with pytest.raises(ServiceError, match="lead inexistente"):
        await getattr(live.service, method)(404)

    assert Smtp.sent == []


async def test_replied_lead_gets_no_followup(live: Env) -> None:
    lead = _sent_lead(live, follow_up=_offered(), outcome="replied")

    await live.service.confirm_followup(lead.id)

    assert "ya tiene una respuesta registrada" in live.notifier.messages[-1]
    assert Smtp.sent == []


async def test_followup_without_recipient_is_not_sent(live: Env) -> None:
    lead = _sent_lead(live, follow_up=_offered(), contact_email=None)

    await live.service.confirm_followup(lead.id)

    assert live.notifier.messages == ["Ese lead no tiene correo de destino."]
    assert Smtp.sent == []


async def test_followup_without_smtp_hands_the_text_to_the_owner(tmp_path) -> None:
    env = build_env(tmp_path, mode="live")
    lead = _sent_lead(env, follow_up=_offered())

    await env.service.confirm_followup(lead.id)

    assert "falta smtp.env" in env.notifier.messages[-1]
    assert env.notifier.messages[-1].endswith("jobs@acme.test:\n\nOne more idea.")
    assert env.db.get_lead(lead.id).meta["follow_up"]["state"] == "offered"


@pytest.mark.parametrize(
    ("concurrent", "message"),
    [
        ({"cancelled_at": "2026-01-01T00:00:00+00:00"}, "fue cancelado"),
        ({"state": "otro"}, "No hay seguimiento pendiente"),
    ],
)
async def test_followup_that_loses_the_claim_is_not_sent(
    live: Env, concurrent: dict, message: str
) -> None:
    lead = _sent_lead(live, follow_up=_offered())
    claim = live.db.claim_followup_send

    def changed_meanwhile(lead_id, now):
        current = live.db.get_lead(lead_id)
        current.meta["follow_up"].update(concurrent)
        live.db.update_lead(current)
        return claim(lead_id, now)

    live.db.claim_followup_send = changed_meanwhile

    await live.service.confirm_followup(lead.id)

    assert message in live.notifier.messages[-1]
    assert Smtp.sent == []


async def test_pause_stops_a_followup_until_sending_resumes(live: Env) -> None:
    lead = _sent_lead(live, follow_up=_offered())
    before = live.db.get_lead(lead.id).meta["follow_up"]
    live.service.set_paused(True)

    with pytest.raises(LimitRefused, match="el envío está en pausa"):
        await live.service.confirm_followup(lead.id)

    assert Smtp.sent == []
    assert live.notifier.messages == []
    assert live.db.get_lead(lead.id).meta["follow_up"] == before

    live.service.set_paused(False)
    await live.service.confirm_followup(lead.id)

    assert len(Smtp.sent) == 1
    assert live.db.get_lead(lead.id).meta["follow_up"]["state"] == "sent"


async def test_dry_run_followup_answers_the_same_while_paused(tmp_path) -> None:
    """Como en las propuestas: el ensayo no envía, así que la pausa no lo frena."""
    env = _with_smtp(build_env(tmp_path))
    lead = _sent_lead(env, follow_up=_offered())
    env.service.set_paused(True)

    await env.service.confirm_followup(lead.id)

    assert env.notifier.messages == [
        "DRY RUN: no enviado (destinatario jobs@acme.test)"
    ]
    assert Smtp.sent == []


@pytest.mark.parametrize("state", ["sending", "send_unknown"])
async def test_followup_in_flight_cannot_be_cancelled(env: Env, state: str) -> None:
    lead = _sent_lead(env, follow_up=_offered(state=state))

    await env.service.cancel_followup(lead.id)

    assert "no puedo cancelarlo" in env.notifier.messages[-1]
    assert "cancelled_at" not in env.db.get_lead(lead.id).meta["follow_up"]


@pytest.mark.parametrize(
    "follow_up", [None, {"sent_at": "2026-01-01T00:00:00+00:00", "state": "sent"}]
)
async def test_cancel_with_nothing_pending_says_so(env: Env, follow_up) -> None:
    lead = _sent_lead(env, follow_up=follow_up)

    await env.service.cancel_followup(lead.id)

    assert env.notifier.messages == ["No hay seguimiento pendiente para ese lead."]
    stored = env.db.get_lead(lead.id).meta.get("follow_up")
    assert stored == follow_up


async def _day(env: Env) -> None:
    """Una vuelta de mantenimiento con el lead ya fuera de las 24 h."""
    env.db.connection.execute(
        "UPDATE leads SET created_at=?",
        ((datetime.now(UTC) - timedelta(days=5)).isoformat(),),
    )
    env.db.connection.commit()
    await env.service.maintenance()


def _cards(env: Env) -> int:
    return sum("Seguimiento de correo" in text for text in env.notifier.messages)


def _restart(env: Env) -> None:
    env.db._migrate()


async def test_a_followup_is_offered_and_sent_once_whatever_the_purges(live) -> None:
    lead = _sent_lead(live)
    for _ in range(3):
        await _day(live)
        _restart(live)
    await live.service.confirm_followup(lead.id)
    for _ in range(3):
        await _day(live)
        _restart(live)
        await live.service.confirm_followup(lead.id)

    assert _cards(live) == 1
    assert len(Smtp.sent) == 1
    assert live.llm.email_followup_calls == 1
    assert live.notifier.messages[-1] == "Ese seguimiento ya se envió."


@pytest.mark.parametrize("card_sent", [True, False])
@pytest.mark.parametrize(
    "closed",
    [
        {"cancelled_at": "2026-01-01T00:00:00+00:00"},
        {"state": "sent", "sent_at": "2026-01-01T00:00:00+00:00"},
        {"state": "send_unknown"},
        {"state": "sending"},
    ],
)
async def test_a_closed_followup_is_not_offered_again(live, closed, card_sent) -> None:
    lead = _sent_lead(live, follow_up=_offered(**closed, card_sent=card_sent))
    for _ in range(2):
        await _day(live)
        await live.service.confirm_followup(lead.id)

    assert _cards(live) == 0
    assert Smtp.sent == []
    assert live.llm.email_followup_calls == 0


async def test_a_followup_that_failed_is_retried_after_the_purge(live) -> None:
    lead = _sent_lead(live)
    await _day(live)

    def refused(*args, **kwargs):
        raise ConnectionRefusedError("sin servidor")

    live.service.smtp_factory = refused
    await live.service.confirm_followup(lead.id)
    await _day(live)
    live.service.smtp_factory = Smtp
    await live.service.confirm_followup(lead.id)

    assert len(Smtp.sent) == 1
    assert _cards(live) == 1


async def test_followup_attempts_survive_the_purge(live) -> None:
    live.service.profile = ""
    lead = _sent_lead(live)
    for _ in range(4):
        await _day(live)

    assert live.db.get_lead(lead.id).meta["follow_up"] == {"attempts": 2}


async def test_the_purge_keeps_only_what_the_followup_needs(live) -> None:
    kept = _offered(link_warning=True, sent_at=None)
    lead = _sent_lead(
        live,
        follow_up={
            **kept,
            "last_error": "550 <x@acme.test>",
            "offered_at": "x",
            "other": 1,
        },
    )
    odd = _sent_lead(live, follow_up="texto", job_id="c-2")
    live.db.purge_derived(datetime.now(UTC) + timedelta(hours=1))

    assert live.db.get_lead(lead.id).meta["follow_up"] == kept
    assert "follow_up" not in live.db.get_lead(odd.id).meta


async def test_a_confirmation_while_the_card_goes_out_is_not_undone(live) -> None:
    lead = _sent_lead(live)
    send = live.notifier.send

    async def tapped_at_once(text, buttons=None, url_buttons=None):
        result = await send(text, buttons=buttons, url_buttons=url_buttons)
        if "Seguimiento de correo" in text:
            await live.service.confirm_followup(lead.id)
        return result

    live.notifier.send = tapped_at_once
    await live.service.prepare_followups()
    await live.service.confirm_followup(lead.id)

    assert len(Smtp.sent) == 1
    stored = live.db.get_lead(lead.id).meta["follow_up"]
    assert stored["state"] == "sent"
    assert stored["card_sent"] is True


async def test_a_reply_recorded_while_drafting_stops_the_offer(live) -> None:
    lead = _sent_lead(live)
    draft = live.service._draft_followup

    async def slow(current):
        result = await draft(current)
        live.service.set_outcome_manual(lead.id, "replied")
        return result

    live.service._draft_followup = slow
    await live.service.prepare_followups()

    assert _cards(live) == 0
    assert live.db.get_lead(lead.id).outcome == "replied"


# Lo que conservaba la purga anterior a `follow_up_kept_since`.
OLD_PURGE_KEYS = {
    "breakdown",
    "bonus",
    "risks",
    "autonomy_notes",
    "estimated_hours",
    "amount_reason",
    "digested_on",
    "payment_verified",
    "competition_band",
    "viewed_by_client",
    "search_name",
    "job_kind",
    "lane",
    "hours_band",
}


def _old_purge(env: Env) -> None:
    """La purga de la versión anterior, sobre todos los leads."""
    for lead in env.db.list_leads():
        kept = {key: lead.meta[key] for key in OLD_PURGE_KEYS if key in lead.meta}
        env.db.connection.execute(
            "UPDATE leads SET title='', meta_json=?, preview_json='{}', "
            "raw_blob=NULL, raw_fetched_at=NULL WHERE id=?",
            (json.dumps(kept), lead.id),
        )
    env.db.connection.commit()


async def _old_day(env: Env) -> None:
    """Un mantenimiento de la versión anterior: purga y ofrece sin más dudas."""
    _old_purge(env)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(env.db, "followup_maybe_offered", lambda *_: False)
        await env.service.prepare_followups()


def _from_an_older_version(env: Env) -> None:
    """La base como la abre por primera vez esta versión."""
    _old_purge(env)
    env.db.connection.execute("DELETE FROM kv WHERE key='follow_up_kept_since'")
    env.db.connection.commit()
    _restart(env)


async def test_leads_purged_by_an_older_version_get_no_second_round(live) -> None:
    lead = _sent_lead(live)
    _from_an_older_version(live)
    for _ in range(2):
        await _day(live)
        _restart(live)
    await live.service.confirm_followup(lead.id)

    assert _cards(live) == 0
    assert Smtp.sent == []


async def test_an_older_lead_not_due_yet_still_gets_its_followup(live) -> None:
    lead = _sent_lead(live, sent_at=datetime.now(UTC) - timedelta(days=2))
    _from_an_older_version(live)
    later = datetime.now(UTC) + timedelta(days=3)
    live.service.clock = lambda: later
    await live.service.maintenance()

    assert _cards(live) == 1
    await live.service.confirm_followup(lead.id)
    assert len(Smtp.sent) == 1


@pytest.mark.parametrize("days_ago", [1, -2.5])
async def test_a_recorded_card_shows_that_the_followup_was_offered(
    live, days_ago
) -> None:
    """El plazo era otro, o la versión anterior volvió a correr tras la marca."""
    lead = _sent_lead(live, sent_at=datetime.now(UTC) - timedelta(days=2))
    now = datetime.now(UTC)
    live.db.record_message(7, lead.id, now - timedelta(days=days_ago))
    _from_an_older_version(live)
    live.service.clock = lambda: now + timedelta(days=3)
    await live.service.maintenance()

    assert _cards(live) == 0


def _marked_days_ago(env: Env, upgraded: bool) -> None:
    """Base nacida con esta versión, o actualizada antes de enviar el lead."""
    if upgraded:
        _sent_lead(env, job_id="old", sent_at=datetime.now(UTC) - timedelta(days=30))
        _from_an_older_version(env)
        since = (datetime.now(UTC) - timedelta(days=6)).isoformat()
        env.db.set_kv("follow_up_kept_since", since)


@pytest.mark.parametrize("follow_up", [None, {"attempts": 1}])
@pytest.mark.parametrize("upgraded", [False, True])
async def test_asking_about_a_lead_does_not_cost_its_followup(
    live, upgraded, follow_up
) -> None:
    """La respuesta a «¿qué les dije?» se anota igual que una tarjeta."""
    _marked_days_ago(live, upgraded)
    now = datetime.now(UTC)
    lead = _sent_lead(live, sent_at=now - timedelta(days=5), follow_up=follow_up)
    for hours in (48, 1):  # antes y después de vencer
        live.db.record_message(hours, lead.id, now - timedelta(hours=hours))
    for _ in range(3):
        await _day(live)

    assert _cards(live) == 1
    for _ in range(2):
        await live.service.confirm_followup(lead.id)
    assert len(Smtp.sent) == 1


@pytest.mark.parametrize("draft_fails", [True, False])
@pytest.mark.parametrize("ended", ["sent by old", "sent by new", "cancelled by new"])
@pytest.mark.parametrize("upgraded", [False, True])
async def test_going_back_a_version_does_not_repeat_a_followup(
    live, upgraded, ended, draft_fails
) -> None:
    """La versión anterior borra `follow_up` y se cae antes de ofrecerlo otra vez."""
    _marked_days_ago(live, upgraded)
    lead = _sent_lead(live)
    await (_old_day if ended == "sent by old" else _day)(live)
    if ended == "cancelled by new":
        await live.service.cancel_followup(lead.id)
    else:
        await live.service.confirm_followup(lead.id)
    mails = len(Smtp.sent)
    assert (_cards(live), mails) == (1, 0 if ended == "cancelled by new" else 1)

    if draft_fails:
        profile, live.service.profile = live.service.profile, ""
        await _old_day(live)
        live.service.profile = profile
    else:
        _old_purge(live)
    _restart(live)
    for _ in range(2):
        await _day(live)
        await live.service.confirm_followup(lead.id)

    assert (_cards(live), len(Smtp.sent)) == (1, mails)


@pytest.mark.parametrize("purged_by_old", [False, True])
@pytest.mark.parametrize("upgraded", [False, True])
async def test_a_lead_never_followed_up_gets_it_once(
    live, upgraded, purged_by_old
) -> None:
    _marked_days_ago(live, upgraded)
    lead = _sent_lead(live)
    if purged_by_old:
        _old_purge(live)
        _restart(live)
    for _ in range(3):
        await _day(live)
        await live.service.confirm_followup(lead.id)

    assert (_cards(live), len(Smtp.sent)) == (1, 1)


async def test_only_an_unbroken_purge_history_vouches_for_the_followup(live) -> None:
    lead = _sent_lead(live)

    def purge() -> bool:
        live.db.purge_derived(datetime.now(UTC) + timedelta(hours=1))
        return "follow_up_kept" in live.db.get_lead(lead.id).meta

    assert [purge(), purge()] == [True, True]
    _old_purge(live)
    assert [purge(), purge()] == [False, False]


async def test_an_unreadable_followup_is_drafted_again(live) -> None:
    lead = _sent_lead(live, follow_up="texto")
    await live.service.prepare_followups()

    assert live.db.get_lead(lead.id).meta["follow_up"]["state"] == "offered"


async def test_a_new_database_does_not_doubt_its_own_leads(live) -> None:
    assert live.db.get_kv("follow_up_kept_since") == ""
    lead = _sent_lead(live)
    _restart(live)

    assert live.db.get_kv("follow_up_kept_since") == ""
    assert live.db.followup_maybe_offered(lead, 4) is False
    lead.sent_at = None
    assert live.db.followup_maybe_offered(lead, 4) is False
