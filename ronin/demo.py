"""Modo demo: servicio y bot reales con clientes falsos y datos sintéticos."""

from __future__ import annotations

import copy
import os
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import yaml

from .config import DEFAULT_CONFIG_DIR, DEFAULT_DATA_DIR, Rubric, Settings
from .crypto import Crypto
from .db import Database
from .http import Http
from .i18n import tr
from .logging_setup import configure_logging
from .models import Lead
from .notifier import Notifier
from .service import RoninService, ServiceError

DEMO_CONFIG_DIR = Path.home() / ".config" / "ronin-demo"
DEMO_DATA_DIR = Path.home() / ".local" / "share" / "ronin-demo"
_ASSETS = Path(__file__).resolve().parent.parent / "config" / "demo"
_DEFAULT_RUBRIC = Path(__file__).resolve().parent.parent / "config" / "rubric.yaml"

JOB_RAG = "demo-rag-kb-001"
JOB_BILLING = "demo-django-billing-002"
DEMO_JOB_IDS = (JOB_RAG, JOB_BILLING)
DEMO_MARKER = ".ronin-demo"


class DemoError(RuntimeError):
    pass


class NullNotifier(Notifier):
    async def send(self, text: str, buttons=None, url_buttons=None) -> int | None:
        print(text)
        return None


def guard_demo_dirs(config_dir: Path, data_dir: Path) -> None:
    """Nunca arranca el demo sobre la configuración o los datos de producción."""
    config = Path(config_dir).expanduser().resolve()
    data = Path(data_dir).expanduser().resolve()
    protected_config = {DEFAULT_CONFIG_DIR.resolve()}
    protected_data = {DEFAULT_DATA_DIR.resolve()}
    for env_name, protected in (
        ("RONIN_CONFIG_DIR", protected_config),
        ("RONIN_DATA_DIR", protected_data),
    ):
        value = os.environ.get(env_name)
        if value:
            protected.add(Path(value).expanduser().resolve())
    if config in protected_config:
        raise DemoError(
            f"El modo demo no usa la configuración de producción ({config})."
        )
    if data in protected_data:
        raise DemoError(f"El modo demo no usa los datos de producción ({data}).")


def _demo_database_files(config_dir: Path, data_dir: Path) -> list[Path]:
    base = Settings(config_dir, data_dir).db_path
    return [base.with_name(base.name + suffix) for suffix in ("", "-wal", "-shm")]


def prepare_demo_dirs(config_dir: Path, data_dir: Path) -> None:
    guard_demo_dirs(config_dir, data_dir)
    config_dir.mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)
    config_marker = config_dir / DEMO_MARKER
    marker = data_dir / DEMO_MARKER
    if not config_marker.exists() and (config_dir / "ronin.yaml").exists():
        raise DemoError(
            f"El modo demo no usa {config_dir}: hay un ronin.yaml sin la marca "
            f"{DEMO_MARKER}. Si es tu directorio de demo, crea la marca con "
            f"`touch {config_marker}`; si no, usa --config-dir con otro directorio."
        )
    if not marker.exists():
        databases = [
            path for path in _demo_database_files(config_dir, data_dir) if path.exists()
        ]
        if databases:
            raise DemoError(
                f"El modo demo no usa {data_dir}: hay una base sin la marca "
                f"{DEMO_MARKER}. Si es tu directorio de demo, crea la marca con "
                f"`touch {marker}`; si no, usa --data-dir con otro directorio."
            )
    if not config_marker.exists():
        config_marker.write_text("ronin demo\n", encoding="utf-8")
    if not marker.exists():
        marker.write_text("ronin demo\n", encoding="utf-8")
    for source, name in (
        (_ASSETS / "ronin.demo.yaml", "ronin.yaml"),
        (_ASSETS / "profile.md", "profile.md"),
        (_DEFAULT_RUBRIC, "rubric.yaml"),
    ):
        target = config_dir / name
        if target.exists():
            continue
        if not source.exists():
            raise DemoError(f"Falta el archivo de demo {source}")
        shutil.copyfile(source, target)
    searches = config_dir / "searches.yaml"
    if not searches.exists():
        searches.write_text("searches: []\n", encoding="utf-8")


def read_demo_chat_id(config_dir: Path) -> int:
    path = config_dir / "ronin.yaml"
    if not path.exists():
        raise DemoError(
            f"Falta {path}; arranca `uv run ronin demo` una vez para crearlo."
        )
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    value = raw.get("telegram_chat_id") if isinstance(raw, dict) else None
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise DemoError(f"telegram_chat_id debe ser numérico en {path}") from exc


