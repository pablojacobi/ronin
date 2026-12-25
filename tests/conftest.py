from __future__ import annotations

import asyncio
import copy
import ipaddress
import json
import os
import shutil
import socket
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ronin.config import Rubric, Settings
from ronin.crypto import Crypto
from ronin.db import Database
from ronin.jobs import parse_budget
from ronin.portals.upwork.client import OrgUidError, UpworkClient
from ronin.service import RoninService

REPO = Path(__file__).resolve().parents[1]

# Lo único que un test puede ejecutar de verdad, además de lo que cree en un temporal.
# `platform` usa uname y file, y pytest-xdist usa `platform`.
ALLOWED_PROGRAMS = frozenset({"git", "uname", "file", Path(sys.executable).name})
_TEMP = Path(tempfile.gettempdir()).resolve()

blocked: list[str] = []
"""Salidas que la guarda cortó y que ningún test reconoció todavía."""


def _is_local_host(host: object) -> bool:
    if isinstance(host, bytes):
        host = host.decode(errors="replace")
    if host in (None, "", "localhost"):
        return True
    try:
        address = ipaddress.ip_address(str(host).split("%")[0])
    except ValueError:
        return False
    return address.is_loopback or address.is_unspecified


def _is_allowed_program(program: object) -> bool:
    path = Path(os.fsdecode(program))  # type: ignore[arg-type]
    if path.name in ALLOWED_PROGRAMS:
        return True
    return path.is_absolute() and path.resolve().is_relative_to(_TEMP)


def _no_way_out(event: str, args: tuple) -> None:
    """Corta la red y los programas reales, los use quien los use.

    Es un hook de auditoría: un test no lo puede quitar con `monkeypatch`, y cubre
    también asyncio, httpx y los hilos.

    Límites aceptados: no ve lo que haga un programa permitido, así que un Python hijo
    puede salir, ni una llamada directa a `_posixsubprocess`.
    """
    if event in ("socket.connect", "socket.sendto", "socket.sendmsg"):
        sock, address = args[:2]
        if sock.family not in (socket.AF_INET, socket.AF_INET6) or address is None:
            return
        allowed, target = _is_local_host(address[0]), f"red: {address[0]}"
    elif event in (
        "socket.getaddrinfo",
        "socket.gethostbyname",
        "socket.gethostbyaddr",
    ):
        allowed, target = _is_local_host(args[0]), f"nombre: {args[0]}"
    elif event == "socket.getnameinfo":
        allowed, target = _is_local_host(args[0][0]), f"nombre: {args[0][0]}"
    elif event in ("subprocess.Popen", "os.exec", "os.posix_spawn"):
        allowed, target = _is_allowed_program(args[0]), f"programa: {args[0]}"
    elif event == "os.system":
        allowed, target = False, f"programa: {args[0]}"
    else:
        return
    if not allowed:
        blocked.append(target)
        raise RuntimeError(f"un test intentó salir de verdad ({target})")


sys.addaudithook(_no_way_out)


@pytest.fixture(autouse=True)
def no_way_out():
    """Falla el test aunque el código se haya tragado el error de la guarda."""
    blocked.clear()
    yield
    if blocked:
        targets = ", ".join(blocked)
        blocked.clear()
        pytest.fail(f"el test intentó salir de verdad ({targets})", pytrace=False)


@pytest.fixture(autouse=True)
def close_databases(monkeypatch: pytest.MonkeyPatch):
    """Cierra al terminar cada test las bases que el test o la CLI abrieron."""
    opened: list[Database] = []
    init = Database.__init__

    def tracked_init(self: Database, path: Path) -> None:
        init(self, path)
        opened.append(self)

    monkeypatch.setattr(Database, "__init__", tracked_init)
    yield
    for db in opened:
        db.close()


class FakeMcp:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.responses: dict[tuple[str, str | None], object] = {}

    async def call_json(self, tool: str, arguments: dict) -> dict:
        self.calls.append((tool, arguments))
        name = tool.removeprefix("upwork__")
        action = arguments.get("action")
        value = self.responses.get((name, action))
        if callable(value):
            return value(arguments)
        if isinstance(value, Exception):
            raise value
        return copy.deepcopy(value) if value is not None else {}

    def count(self, tool: str) -> int:
        return sum(1 for name, _ in self.calls if name == f"upwork__{tool}")


def json_too_deep(monkeypatch, deep: str) -> None:
    """Leer `deep` como JSON agota la recursión, sea cual sea la pila de la máquina."""
    real = json.loads

    def loads(text, *args, **kwargs):
        if text in (deep, deep.encode()):
            raise RecursionError
        return real(text, *args, **kwargs)

    monkeypatch.setattr(json, "loads", loads)


def nested_task_group(leaf: BaseException) -> ExceptionGroup:
    """Grupo dentro de grupo, como anyio al salir del cliente MCP."""
    return ExceptionGroup(
        "unhandled errors in a TaskGroup",
        [ExceptionGroup("unhandled errors in a TaskGroup", [leaf])],
    )


class FakeLlm:
    def __init__(self) -> None:
        self.score_data = score_payload()
        self.draft_data = draft_payload()
        self.draft_responses: list[dict] = []
        self.score_error: Exception | None = None
        self.draft_error: Exception | None = None
        self.score_calls = 0
        self.draft_calls = 0
        self.email_draft_calls = 0
        self.email_draft_data = email_draft_payload()
        self.email_followup_calls = 0
        self.email_followup_data = {
            "subject": "A quick idea for the integration",
            "body": (
                "I wrote earlier about the backend work. One thing I would "
                "check first is the current data model, so the migration stays "
                "small.\n\nAlex Rivera"
            ),
        }
        self.email_followup_jobs: list[dict] = []
        self.email_followup_first: list[dict] = []
        self.email_followup_error: Exception | None = None
        self.score_jobs: list[dict] = []
        self.draft_jobs: list[dict] = []
        self.draft_links: list[list[str] | None] = []
        self.draft_reasons: list[dict] = []
        self.email_draft_jobs: list[dict] = []
        self.email_draft_links: list[list[str] | None] = []
        self.answer_data: dict = {"answer": "Respuesta breve.", "research_queries": []}
        self.answer_error: Exception | None = None
        self.answer_calls = 0
        self.answer_payloads: list[dict] = []
        self.research_data: dict = {
            "findings": "Discogs usa una API pública.",
            "sources": ["https://example.com/discogs"],
        }
        self.research_error: Exception | None = None
        self.research_calls = 0
        self.research_queries: list[str] = []
        self.last_fallback_provider: str | None = None
        self.score_sources: list[str | None] = []
        self.draft_sources: list[str | None] = []
        self.email_draft_sources: list[str | None] = []
        self.answer_sources: list[str | None] = []
        self.reply_draft_calls = 0
        self.reply_draft_data: dict = {"reply": "Gracias, ¿te parece el martes?"}
        self.reply_draft_jobs: list[dict] = []
        self.reply_draft_messages: list[str] = []

    def answer(
        self,
        payload: dict,
        *,
        source: str | None = None,
        lead_id: int | None = None,
    ) -> dict:
        self.answer_calls += 1
        self.answer_payloads.append(copy.deepcopy(payload))
        self.answer_sources.append(source)
        json.dumps(payload, ensure_ascii=False)
        if self.answer_error:
            raise self.answer_error
        return copy.deepcopy(self.answer_data)

    def research(self, query: str) -> dict:
        self.research_calls += 1
        self.research_queries.append(query)
        if self.research_error:
            raise self.research_error
        return copy.deepcopy(self.research_data)

    def score(
        self,
        rubric_raw: dict,
        job: dict,
        *,
        source: str | None = None,
        lead_id: int | None = None,
    ) -> dict:
        self.score_calls += 1
        self.score_jobs.append(copy.deepcopy(job))
        self.score_sources.append(source)
        json.dumps({"rubric": rubric_raw, "job": job}, ensure_ascii=False)
        if self.score_error:
            raise self.score_error
        return copy.deepcopy(self.score_data)

    def draft(
        self,
        profile: str,
        job: dict,
        score_reasons: dict,
        *,
        allowed_links: list[str] | None = None,
        source: str | None = None,
        lead_id: int | None = None,
    ) -> dict:
        self.draft_calls += 1
        self.draft_jobs.append(copy.deepcopy(job))
        self.draft_reasons.append(copy.deepcopy(score_reasons))
        self.draft_links.append(None if allowed_links is None else list(allowed_links))
        self.draft_sources.append(source)
        json.dumps(
            {"profile": profile, "job": job, "score_reasons": score_reasons},
            ensure_ascii=False,
        )
        if self.draft_error:
            raise self.draft_error
        if self.draft_responses:
            return copy.deepcopy(self.draft_responses.pop(0))
        return copy.deepcopy(self.draft_data)

    def draft_email(
        self,
        profile: str,
        job: dict,
        score_reasons: dict,
        *,
        allowed_links: list[str] | None = None,
        source: str | None = None,
        lead_id: int | None = None,
    ) -> dict:
        self.email_draft_calls += 1
        self.email_draft_jobs.append(copy.deepcopy(job))
        self.email_draft_sources.append(source)
        self.email_draft_links.append(
            None if allowed_links is None else list(allowed_links)
        )
        json.dumps(
            {
                "profile": profile,
                "job": job,
                "score_reasons": score_reasons,
                "allowed_links": allowed_links,
            },
            ensure_ascii=False,
        )
        return copy.deepcopy(self.email_draft_data)

    def draft_email_followup(
        self,
        profile: str,
        job: dict,
        score_reasons: dict,
        first_email: dict,
        *,
        allowed_links: list[str] | None = None,
        source: str | None = None,
        lead_id: int | None = None,
    ) -> dict:
        self.email_followup_calls += 1
        self.email_followup_jobs.append(copy.deepcopy(job))
        self.email_followup_first.append(copy.deepcopy(first_email))
        json.dumps(
            {
                "profile": profile,
                "job": job,
                "score_reasons": score_reasons,
                "first_email": first_email,
                "allowed_links": allowed_links,
            },
            ensure_ascii=False,
        )
        if self.email_followup_error:
            raise self.email_followup_error
        return copy.deepcopy(self.email_followup_data)

    def draft_reply(
        self,
        profile: str,
        job: dict,
        client_message: str,
        *,
        source: str | None = None,
        lead_id: int | None = None,
    ) -> dict:
        self.reply_draft_calls += 1
        self.reply_draft_jobs.append(copy.deepcopy(job))
        self.reply_draft_messages.append(client_message)
        json.dumps(
            {"profile": profile, "job": job, "client_message": client_message},
            ensure_ascii=False,
        )
        return copy.deepcopy(self.reply_draft_data)