def read_demo_token(config_dir: Path) -> str:
    path = config_dir / "telegram_token"
    if not path.exists():
        raise DemoError(
            f"Falta {path}. Crea un bot de prueba con BotFather y guarda el token ahí."
        )
    token = path.read_text(encoding="utf-8").strip()
    if not token:
        raise DemoError(f"{path} está vacío.")
    return token


def build_demo_settings(config_dir: Path, data_dir: Path) -> Settings:
    prepare_demo_dirs(config_dir, data_dir)
    settings = Settings.load(config_dir, data_dir, demo=True)
    settings.mode = "live"
    settings.telegram_bot_token = read_demo_token(config_dir)
    settings.telegram_chat_id = read_demo_chat_id(config_dir)
    settings.auto_send = False
    settings.prepare_priority = False
    settings.ui_language = "en"
    return settings


def _reset_demo_db(settings: Settings) -> None:
    paths = [
        settings.db_path.with_name(settings.db_path.name + suffix)
        for suffix in ("", "-wal", "-shm")
    ]
    existing = [path for path in paths if path.exists()]
    if not existing:
        return
    marker = settings.data_dir / DEMO_MARKER
    if not marker.exists():
        raise DemoError(
            f"El modo demo no borra {settings.db_path} sin la marca {DEMO_MARKER}."
        )
    for path in existing:
        path.unlink()


def _now() -> datetime:
    return datetime.now(UTC)


def synthetic_jobs(now: datetime | None = None) -> list[dict[str, Any]]:
    """Publicaciones inventadas con la forma de find_jobs (search)."""
    now = now or _now()
    fresh = (now - timedelta(minutes=40)).isoformat()
    fresh_fixed = (now - timedelta(minutes=55)).isoformat()
    return [
        {
            "id": JOB_RAG,
            "title": "Build a RAG chatbot over our PDF knowledge base",
            "url": "https://www.upwork.com/jobs/~demo-rag-kb-001",
            "job_type": "hourly",
            "budget": "$45.00-$70.00/hr",
            "published_date": fresh,
            "proposals_tier": "5 to 10",
            "connects_cost": 11,
            "applied": False,
            "can_apply": True,
            "screening_questions": [
                "What experience do you have with retrieval-augmented generation?"
            ],
            "client": {"country": "United States"},
            "client_record": {
                "contracts_active": 2,
                "contracts_total": 24,
                "feedback_count": 23,
                "feedback_score": 4.9,
                "hire_rate_percent": 85,
                "jobs_posted": 26,
                "jobs_with_hires": 18,
                "open_jobs": 1,
            },
            "skills": ["Python", "LLM", "RAG", "FastAPI", "PostgreSQL"],
            "description": (
                "We have about 400 internal PDFs (policies, product guides and "
                "support articles) and our team wastes hours searching them. We "
                "want a chat assistant that answers in English with citations to "
                "the source pages. You would own the ingestion pipeline, the "
                "retrieval layer and a small API our web app can call. We already "
                "use Python and PostgreSQL. Deliverables: working ingestion "
                "scripts, a documented chat endpoint, a small evaluation set and "
                "handover notes. Async communication, no daily standups."
            ),
        },
        {
            "id": JOB_BILLING,
            "title": "Fix duplicate Stripe charges in our Django billing flow",
            "url": "https://www.upwork.com/jobs/~demo-django-billing-002",
            "job_type": "fixed",
            "budget": "$700.00",
            "published_date": fresh_fixed,
            "proposals_tier": "5 to 10",
            "connects_cost": 13,
            "applied": False,
            "can_apply": True,
            "screening_questions": [],
            "client": {"country": "Canada"},
            "client_record": {
                "contracts_total": 41,
                "feedback_count": 36,
                "feedback_score": 4.8,
                "hire_rate_percent": 78,
                "jobs_posted": 52,
                "jobs_with_hires": 44,
                "open_jobs": 2,
            },
            "skills": ["Python", "Django", "Stripe", "PostgreSQL"],
            "description": (
                "Some customers are being charged twice when our webhook retries "
                "after a timeout. We need idempotency keys on the payment path, a "
                "regression test that replays a duplicated event, and a short "
                "write-up of the fix. The app is Django with PostgreSQL and the "
                "billing code is small but critical. We can give you a staging "
                "account and a set of recorded events. Acceptance: replaying the "
                "same event twice creates one charge, and the test suite covers it."
            ),
        },
    ]