@dataclass
class FakeNotifier:
    messages: list[str] = field(default_factory=list)
    buttons: list[list[list[tuple[str, str]]] | None] = field(default_factory=list)
    url_buttons: list[list[tuple[str, str]] | None] = field(default_factory=list)
    ids: list[int] = field(default_factory=list)

    async def send(self, text: str, buttons=None, url_buttons=None) -> int:
        self.messages.append(text)
        self.buttons.append(buttons)
        self.url_buttons.append(url_buttons)
        message_id = 1000 + len(self.messages)
        self.ids.append(message_id)
        return message_id


def score_payload(
    *,
    autonomy: float = 25,
    fit: float = 20,
    rate: float = 20,
    client: float = 15,
    competition: float = 8,
    recurring: float = 0,
    discard_reason: str | None = None,
) -> dict:
    return {
        "criteria": {
            "autonomy": {"points": autonomy, "reason": "async y testeable"},
            "fit": {"points": fit, "reason": "stack del dueño"},
            "rate": {"points": rate, "reason": "buena tarifa"},
            "client": {"points": client, "reason": "cliente con historial"},
            "competition": {"points": competition, "reason": "pocas propuestas"},
        },
        "bonus": {
            "recurring": {"points": recurring, "reason": "mantenimiento"},
        },
        "estimated_hours": 10,
        "risks": "ninguno",
        "autonomy_notes": "ok",
        "discard_reason": discard_reason,
    }


def draft_payload(**overrides) -> dict:
    data = {
        "cover_letter": "Hola, puedo entregar esto con Python y FastAPI.",
        "answers": [],
        "proposed_charged_amount": 500,
        "amount_reason": "coherente con el presupuesto",
        "estimated_duration": "1_to_3_months",
        "milestones": [
            {
                "description": "Research and confirm the integration scope",
                "amount": 150,
            },
            {
                "description": "Deliver the tested API and handover notes",
                "amount": 350,
            },
        ],
        "opening_request": {"kind": "none", "word": None},
        "requested_details": [],
        "core_experience": {"missing": False, "skill": None, "quote": None},
    }
    data.update(overrides)
    return data


def email_draft_payload(**overrides) -> dict:
    data = {
        "subject": "Python automation for your team",
        "body": "Hello, I can build this with Python and FastAPI.\n\nAlex Rivera",
    }
    data.update(overrides)
    return data


def job_detail(**overrides) -> dict:
    """find_jobs action=get, con la forma real (valores sintéticos)."""
    detail = {
        "status": "ok",
        "applied": False,
        "can_apply": True,
        "connects_cost": 8,
        "connects_balance": 90,
        "client_record": {
            "contracts_active": 1,
            "contracts_total": 12,
            "feedback_count": 10,
            "feedback_score": 4.9,
            "hire_rate_percent": 80,
            "hours_total": 900,
            "jobs_posted": 15,
            "jobs_with_hires": 12,
            "open_jobs": 2,
        },
        "screening_questions": ["¿Qué horario tienes?"],
        "proposals_tier_unavailable": False,
        "bid_stats_available": True,
        "plan": "Basic",
        "preferred_qualifications": {
            "english_proficiency": "conversational",
            "has_portfolio": True,
            "min_hours_worked": 100,
            "min_job_success_score": 90,
            "rising_talent": False,
        },
        "data": {
            "marketplaceJobPosting": {
                "id": "1234567890",
                "url": "https://www.upwork.com/jobs/~1234567890",
                "content": {
                    "title": "Python automation",
                    "description": "Build a small async API with FastAPI.",
                },
                "contractTerms": {
                    "contractType": "FIXED",
                    "experienceLevel": "intermediate",
                    "personsToHire": 1,
                    "fixedPriceContractTerms": {
                        "amount": {
                            "currency": "USD",
                            "rawValue": "500.00",
                            "displayValue": "$500.00",
                        }
                    },
                },
                "clientCompanyPublic": {
                    "id": "client-1",
                    "country": {"name": "Freedonia"},
                    "timezone": "Etc/GMT+3",
                },
                "classification": {
                    "category": {"preferredLabel": "Web Development"},
                    "subCategory": {"preferredLabel": "Backend"},
                },
                "activityStat": {
                    "jobActivity": {
                        "invitesSent": 0,
                        "totalHired": 0,
                        "totalInvitedToInterview": 0,
                        "totalOffered": 0,
                    }
                },
                "workFlowState": {"status": "ACTIVE"},
            }
        },
    }
    detail.update(overrides)
    return detail