class _RaisingTransport(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        raise DemoError("El modo demo no hace peticiones de red.")


class DemoHttp(Http):
    """HTTP falso: cualquier intento de red demuestra que algo salió mal."""

    def __init__(self) -> None:
        super().__init__(transport=_RaisingTransport())

    async def get_text(self, url: str) -> str:
        raise DemoError("El modo demo no hace peticiones de red.")


class DemoUpwork:
    """Cliente de Upwork falso: solo datos sintéticos y respuestas locales."""

    def __init__(self, *, now=_now) -> None:
        self._now = now
        self.find_calls = 0
        self.preview_calls: list[dict[str, Any]] = []
        self.confirm_calls: list[dict[str, Any]] = []
        self.org_uid = "demo-org"

    async def list_accounts(self) -> dict:
        return {"accounts": []}

    async def search_jobs(self, params: dict, *, paced: bool = False) -> list[dict]:
        rows, _ = await self.search_jobs_page(params, paced=paced)
        return rows

    async def search_jobs_page(
        self, params: dict, *, paced: bool = False, expect_cursor: bool = False
    ) -> tuple[list[dict], str | None]:
        self.find_calls += 1
        return synthetic_jobs(self._now()), None

    async def smart_search(self, params: dict, *, paced: bool = False) -> list[dict]:
        rows, _ = await self.smart_search_page(params, paced=paced)
        return rows

    async def smart_search_page(
        self, params: dict, *, paced: bool = False, expect_cursor: bool = False
    ) -> tuple[list[dict], str | None]:
        self.find_calls += 1
        return synthetic_jobs(self._now()), None

    async def get_job(self, job_id: str, *, paced: bool = False) -> dict:
        for job in synthetic_jobs(self._now()):
            if job["id"] == str(job_id):
                return job
        raise ServiceError("The demo only knows its synthetic jobs.")

    async def list_proposals(
        self, status: str = "Accepted", **extra: Any
    ) -> list[dict]:
        return []

    async def proposals_page(
        self,
        status: str = "Accepted",
        *,
        limit: int = 10,
        cursor: str | None = None,
        sort_field: str | None = None,
        sort_order: str | None = None,
        paced: bool = False,
    ) -> tuple[list[dict], str | None]:
        return [], None

    async def get_room(
        self, proposal_id: str, *, paced: bool = False
    ) -> list[dict[str, Any]]:
        return []

    async def list_invitations(
        self,
        job_posting_id: str | None = None,
        status: str = "pending",
        *,
        cursor: str | None = None,
        limit: int = 10,
    ) -> list[dict]:
        return []

    async def invitations_page(
        self,
        job_posting_id: str | None = None,
        status: str = "pending",
        *,
        cursor: str | None = None,
        limit: int = 10,
        paced: bool = False,
    ) -> dict:
        return {"items": [], "has_next": False, "cursor": None}

    async def dashboard(self) -> dict:
        return {}

    async def create_proposal_preview(self, **params: Any) -> dict:
        self.preview_calls.append(copy.deepcopy(params))
        preview_id = f"demo-preview-{len(self.preview_calls)}"
        return {
            "preview_id": preview_id,
            "connects_cost": 11,
            "connects_balance": 100,
            "can_apply": True,
            "status": "ready",
            "payment_options": ["by_milestone", "by_project"],
        }

    async def confirm_proposal(self, **params: Any) -> dict:
        self.confirm_calls.append(copy.deepcopy(params))
        return {"status": "ok", "proposal_id": "demo-proposal-1"}

    async def get_preview(self, preview_type: str, preview_id: str) -> dict:
        return {"preview_id": preview_id, "status": "ready"}


_RAG_LETTER = (
    "Hi, I can build this end to end. I work mainly in Python with FastAPI and "
    "Django on Linux and Docker, and I have shipped RAG systems over private "
    "document collections for support teams. I would start by indexing your PDFs "
    "and returning cited passages, then wire the chat API and a small evaluation "
    "set so answers stay grounded in your own documents. I work async, keep the "
    "first milestone small so you can test it early, and finish with handover "
    "notes for your team."
)

_BILLING_LETTER = (
    "Hi, I can fix this quickly. I work mainly in Python with Django, "
    "PostgreSQL and Docker, and I have integrated payment and billing APIs in "
    "production. I would add idempotency keys around the charge path, replay a "
    "duplicated webhook event as a regression test, and verify that retries "
    "create exactly one charge. I work async and can give you a short write-up "
    "with the fix and the tests, so your team can review it without guessing."
)


class DemoLlm:
    """LLM falso: devuelve una puntuación y una carta ya escritas."""

    def __init__(self) -> None:
        self.last_fallback_provider: str | None = None
        self.score_calls = 0
        self.draft_calls = 0
        self.answer_calls = 0
        self.research_calls = 0
        self.reply_calls = 0
        self.email_calls = 0
        self.followup_calls = 0

    def score(
        self,
        rubric_raw: dict,
        job: dict,
        *,
        source: str | None = None,
        lead_id: int | None = None,
    ) -> dict:
        self.score_calls += 1
        fixed = job.get("job_type") == "fixed"
        return {
            "criteria": {
                "autonomy": {
                    "points": 27 if fixed else 28,
                    "reason": (
                        "Clear deliverable and acceptance criteria; can be "
                        "delivered async and verified with tests."
                    ),
                },
                "fit": {
                    "points": 20,
                    "reason": (
                        "Python, Django/FastAPI and PostgreSQL are the owner's "
                        "main stack."
                    ),
                },
            },
            "bonus": {
                "recurring": {"points": 0, "reason": "One-off scope."},
                "spanish_speaking": {"points": 0, "reason": "English-only client."},
            },
            "estimated_hours": 12 if fixed else 14,
            "risks": "None beyond normal review; the scope is small and testable.",
            "autonomy_notes": "Async, no daily meetings, written acceptance criteria.",
            "discard_reason": None,
        }

    def draft(
        self,
        profile: str,
        job: dict,
        score_reasons: dict,
        *,
        source: str | None = None,
        lead_id: int | None = None,
    ) -> dict:
        self.draft_calls += 1
        text = f"{job.get('title') or ''} {job.get('description') or ''}".lower()
        if "stripe" in text or "billing" in text:
            letter = _BILLING_LETTER
            amount = 700
        else:
            letter = _RAG_LETTER
            amount = 55
        return {
            "cover_letter": letter,
            "answers": [
                {
                    "question": "What experience do you have with "
                    "retrieval-augmented generation?",
                    "answer": (
                        "I have built RAG pipelines in Python over private "
                        "document collections, including retrieval, citations and "
                        "small evaluation sets."
                    ),
                }
            ]
            if "retrieval" in text
            else [],
            "proposed_charged_amount": amount,
            "amount_reason": "Within the client's published range.",
            "estimated_duration": "less_than_1_month",
            "milestones": [
                {
                    "description": "Reproduce the bug and add the regression test",
                    "amount": 210,
                },
                {"description": "Ship the fix and the written handover", "amount": 490},
            ]
            if amount == 700
            else [],
        }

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
        self.email_calls += 1
        return {
            "subject": f"Question about {job.get('title') or 'your project'}",
            "body": (
                "Hi, I read your posting and can help. I work in Python and can "
                "start with a small, testable first step. Would you be open to a "
                "short call to confirm the scope?"
            ),
        }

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
        self.followup_calls += 1
        return {
            "subject": f"Following up on {job.get('title') or 'your project'}",
            "body": (
                "Hi again, I wanted to follow up on my earlier note. I can share "
                "a concrete plan and a small first milestone whenever it helps."
            ),
        }

    def draft_reply(
        self,
        profile: str,
        job: dict,
        client_message: str,
        *,
        source: str | None = None,
        lead_id: int | None = None,
    ) -> dict:
        self.reply_calls += 1
        return {
            "reply": (
                "Thanks for the update. That works for me. I can start with the "
                "first milestone and share progress as I go."
            )
        }

    def answer(
        self,
        payload: dict,
        *,
        source: str | None = None,
        lead_id: int | None = None,
    ) -> dict:
        self.answer_calls += 1
        return {
            "answer": (
                "Yes, that fits the scope. I would keep the first step small, "
                "confirm the acceptance criteria, and then deliver the rest."
            ),
            "research_queries": [],
        }

    def research(self, query: str) -> dict:
        self.research_calls += 1
        return {
            "findings": (
                f"Public information about {query} is consistent with the job "
                "description and does not change the proposal."
            ),
            "sources": ["https://example.com/demo-source"],
        }


class DemoSMTP:
    """Marcador de SMTP: el demo nunca envía correo."""

    def __call__(self, *args: Any, **kwargs: Any):
        raise DemoError("El modo demo no envía correo.")


def assert_demo_fakes(service: RoninService) -> None:
    if not isinstance(service.upwork, DemoUpwork):
        raise DemoError("El modo demo exige un cliente de Upwork falso.")
    if not isinstance(service.llm, DemoLlm):
        raise DemoError("El modo demo exige un LLM falso.")
    if not isinstance(service.smtp_factory, DemoSMTP):
        raise DemoError("El modo demo exige un SMTP falso.")
    if not isinstance(service.http, DemoHttp):
        raise DemoError("El modo demo exige un HTTP falso.")
    if service.sources:
        raise DemoError("El modo demo no configura fuentes externas.")


def create_demo_service(
    settings: Settings,
    *,
    notifier: Notifier | None = None,
    fresh: bool = True,
) -> RoninService:
    if fresh:
        _reset_demo_db(settings)
    if not settings.data_key_path.exists():
        Crypto.create_key(settings.data_key_path)
    db = Database(settings.db_path)
    service = RoninService(
        settings=settings,
        db=db,
        rubric=Rubric.load(settings.config_dir / "rubric.yaml"),
        upwork=DemoUpwork(),
        llm=DemoLlm(),
        notifier=notifier or NullNotifier(),
        crypto=Crypto(settings.data_key_path),
        http=DemoHttp(),
        smtp_factory=DemoSMTP(),
    )
    service.sources = {}
    assert_demo_fakes(service)
    return service


def reset_demo_leads(service: RoninService) -> None:
    if not service.settings.demo:
        raise DemoError("Solo se reinician leads en una base de demo.")
    placeholders = ",".join("?" for _ in DEMO_JOB_IDS)
    rows = service.db.connection.execute(
        f"SELECT id FROM leads WHERE source='upwork' AND job_id IN ({placeholders})",
        DEMO_JOB_IDS,
    ).fetchall()
    lead_ids = [int(row["id"]) for row in rows]
    if not lead_ids:
        return
    marks = ",".join("?" for _ in lead_ids)
    for table in ("lead_messages", "lead_threads", "rejected_drafts"):
        service.db.connection.execute(
            f"DELETE FROM {table} WHERE lead_id IN ({marks})", lead_ids
        )
    service.db.connection.execute(
        f"DELETE FROM audit WHERE lead_id IN ({marks})", lead_ids
    )
    service.db.connection.execute(f"DELETE FROM leads WHERE id IN ({marks})", lead_ids)
    service.db.connection.commit()


async def push_demo_jobs(service: RoninService) -> list[Lead]:
    reset_demo_leads(service)
    jobs = await service.upwork.search_jobs({})
    leads: list[Lead] = []
    for job in jobs:
        leads.append(await service.ingest_job(job, source="upwork", search_name="demo"))
    return leads


def make_demo_handler(settings: Settings, service: RoninService, notifier: Notifier):
    from .telegram_bot import _is_owner

    async def on_demo(update, context) -> None:
        if not _is_owner(update, settings):
            return
        await notifier.send(
            tr(
                settings,
                "Modo demo: generando trabajos sintéticos…",
                "Demo mode: generating synthetic jobs…",
            )
        )
        try:
            leads = await push_demo_jobs(service)
        except Exception as exc:  # noqa: BLE001
            await notifier.send(
                tr(
                    settings,
                    f"No pude generar el demo: {type(exc).__name__}.",
                    f"Could not generate the demo: {type(exc).__name__}.",
                )
            )
            return
        await notifier.send(
            tr(
                settings,
                f"Modo demo: {len(leads)} tarjeta(s) listas.",
                f"Demo mode: {len(leads)} card(s) ready.",
            )
        )

    return on_demo


def build_demo_application(settings: Settings, service: RoninService):
    from telegram.ext import CommandHandler

    from .telegram_bot import build_application

    application = build_application(settings, service, scheduling=False)
    notifier = application.bot_data["notifier"]
    application.add_handler(
        CommandHandler("demo", make_demo_handler(settings, service, notifier))
    )
    return application


def run_demo(config_dir: Path | None = None, data_dir: Path | None = None) -> None:
    config = Path(config_dir).expanduser() if config_dir else DEMO_CONFIG_DIR
    data = Path(data_dir).expanduser() if data_dir else DEMO_DATA_DIR
    try:
        settings = build_demo_settings(config, data)
    except DemoError as exc:
        raise SystemExit(str(exc)) from exc
    configure_logging(settings.data_dir, settings.timezone)
    service = create_demo_service(settings)
    application = build_demo_application(settings, service)
    application.run_polling()


__all__ = [
    "DemoError",
    "DemoHttp",
    "DemoLlm",
    "DemoSMTP",
    "DemoUpwork",
    "assert_demo_fakes",
    "build_demo_settings",
    "create_demo_service",
    "guard_demo_dirs",
    "make_demo_handler",
    "prepare_demo_dirs",
    "push_demo_jobs",
    "reset_demo_leads",
    "run_demo",
    "synthetic_jobs",
]