def job_raw(**overrides) -> dict:
    """Respuesta combinada search+get, con la forma real de Upwork."""
    job_type = overrides.get("job_type", "fixed")
    budget = overrides.get(
        "budget", "$500.00" if job_type == "fixed" else "$45.00-$60.00/hr"
    )
    fixed, hourly_min, hourly_max = parse_budget(budget, job_type)
    title = overrides.get("title", "Python automation")
    description = overrides.get("description", "Build a small async API with FastAPI.")
    url = overrides.get("url", "https://www.upwork.com/jobs/~1234567890")
    job_id = overrides.get("id", "1234567890")
    now = datetime.now(UTC).isoformat()
    search = {
        "id": job_id,
        "title": title,
        "url": url,
        "budget": budget,
        "job_type": job_type,
        "experience_level": "intermediate",
        "created_date": overrides.get("created_date", now),
        "published_date": overrides.get(
            "published_date", overrides.get("created_date", now)
        ),
        "proposals_tier": overrides.get("proposals_tier", "5 to 10"),
        "duration": "less_than_1_month",
        "freelancers_to_hire": 1,
        "description_snippet": description,
        "skills": overrides.get("skills", ["Python", "FastAPI"]),
        "client": {"country": overrides.get("client_country", "Freedonia")},
        "job_activity": {
            "invited_to_interview": 0,
            "invites_sent": 1,
            "total_hired": 0,
            "total_offered": 0,
        },
    }
    detail = job_detail()
    if "id" in overrides:
        detail["data"]["marketplaceJobPosting"]["id"] = overrides["id"]
    detail["applied"] = overrides.get("applied", False)
    detail["can_apply"] = overrides.get("can_apply", True)
    detail["connects_cost"] = overrides.get("connects_cost", 8)
    detail["screening_questions"] = overrides.get(
        "screening_questions", ["¿Qué horario tienes?"]
    )
    if "client_record" in overrides:
        detail["client_record"] = overrides["client_record"]
    posting = detail["data"]["marketplaceJobPosting"]
    posting["title"] = title
    posting["url"] = url
    posting["content"]["title"] = title
    posting["content"]["description"] = description
    if "contractTerms" in overrides:
        posting["contractTerms"] = overrides["contractTerms"]
    elif job_type == "hourly":
        hourly_terms = {"contractType": "HOURLY"}
        if hourly_min is not None or hourly_max is not None:
            hourly_terms["hourlyContractTerms"] = {
                "min": hourly_min,
                "max": hourly_max,
            }
        posting["contractTerms"] = hourly_terms
    else:
        posting["contractTerms"]["fixedPriceContractTerms"]["amount"]["rawValue"] = (
            f"{fixed:.2f}" if fixed is not None else None
        )
    if "client_country" in overrides:
        posting["clientCompanyPublic"]["country"]["name"] = overrides["client_country"]
    return {**search, **detail}


def owner_notice(exc: Exception) -> str:
    """El aviso que da el servicio ante un problema del portal con el dueño."""
    return "organization_notice" if isinstance(exc, OrgUidError) else "session_notice"


def make_settings(tmp_path: Path, *, mode: str = "dry_run") -> Settings:
    config_dir = tmp_path / "config"
    data_dir = tmp_path / "data"
    config_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy(REPO / "config" / "rubric.yaml", config_dir / "rubric.yaml")
    (config_dir / "searches.yaml").write_text("searches: []\n", encoding="utf-8")
    (config_dir / "profile.md").write_text(
        "Desarrollador senior Python/FastAPI. Hecho verificado: APIs.", encoding="utf-8"
    )
    return Settings(config_dir=config_dir, data_dir=data_dir, mode=mode)


@dataclass
class Env:
    settings: Settings
    db: Database
    mcp: FakeMcp
    upwork: UpworkClient
    llm: FakeLlm
    notifier: FakeNotifier
    service: RoninService
    crypto: Crypto


def build_env(tmp_path: Path, *, mode: str = "dry_run") -> Env:
    settings = make_settings(tmp_path, mode=mode)
    db = Database(settings.db_path)
    Crypto.create_key(settings.data_key_path)
    mcp = FakeMcp()
    upwork = UpworkClient(db=db, oauth_path=settings.oauth_path, org_uid="ORG", mcp=mcp)
    llm = FakeLlm()
    notifier = FakeNotifier()
    service = RoninService(
        settings=settings,
        db=db,
        rubric=Rubric.load(settings.config_dir / "rubric.yaml"),
        upwork=upwork,
        llm=llm,
        notifier=notifier,
        crypto=Crypto(settings.data_key_path),
    )
    return Env(
        settings=settings,
        db=db,
        mcp=mcp,
        upwork=upwork,
        llm=llm,
        notifier=notifier,
        service=service,
        crypto=Crypto(settings.data_key_path),
    )


def save_session(env: Env) -> None:
    """Una sesión de Upwork guardada, como la deja `ronin login upwork`."""
    path = env.settings.oauth_path
    path.parent.mkdir(parents=True, exist_ok=True)
    tokens = {"access_token": "access-x", "token_type": "Bearer"}
    path.write_text(json.dumps({"tokens": tokens}), encoding="utf-8")


def make_sent(db: Database, job_id: str, *, connects: int = 5, sent_at=None) -> None:
    from ronin.models import Lead

    lead = Lead(id=None, source="upwork", job_id=job_id)
    db.add_lead(lead)
    lead.status = "sent"
    lead.connects_cost = connects
    lead.sent_at = sent_at or datetime.now(UTC)
    db.update_lead(lead)


class FakeEntryPoint:
    def __init__(self, name: str, loaded: Any) -> None:
        self.name = name
        self.loaded = loaded
        self.loads = 0

    def load(self) -> Any:
        self.loads += 1
        if isinstance(self.loaded, BaseException):
            raise self.loaded
        return self.loaded


@pytest.fixture
def install_portals(monkeypatch):
    """Simula paquetes instalados con un portal cada uno."""
    from ronin.portals import registry

    def install(*points: FakeEntryPoint) -> None:
        def entry_points(*, group: str):
            assert group == "ronin.portals"
            return points

        monkeypatch.setattr(registry, "entry_points", entry_points)

    return install


def use_upwork(env: Env) -> Env:
    """El dueño tiene una búsqueda de Upwork, así que ese portal está en uso."""
    env.service.searches = [{"name": "python", "query": "python"}]
    return env


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return build_env(tmp_path)


__all__ = [
    "FakeEntryPoint",
    "Env",
    "FakeLlm",
    "FakeMcp",
    "FakeNotifier",
    "build_env",
    "draft_payload",
    "email_draft_payload",
    "job_raw",
    "make_sent",
    "make_settings",
    "json_too_deep",
    "nested_task_group",
    "score_payload",
]

_ = SimpleNamespace


class PortalLimit:
    """Vence el tope de la llamada en curso sin que importe cuánto tarda la máquina."""

    def __init__(self) -> None:
        self.given: list[float] = []
        """Los segundos de cada tope que se puso, en orden."""
        self.hung: float | None = None
        """Los del tope de la llamada que se colgó."""
        self._last: asyncio.Timeout | None = None

    def start(self, seconds: float) -> asyncio.Timeout:
        self.given.append(seconds)
        self._last = asyncio.timeouts.timeout(seconds)
        return self._last

    async def hang(self) -> None:
        """No vuelve nunca: solo la saca su tope, que vence ahora."""
        self.hung = self.given[-1]
        self._last.reschedule(asyncio.get_running_loop().time())
        await asyncio.Event().wait()


@pytest.fixture
def portal_limit(monkeypatch) -> PortalLimit:
    limit = PortalLimit()
    monkeypatch.setattr(asyncio, "timeout", limit.start)
    return limit


def filled_example_text() -> str:
    """`answers.example.yaml` con lo que el setup no acepta sin cambiar, cambiado."""
    text = (REPO / "config" / "answers.example.yaml").read_text(encoding="utf-8")
    for old, new in (
        ("Nombre Inventado", "Persona de Prueba"),
        ("Ciudad Ejemplo", "Ciudad de Prueba"),
        ("Mantengo una API de reservas", "Mantengo una API de pedidos"),
    ):
        assert text.count(old) == 1, old
        text = text.replace(old, new)
    return text


def filled_example(directory: Path) -> Path:
    path = directory / "filled.yaml"
    path.write_text(filled_example_text(), encoding="utf-8")
    return path
