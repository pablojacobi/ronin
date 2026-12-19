"""Pipeline de búsqueda, puntuación, borradores y flujo de aprobación."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import inspect
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from . import emailer
from .config import (
    SMART_SEARCH_KEYS,
    Rubric,
    Settings,
    load_portfolio,
    load_profile,
    load_search_defaults,
    load_searches,
    load_sources,
)
from .contacts import find_application_email
from .crypto import Crypto
from .db import Database
from .freelancer import (
    FreelancerAmbiguousError,
    FreelancerApiError,
    FreelancerAuthError,
    FreelancerClient,
    FreelancerError,
    bid_amount,
    bid_description,
    bid_period_days,
    fetch_freelancer,
)
from .http import Http, HttpError
from .i18n import tr
from .jobs import proposal_lower_bound
from .llm import LlmClient, LlmError
from .models import (
    HIRED_OUTCOMES,
    INTERVIEW_OUTCOMES,
    OUTCOMES,
    REPLIED_OUTCOMES,
    Lead,
    StateError,
    outcome_rank,
    utcnow,
)
from .notifier import Notifier
from .pricing import decide_amount
from .rubric import (
    REPUTATION_LANE,
    DraftContactError,
    DraftLengthError,
    RubricError,
    find_contact,
    fixed_rate_reason,
    hard_filter_hits,
    normalize_job,
    parse_score,
    reputation_eligibility,
    validate_draft,
    validate_email_draft,
)
from .sources import (
    fetch_himalayas,
    fetch_hn,
    fetch_jobicy,
    fetch_pythonorg,
    fetch_workingnomads,
    fetch_wwr,
    prefilter_hn,
)
from .terms import (
    PAYMENT_MODES,
    TermsError,
    propose_milestones,
    rescale_milestones,
    validate_milestones,
)
from .upwork.client import (
    LocalRateLimit,
    OrgUidError,
    ProposalRequirementError,
    UpworkAuthError,
    UpworkClient,
    UpworkError,
    UpworkRateLimit,
    is_job_closed_or_private,
)
from .upwork_terms import format_ask_user

logger = logging.getLogger(__name__)


def _lead_kwargs(func: Any, lead: Lead) -> dict[str, Any]:
    try:
        params = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return {}
    has_kwargs = any(
        item.kind == inspect.Parameter.VAR_KEYWORD for item in params.values()
    )
    if "source" not in params and not has_kwargs:
        return {}
    values: dict[str, Any] = {"source": lead.source}
    if "lead_id" in params or has_kwargs:
        values["lead_id"] = lead.id
    return values


PRE_EXECUTION_REJECTION_CODES: frozenset[str] = frozenset()

EXTERNAL_SOURCES = frozenset(
    {"hn", "wwr", "himalayas", "jobicy", "pythonorg", "workingnomads"}
)
CARD_ONLY_SOURCES = frozenset({"himalayas", "jobicy", "workingnomads"})
SOURCE_LABELS = {
    "hn": "Hacker News",
    "wwr": "We Work Remotely",
    "himalayas": "Himalayas",
    "jobicy": "Jobicy",
    "pythonorg": "python.org Jobs",
    "workingnomads": "Working Nomads",
    "freelancer": "Freelancer.com",
}
SOURCE_ATTRIBUTION = {
    "himalayas": "Fuente: Himalayas (himalayas.app)",
    "jobicy": "Fuente: Jobicy (jobicy.com)",
    "workingnomads": "Fuente: Working Nomads (workingnomads.com)",
}
RESEARCH_MAX_CHARS = 2000
UPWORK_HOST = "upwork.com"
INVITATIONS_PAGE_LIMIT = 10
INVITATIONS_MAX_PAGES = 5
SEARCH_PAGE_LIMIT = 10
SEARCH_MAX_PAGES = 3
SEARCH_META_KEYS = frozenset({"name", "action", "mode", "days_posted", "pages", "lane"})
REPUTATION_CLOSED_KV = "reputation_lane_closed_notified"
INVITED_REFUSAL = "Responde la invitación en Upwork"
CARD_REDELIVERY_WINDOW = timedelta(hours=72)
CARD_REDELIVERY_GRACE = timedelta(minutes=30)
INVITATION_UPGRADE_STATUSES = frozenset(
    {"new", "scored", "carded", "digest", "error", "preview_ready"}
)
INVITATION_ACTIVE_STATUSES = frozenset({"sending", "sent", "send_unknown", "failed"})


def _email_domain(address: str) -> str:
    return address.rsplit("@", 1)[-1].lower() if "@" in address else "desconocido"


def _format_amount(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return str(value)
    number = float(value)
    if number.is_integer():
        return f"{int(number)}"
    return f"{number:.2f}"


class AlreadyApplied(RuntimeError):
    pass


class LimitRefused(RuntimeError):
    pass


class ServiceError(RuntimeError):
    pass


class SearchBusy(ServiceError):
    """Otra búsqueda guardada ya está en curso."""


class AlreadySent(ServiceError):
    pass


DiscardOutcome = Literal["discarded", "already_discarded", "protected"]


@dataclass(frozen=True)
class DiscardResult:
    lead: Lead
    outcome: DiscardOutcome


_PREVIEW_EXPIRED = "La vista previa de Upwork caducó; pulsa Preparar envío de nuevo."

_CLIENT_REPLY_MAX_AGE_DAYS = 30
_CLIENT_REPLIES_LAST_POLL = "client_replies_last_poll"
_CLIENT_REPLY_SEEN_LIMIT = 50


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _meta_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return _as_utc(parsed)


def _preview_is_expired(preview: dict | None, now: datetime) -> bool:
    if not isinstance(preview, dict):
        return False
    raw = preview.get("expires_at")
    if not isinstance(raw, str) or not raw.strip():
        return False
    text = raw.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        expires = datetime.fromisoformat(text)
    except ValueError:
        return False
    return _as_utc(expires) <= _as_utc(now)


def _upwork_preview_gone(exc: UpworkError) -> bool:
    text = f"{exc.code or ''} {exc}".lower().replace("_", " ")
    return "expired" in text or "not found" in text


_JOB_UNAVAILABLE = (
    "Upwork dice que el job ya no está disponible; "
    "no se envió nada ni se gastaron Connects."
)

_JOB_CLOSED_REASON = "cerrado o privado por el cliente"
_JOB_CLOSED = "Ese job ya está cerrado o privado por el cliente; no postulo."
_LINK_REMOVED_WARNING = (
    "Se quitó un enlace no permitido; revisa el texto antes de enviar"
)


def _job_no_longer_available(exc: UpworkError) -> bool:
    text = f"{exc.code or ''} {exc}".lower().replace("_", " ")
    return "no longer available" in text


@dataclass
class SearchStats:
    """Conteos de una búsqueda, sin títulos ni texto de jobs."""

    label: str = ""
    found: int = 0
    prefiltered: int = 0
    saturated: int = 0
    seen: int = 0
    filtered: int = 0
    filter_rules: dict[str, int] = field(default_factory=dict)
    score_discarded: int = 0
    stored: int = 0
    digest: int = 0
    carded: int = 0
    lane_cards: int = 0
    errors: int = 0
    pending: int = 0

    def note_filter(self, hits: list[tuple[str, str]]) -> None:
        self.filtered += 1
        for rule, _ in hits:
            self.filter_rules[rule] = self.filter_rules.get(rule, 0) + 1


def render_search_stats(stats: SearchStats) -> str:
    line = f"Búsqueda «{stats.label}»: {stats.found} ofertas"
    if stats.prefiltered:
        line += f" · {stats.prefiltered} descartadas por prefiltro"
    line += f" · {stats.seen} ya vistas"
    if stats.saturated:
        line += f" · {stats.saturated} descartadas por saturación"
    line += f" · {stats.filtered} descartadas por filtros"
    if stats.filter_rules:
        detail = ", ".join(
            f"{rule}: {count}" for rule, count in stats.filter_rules.items()
        )
        line += f" ({detail})"
    line += (
        f" · {stats.score_discarded} descartada al puntuar"
        f" · {stats.stored} bajo 50"
        f" · {stats.digest} al resumen diario"
        f" · {stats.carded} tarjetas"
    )
    if stats.lane_cards:
        line += f" · {stats.lane_cards} carril reputación"
    line += f" · {stats.errors} con error"
    if stats.pending:
        noun = "pendiente" if stats.pending == 1 else "pendientes"
        line += f" · {stats.pending} {noun} para la próxima"
    line += "."
    return line


def search_worth_telling(stats: list[SearchStats]) -> bool:
    """True si salió una tarjeta. Un escaneo sin pega buena no se avisa."""
    return any(item.carded for item in stats)


def _counts_toward_cap(lead: Lead) -> bool:
    """True si quedó un puntaje y el lead no terminó en error."""
    return lead.score is not None and lead.status != "error"


def _unseen_jobs(db: Database, source: str, jobs: list[dict]) -> int:
    pending = 0
    for raw in jobs:
        job_id = str(raw.get("id") or "")
        existing = db.find_lead(source, job_id) if job_id else None
        if existing is None or existing.status == "new":
            pending += 1
    return pending


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def json_safe(value: Any) -> Any:
    """Copia serializable a JSON: fechas ISO 8601 y el resto como texto."""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _job_id_from_proposal(item: dict) -> str | None:
    for key in ("job_id", "jobId", "job_reference"):
        value = item.get(key)
        if value:
            return str(value)
    for key in (
        "jobPosting",
        "job",
        "job_posting",
        "marketplaceJobPosting",
        "marketplace_job_posting",
    ):
        nested = item.get(key)
        if isinstance(nested, dict):
            value = nested.get("id") or nested.get("job_id")
            if value:
                return str(value)
    return None


def _proposal_status(item: dict) -> str:
    raw = item.get("status")
    if isinstance(raw, dict):
        raw = raw.get("status")
    return str(raw).strip() if raw else ""


def _proposal_status_label(item: dict) -> str:
    raw = item.get("status")
    if isinstance(raw, dict):
        raw = raw.get("status_label") or raw.get("statusLabel")
    return str(raw).strip() if raw else ""


def _proposal_viewed(item: dict) -> bool:
    return item.get("viewedByClient") is True


def _job_id_from_invitation(item: dict) -> str | None:
    return _job_id_from_proposal(item)


def _invitation_uid(item: dict) -> str | None:
    value = item.get("id") or item.get("invitation_uid")
    return str(value) if value else None


_OUTCOME_ALIASES = {
    "none": "none",
    "nada": "none",
    "viewed": "viewed",
    "visto": "viewed",
    "vista": "viewed",
    "replied": "replied",
    "respondio": "replied",
    "respondió": "replied",
    "interview": "interview",
    "entrevista": "interview",
    "offer": "offer",
    "oferta": "offer",
    "hired": "hired",
    "contratado": "hired",
    "contratada": "hired",
    "declined": "declined",
    "rechazado": "declined",
    "rechazada": "declined",
    "no_response": "no_response",
    "sin_respuesta": "no_response",
}

_UPWORK_OUTCOMES = {
    "Accepted": None,
    "Activated": None,
    "Pending": None,
    "Offered": "offer",
    "Hired": "hired",
    "Declined": "declined",
    "Withdrawn": "declined",
    "Archived": "no_response",
}

_UPWORK_STATUS_OUTCOMES = {
    status.casefold(): outcome for status, outcome in _UPWORK_OUTCOMES.items()
}

_UNKNOWN_STATUS = object()

_PROPOSAL_PAGE_LIMIT = 10
_PROPOSAL_PAGE_CAP = 5
_PROPOSAL_GUARD_LIMIT = 25
_PROPOSAL_GUARD_CAP = 4


def normalize_outcome(value: str) -> str | None:
    key = "_".join(value.strip().casefold().split())
    return _OUTCOME_ALIASES.get(key)


def _pct(part: int, total: int) -> str:
    return f"{round(part * 100 / total)}%" if total else "0%"


def _score_band(score: int | None, *, language: str = "es") -> str:
    en = language == "en"
    if score is None:
        return "no score" if en else "sin puntaje"
    if score >= 75:
        return "75+"
    if score >= 60:
        return "60-74"
    if score >= 50:
        return "50-59"
    return "under 50" if en else "menos de 50"


def _price_band(amount: float | None, *, language: str = "es") -> str:
    en = language == "en"
    if amount is None:
        return "no amount" if en else "sin monto"
    if amount < 500:
        return "under 500" if en else "menos de 500"
    if amount < 1000:
        return "500-999"
    return "1000+"


def _job_type_label(lead: Lead, *, language: str = "es") -> str:
    job = lead.meta.get("job") or {}
    value = lead.meta.get("job_kind") or (
        job.get("job_type") if isinstance(job, dict) else None
    )
    if language == "en":
        return {"fixed": "fixed", "hourly": "hourly"}.get(str(value), "other")
    return {"fixed": "fijo", "hourly": "por hora"}.get(str(value), "otro")


def _group_key(lead: Lead, by: str, *, language: str = "es") -> str:
    en = language == "en"
    if by == "source":
        return lead.source or ("(no source)" if en else "(sin fuente)")
    if by == "search":
        missing = "(no search)" if en else "(sin búsqueda)"
        return str(lead.meta.get("search_name") or missing)
    if by == "score":
        return _score_band(lead.score, language=language)
    return (
        f"{_job_type_label(lead, language=language)}, "
        f"{_price_band(lead.charged_amount, language=language)}"
    )


def _competition_band(tier: object) -> str:
    low = proposal_lower_bound(tier)
    if low is None:
        return "?"
    if low < 10:
        return "<10"
    return "10–19" if low < 20 else "20+"


def _upwork_funnel(leads: list[Lead], en: bool) -> list[str]:
    upwork = [lead for lead in leads if lead.source == "upwork"]
    if not upwork:
        return []
    lines = [
        "",
        "Upwork · views / known" if en else "Upwork · vistas / dato disponible",
    ]
    for key, title in [
        ("competition_band", "Proposals" if en else "Competencia"),
        ("hours_band", "Est. hours" if en else "Horas estimadas"),
    ]:
        groups: dict[str, list[Lead]] = {}
        for lead in upwork:
            groups.setdefault(lead.meta.get(key) or "?", []).append(lead)
        for label, group in sorted(groups.items()):
            views = [
                True if lead.outcome == "viewed" else lead.meta.get("viewed_by_client")
                for lead in group
            ]
            opened = views.count(True)
            known = len(group) - views.count(None)
            interviews = sum(x.outcome in INTERVIEW_OUTCOMES for x in group)
            hires = sum(x.outcome in HIRED_OUTCOMES for x in group)
            cost = sum(x.connects_cost or 0 for x in group)
            line = f"- {title} {label} · {len(group)} " + ("sent" if en else "envíos")
            line += f" · {opened}/{known}" if known else " · —"
            line += f" · {interviews} " + ("interviews" if en else "entrevistas")
            line += f" · {hires} " + ("hires" if en else "contratos")
            lines.append(f"{line} · {cost} Connects")
    return lines


def render_report(
    db: Database,
    *,
    days: int = 28,
    now: datetime | None = None,
    language: str = "es",
) -> str:
    now = now or utcnow()
    en = language == "en"
    start = now - timedelta(days=days)
    leads = db.sent_leads_between(start, now)
    total = len(leads)
    if not total:
        return (
            f"Results ({days} days): no sends in the period."
            if en
            else f"Resultados ({days} días): sin envíos en el período."
        )
    replies = sum(1 for lead in leads if lead.outcome in REPLIED_OUTCOMES)
    interviews = sum(1 for lead in leads if lead.outcome in INTERVIEW_OUTCOMES)
    hires = sum(1 for lead in leads if lead.outcome in HIRED_OUTCOMES)
    if en:
        lines = [
            f"Results ({days} days): {total} sent, "
            f"{replies} replies ({_pct(replies, total)}), "
            f"{interviews} interviews ({_pct(interviews, total)}), "
            f"{hires} hired ({_pct(hires, total)})."
        ]
        titles = (
            ("By source", "source"),
            ("By search", "search"),
            ("By score", "score"),
            ("By type and price", "type"),
        )
    else:
        lines = [
            f"Resultados ({days} días): {total} enviadas, "
            f"{replies} respuestas ({_pct(replies, total)}), "
            f"{interviews} entrevistas ({_pct(interviews, total)}), "
            f"{hires} contratados ({_pct(hires, total)})."
        ]
        titles = (
            ("Por fuente", "source"),
            ("Por búsqueda", "search"),
            ("Por puntaje", "score"),
            ("Por tipo y precio", "type"),
        )
    for title, by in titles:
        buckets: dict[str, list[Lead]] = {}
        for lead in leads:
            buckets.setdefault(_group_key(lead, by, language=language), []).append(lead)
        if not buckets:
            continue
        lines.append("")
        lines.append(f"{title}:")
        for name in sorted(buckets):
            items = buckets[name]
            count = len(items)
            rep = sum(1 for item in items if item.outcome in REPLIED_OUTCOMES)
            ent = sum(1 for item in items if item.outcome in INTERVIEW_OUTCOMES)
            hire = sum(1 for item in items if item.outcome in HIRED_OUTCOMES)
            if en:
                lines.append(
                    f"- {name}: {count} sent, replies {rep} "
                    f"({_pct(rep, count)}), interviews {ent} ({_pct(ent, count)}), "
                    f"hired {hire} ({_pct(hire, count)})"
                )
            else:
                lines.append(
                    f"- {name}: {count} enviadas, respuestas {rep} "
                    f"({_pct(rep, count)}), entrevistas {ent} ({_pct(ent, count)}), "
                    f"contratados {hire} ({_pct(hire, count)})"
                )
    lines.extend(_upwork_funnel(leads, en))
    return "\n".join(lines)


def _find_key(data: Any, key: str) -> Any:
    stack = [data]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            if key in item:
                return item[key]
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return None


def extract_upwork_job_id(url: str) -> str | None:
    match = re.search(r"(~[0-9A-Za-z]+|\b\d{8,}\b)", url)
    return match.group(1) if match else None


class RoninService:
    def __init__(
        self,
        *,
        settings: Settings,
        db: Database,
        rubric: Rubric,
        upwork: UpworkClient,
        llm: LlmClient,
        notifier: Notifier,
        crypto: Crypto | None = None,
        clock=utcnow,
        http: Http | None = None,
        smtp_factory=None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.rubric = rubric
        self.upwork = upwork
        self.llm = llm
        self.notifier = notifier
        self.crypto = crypto or Crypto(settings.data_key_path)
        self.clock = clock
        self.http = http or Http()
        self.smtp_factory = smtp_factory
        self._prepare_lock = asyncio.Lock()
        self._search_lock = asyncio.Lock()
        self.search_defaults = load_search_defaults(
            settings.config_dir / "searches.yaml"
        )
        self.searches = load_searches(settings.config_dir / "searches.yaml")
        self.sources = load_sources(settings.config_dir / "searches.yaml")
        self.last_search_summary: str | None = None
        self.search_worth_telling = False
        self.portfolio = load_portfolio(settings.config_dir / "portfolio.yaml")
        self.profile = ""
        if settings.profile_path.exists():
            self.profile = load_profile(settings.profile_path)

    def _t(self, es: str, en: str, **values: object) -> str:
        return tr(self.settings, es, en, **values)

    # ------------------------------------------------------------------
    # Ingreso y puntuación
    # ------------------------------------------------------------------
    async def ingest_job(
        self,
        raw: dict,
        *,
        source: str = "upwork",
        apply_filters: bool = True,
        payment_verified: bool = False,
        stats: SearchStats | None = None,
        max_age_hours: float | None = None,
        invitation_uid: str | None = None,
        invited: bool = False,
        search_name: str | None = None,
    ) -> Lead:
        job = normalize_job(raw)
        if not job["job_id"]:
            raise ServiceError(self._t("el job no tiene id", "the job has no id"))
        existing = self.db.find_lead(source, job["job_id"])
        if existing is not None and existing.status not in {"new", "error"}:
            return existing
        if existing is None:
            lead = Lead(
                id=None,
                source=source,
                job_id=job["job_id"],
                title=job["title"],
                url=None if source == "pasted" else job.get("url"),
                connects_cost=job.get("connects_cost"),
            )
            self.db.add_lead(lead)
        else:
            lead = existing
            lead.title = job["title"]
            lead.url = None if source == "pasted" else job.get("url")
            lead.connects_cost = job.get("connects_cost")
            if lead.status == "error":
                lead.last_error = None
        now = self.clock()
        description = job.get("description") or ""
        self.db.store_raw(lead.id, self.crypto.encrypt(description), now)
        found_email = find_application_email(description)
        if found_email:
            lead.contact_email = found_email.lower()
        lead.meta = {"job": self._meta_job(job), "payment_verified": payment_verified}
        if invited:
            lead.meta["invited"] = True
        if invitation_uid:
            lead.meta["invitation_uid"] = invitation_uid
        if search_name:
            lead.meta["search_name"] = str(search_name)
        self.db.update_lead(lead)

        if apply_filters:
            hits = hard_filter_hits(
                job, self.rubric, now=now, max_age_hours=max_age_hours
            )
            if invited:
                hits = [hit for hit in hits if hit[0] == "no se puede postular"]
            if hits:
                reasons = [reason for _, reason in hits]
                lead.decision = "discard"
                lead.discard_reason = "; ".join(reasons)
                if stats is not None:
                    stats.note_filter(hits)
                logger.info(
                    "descartado por filtros lead=%s job=%s motivo=%s",
                    lead.id,
                    lead.job_id,
                    lead.discard_reason,
                )
                self.db.set_status(lead, "discarded")
                return lead

        try:
            scored = await self._score(job, lead)
        except LlmError as exc:
            message = f"LLM score: {exc}"
            if self.settings.llm_fallback:
                lead.last_error = message
                self.db.update_lead(lead)
                await self.notify_score_unavailable_once()
                return lead
            self._mark_error(lead, message)
            if stats is not None:
                stats.errors += 1
            await self.notifier.send(
                f"Error al puntuar «{lead.title}»: {exc}. Queda en error."
            )
            return lead
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "error inesperado al puntuar lead=%s job=%s",
                lead.id,
                lead.job_id,
            )
            self._mark_error(lead, f"Error inesperado al puntuar: {type(exc).__name__}")
            if stats is not None:
                stats.errors += 1
            await self.notifier.send(
                f"Error inesperado al puntuar: {type(exc).__name__}. Queda en error."
            )
            return lead

        if invited:
            scored = {**scored, "discard_reason": None, "decision": "card"}

        if scored["discard_reason"]:
            self.db.set_kv("score_unavailable_notified", "0")
            lead.score = scored["score"]
            lead.decision = "discard"
            lead.discard_reason = scored["discard_reason"]
            if stats is not None:
                stats.score_discarded += 1
            logger.info(
                "puntaje lead=%s job=%s score=%s decision=discard motivo=puntaje",
                lead.id,
                lead.job_id,
                lead.score,
            )
            lead.meta.update(
                {
                    "breakdown": scored["breakdown"],
                    "bonus": scored["bonus"],
                    "risks": scored["risks"],
                    "autonomy_notes": scored["autonomy_notes"],
                }
            )
            self.db.set_status(lead, "discarded")
            return lead

        fixed_reason = (
            None
            if invited
            else fixed_rate_reason(job, scored["estimated_hours"], self.rubric)
        )
        if fixed_reason:
            self.db.set_kv("score_unavailable_notified", "0")
            lead.score = scored["score"]
            lead.decision = "discard"
            lead.discard_reason = fixed_reason
            lead.meta.update(
                {
                    "breakdown": scored["breakdown"],
                    "bonus": scored["bonus"],
                    "risks": scored["risks"],
                    "autonomy_notes": scored["autonomy_notes"],
                    "estimated_hours": scored["estimated_hours"],
                }
            )
            if stats is not None:
                stats.score_discarded += 1
            logger.info(
                "puntaje lead=%s job=%s score=%s decision=discard motivo=tarifa fija",
                lead.id,
                lead.job_id,
                lead.score,
            )
            self.db.set_status(lead, "discarded")
            return lead

        lead.score = scored["score"]
        if not invited and self._lane_config().get("enabled"):
            await self._notify_reputation_closed()
            eligible, _unmet = reputation_eligibility(
                job,
                scored,
                source=lead.source,
                payment_verified=bool(lead.meta.get("payment_verified")),
                reputation=self._lane_config(),
            )
            if eligible:
                lane_open, lane_reason, _state = self._lane_state(job)
                if lane_open and self._lane_cards_today() >= int(
                    self._lane_config().get("cards_per_day", 3)
                ):
                    lane_open = False
                    lane_reason = "cards_per_day"
                if lane_open:
                    scored["decision"] = REPUTATION_LANE
                else:
                    logger.info(
                        "carril reputación cerrado lead=%s motivo=%s",
                        lead.id,
                        lane_reason,
                    )
        lane = scored["decision"] == REPUTATION_LANE
        lead.decision = scored["decision"]
        self.db.set_kv("score_unavailable_notified", "0")
        logger.info(
            "puntaje lead=%s job=%s score=%s decision=%s",
            lead.id,
            lead.job_id,
            lead.score,
            lead.decision,
        )
        lead.meta.update(
            {
                "breakdown": scored["breakdown"],
                "bonus": scored["bonus"],
                "risks": scored["risks"],
                "autonomy_notes": scored["autonomy_notes"],
                "estimated_hours": scored["estimated_hours"],
            }
        )
        if lead.source == "upwork":
            lead.meta["competition_band"] = _competition_band(job.get("proposals_tier"))
            lead.meta["job_kind"] = job.get("job_type")
            hours = scored.get("estimated_hours")
            if type(hours) in (float, int) and hours > 0:
                lead.meta["hours_band"] = "≤5" if hours <= 5 else ">5"
        if lane:
            lead.meta["lane"] = REPUTATION_LANE
        self.db.update_lead(lead)
        if lead.status in {"new", "error"}:
            self.db.set_status(lead, "scored")

        if scored["decision"] in {"card", REPUTATION_LANE}:
            draft = await self._draft_with_retry(job, scored, lead, lane=lane)
            if draft is None:
                if stats is not None:
                    stats.errors += 1
                return lead
            lead.cover_letter = draft["cover_letter"]
            amount, reason, _small = self._decide_amount(
                job,
                scored,
                llm_amount=draft["charged_amount"],
                source=lead.source,
                lane=lane,
            )
            lead.charged_amount = amount
            lead.screening_answers = draft["answers"]
            if draft.get("subject"):
                lead.meta["email_subject"] = draft["subject"]
            if draft.get("link_warning"):
                lead.meta["email_link_warning"] = True
            else:
                lead.meta.pop("email_link_warning", None)
            lead.meta["amount_reason"] = reason
            lead.meta["estimated_duration"] = draft.get("estimated_duration")
            if lead.source == "freelancer":
                lead.meta["period_days"] = bid_period_days(
                    scored.get("estimated_hours"), job.get("bid_period")
                )
                lead.meta["bid_count"] = job.get("bid_count")
                lead.meta["currency"] = job.get("currency")
            if lead.source == "upwork" and job.get("job_type") == "fixed":
                proposed = draft.get("milestones") or []
                lead.milestones = (
                    rescale_milestones(proposed, lead.charged_amount)
                    if proposed
                    else propose_milestones(lead.charged_amount)
                )
            self.db.set_status(lead, "carded")
            if stats is not None:
                stats.carded += 1
                if lane:
                    stats.lane_cards += 1
            rep_auto_send = self._lane_config().get("auto_send") is True
            if (
                self.settings.is_live
                and not invited
                and self._auto_send_floor_failure(lead) is None
            ):
                if lane:
                    auto_ready = self._source_auto_send_allowed(lead) and rep_auto_send
                else:
                    auto_ready = self._is_priority(lead) and (
                        self._source_auto_send_allowed(lead)
                        or (self.settings.prepare_priority and lead.source == "upwork")
                    )
                if auto_ready:
                    auto_mode = None
                    if lead.source == "upwork" and job.get("job_type") == "fixed":
                        auto_mode = "by_milestone" if lead.milestones else "by_project"
                    try:
                        prepared = await self.prepare(
                            lead.id,
                            None,
                            payment_mode=auto_mode,
                            automatic=True,
                            auto_send=self.settings.auto_send,
                        )
                    except UpworkAuthError:
                        await self.notify_auth_once()
                    except LimitRefused as exc:
                        logger.info(
                            "envío automático omitido lead=%s motivo=%s",
                            lead.id,
                            exc,
                        )
                        fresh = self.db.get_lead(lead.id) or lead
                        if self.settings.auto_send:
                            await self.notifier.send(
                                f"No envié «{fresh.title}» sola: {exc}"
                            )
                        if fresh.status != "carded":
                            return fresh
                        lead = fresh
                    except (UpworkError, ServiceError) as exc:
                        logger.info(
                            "preparación automática omitida lead=%s tipo=%s",
                            lead.id,
                            type(exc).__name__,
                        )
                        fresh = self.db.get_lead(lead.id) or lead
                        if (
                            isinstance(exc, ServiceError)
                            and lead.source == "freelancer"
                            and self.settings.auto_send
                        ):
                            await self.notifier.send(
                                f"No envié «{fresh.title}» sola: {exc}"
                            )
                        if fresh.status != "carded":
                            return fresh
                        lead = fresh
                    else:
                        if prepared.status != "carded":
                            return prepared
                        lead = prepared
            try:
                await self._send_invite_or_card(lead, invited=invited)
            except Exception as exc:  # noqa: BLE001
                logger.exception("no se pudo entregar la tarjeta lead=%s", lead.id)
                try:
                    await self.notifier.send(
                        f"No pude entregar la tarjeta del lead {lead.id}: "
                        f"{type(exc).__name__}. "
                        "La reintento en la próxima búsqueda."
                    )
                except Exception:  # noqa: BLE001
                    pass

        elif scored["decision"] == "digest":
            self.db.set_status(lead, "digest")
            if stats is not None:
                stats.digest += 1
        elif stats is not None:
            stats.stored += 1
        return lead

    def _meta_job(self, job: dict) -> dict:
        published = job.get("published_at")
        return {
            "job_id": job["job_id"],
            "title": job.get("title"),
            "url": job.get("url"),
            "job_type": job.get("job_type"),
            "fixed_amount": job.get("fixed_amount"),
            "hourly_min": job.get("hourly_min"),
            "hourly_max": job.get("hourly_max"),
            "connects": job.get("connects_cost"),
            "client_record": job.get("client_record"),
            "client_country": job.get("client_country"),
            "screening_questions": job.get("screening_questions"),
            "skills": job.get("skills"),
            "published_at": published.isoformat() if published else None,
            "currency": job.get("currency"),
            "budget_min": job.get("budget_min"),
            "budget_max": job.get("budget_max"),
            "bid_count": job.get("bid_count"),
            "bid_period": job.get("bid_period"),
        }

    async def _score(self, job: dict, lead: Lead) -> dict:
        payload = json_safe({**job, "source": lead.source})
        args_hash = _sha(f"{lead.job_id}:score")
        try:
            data = await asyncio.to_thread(
                self.llm.score,
                self.rubric.raw,
                payload,
                **_lead_kwargs(self.llm.score, lead),
            )
        except LlmError:
            self.db.audit(
                tool="claude",
                action="score",
                args_hash=args_hash,
                outcome="error",
                lead_id=lead.id,
            )
            raise
        self.db.audit(
            tool="claude",
            action="score",
            args_hash=args_hash,
            outcome="ok",
            lead_id=lead.id,
        )
        return parse_score(
            data,
            self.rubric,
            job,
            source=lead.source,
            now=self.clock(),
            language=self.settings.ui_language,
        )

    def _lane_config(self) -> dict:
        return self.rubric.reputation

    def _lane_leads(self) -> list[Lead]:
        return [
            lead
            for lead in self.db.list_leads()
            if lead.meta.get("lane") == REPUTATION_LANE
        ]

    def _lane_hired_count(self) -> int:
        return sum(1 for lead in self._lane_leads() if lead.outcome == "hired")

    def _lane_cards_today(self) -> int:
        today = self._today()
        start = _as_utc(today.replace(hour=0, minute=0, second=0, microsecond=0))
        end = start + timedelta(days=1)
        count = 0
        for lead in self._lane_leads():
            if lead.decision != REPUTATION_LANE:
                continue
            when = _meta_time(lead.meta.get("lane_carded_at"))
            if when is None:
                continue
            if start <= when < end:
                count += 1
        return count

    def _lane_sent_between(self, start: datetime, end: datetime) -> list[Lead]:
        sent: list[Lead] = []
        for lead in self._lane_leads():
            if lead.status not in {"sent", "sending", "send_unknown"}:
                continue
            when = lead.sent_at or lead.updated_at
            if when is None:
                continue
            when = _as_utc(when)
            if start <= when < end:
                sent.append(lead)
        return sent

    def _lane_connects_between(self, start: datetime, end: datetime) -> int:
        return sum(
            int(lead.connects_cost or 0) for lead in self._lane_sent_between(start, end)
        )

    def _lane_week_bounds(self) -> tuple[datetime, datetime]:
        today = self._today()
        start = today.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(
            days=today.weekday()
        )
        return _as_utc(start), _as_utc(start + timedelta(days=7))

    def _lane_month_bounds(self) -> tuple[datetime, datetime]:
        today = self._today()
        start = today.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        return _as_utc(start), _as_utc(today)

    def _lane_reason_text(self, reason: str | None) -> str:
        labels = {
            "disabled": self._t("apagado", "disabled"),
            "until_hired": self._t("ya cumplió sus contrataciones", "hires reached"),
            "per_week": self._t("tope semanal alcanzado", "weekly cap reached"),
            "connects_per_month": self._t(
                "tope mensual de Connects alcanzado",
                "monthly Connects cap reached",
            ),
            "monthly_connects": self._t(
                "presupuesto global de Connects agotado",
                "global Connects budget exhausted",
            ),
        }
        return labels.get(reason or "", reason or self._t("cerrado", "closed"))

    def _lane_state(self, job: dict | None = None) -> tuple[bool, str | None, dict]:
        config = self._lane_config()
        hired = self._lane_hired_count()
        sent_week = len(self._lane_sent_between(*self._lane_week_bounds()))
        month_start, month_end = self._lane_month_bounds()
        lane_connects = self._lane_connects_between(month_start, month_end)
        state = {
            "enabled": bool(config.get("enabled")),
            "hired": hired,
            "sent_week": sent_week,
            "connects_month": lane_connects,
        }
        if not state["enabled"]:
            return False, "disabled", state
        if hired >= int(config.get("until_hired", 0)):
            return False, "until_hired", state
        if sent_week >= int(config.get("per_week", 0)):
            return False, "per_week", state
        cost = int((job or {}).get("connects_cost") or 0)
        if lane_connects + cost > int(config.get("connects_per_month", 0)):
            return False, "connects_per_month", state
        total_used = self.db.connects_used_between(month_start, month_end)
        if total_used + cost > int(self.rubric.limits.get("monthly_connects", 120)):
            return False, "monthly_connects", state
        return True, None, state

    def _check_lane_limits(self, lead: Lead) -> None:
        if lead.meta.get("lane") != REPUTATION_LANE:
            return
        state_open, reason, _ = self._lane_state({"connects_cost": lead.connects_cost})
        if state_open:
            return
        raise LimitRefused(
            self._t(
                "carril reputación cerrado: {reason}",
                "reputation lane closed: {reason}",
                reason=self._lane_reason_text(reason),
            )
        )

    async def _notify_reputation_closed(self) -> None:
        config = self._lane_config()
        if not config.get("enabled"):
            return
        hired = self._lane_hired_count()
        if hired < int(config.get("until_hired", 0)):
            return
        if self.db.get_kv(REPUTATION_CLOSED_KV) == "1":
            return
        self.db.set_kv(REPUTATION_CLOSED_KV, "1")
        await self.notifier.send(
            self._t(
                f"Carril reputación cerrado: {hired} contrataciones logradas.",
                f"Reputation lane closed: {hired} hires achieved.",
            )
        )

    def _record_draft_provider(self, lead: Lead) -> None:
        provider = getattr(self.llm, "last_fallback_provider", None)
        if provider:
            lead.meta["draft_fallback_provider"] = provider
        else:
            lead.meta.pop("draft_fallback_provider", None)

    def _decide_amount(
        self,
        job: dict,
        scored: dict,
        *,
        llm_amount: float | None = None,
        source: str | None = None,
        lane: bool = False,
    ) -> tuple[int, str, bool]:
        if source == "freelancer":
            return bid_amount(
                job,
                scored.get("estimated_hours"),
                self.rubric.pricing,
                rate_min=float(self.rubric.filters.get("hourly_rate_min", 25)),
                llm_amount=llm_amount,
            )
        return decide_amount(
            job,
            scored.get("estimated_hours"),
            self.rubric.pricing,
            rate_min=float(self.rubric.filters.get("hourly_rate_min", 25)),
            llm_amount=llm_amount,
            language=self.settings.ui_language,
            lane=lane,
        )

    def _mark_error(self, lead: Lead, message: str) -> None:
        lead.last_error = message
        if lead.status != "error":
            self.db.set_status(lead, "error")
        else:
            self.db.update_lead(lead)

    def _store_rejected_draft(
        self,
        lead: Lead,
        attempt: int,
        data: Any,
        *,
        kind: str,
        reason: str | None = None,
        fragment: str | None = None,
    ) -> None:
        if lead.id is None:
            return
        try:
            text = json.dumps(data, ensure_ascii=False, indent=2, default=str)
            blob = self.crypto.encrypt(text)
            self.db.store_rejected_draft(
                lead.id,
                attempt,
                kind,
                reason,
                fragment,
                blob,
                self.clock(),
            )
        except Exception:  # noqa: BLE001
            logger.exception(
                "no pude guardar el borrador rechazado lead=%s intento=%s",
                lead.id,
                attempt,
            )

    def _validate_draft_output(
        self, lead: Lead, attempt: int, data: Any, validate: Any
    ) -> dict:
        try:
            return validate()
        except DraftContactError as exc:
            self._store_rejected_draft(
                lead,
                attempt,
                data,
                kind=exc.kind or "contact",
                reason=str(exc),
                fragment=exc.fragment,
            )
            raise
        except RubricError as exc:
            self._store_rejected_draft(
                lead, attempt, data, kind="validation", reason=str(exc)
            )
            raise
        except Exception as exc:  # noqa: BLE001
            self._store_rejected_draft(
                lead,
                attempt,
                data,
                kind="unexpected",
                reason=str(exc) or type(exc).__name__,
            )
            raise

    async def _draft(
        self,
        job: dict,
        scored: dict,
        lead: Lead,
        *,
        attempt: int = 1,
        lane: bool = False,
    ) -> dict:
        if not self.profile:
            raise RubricError("falta el perfil del dueño")
        reasons = {k: v["reason"] for k, v in scored["breakdown"].items()}
        payload = json_safe(dict(job))
        if attempt > 1 and lead.source == "upwork":
            reasons["retry"] = "Máximo 85 palabras, sin datos de contacto."
        has_budget = (
            job.get("job_type") == "hourly" or job.get("fixed_amount") is not None
        )
        if has_budget:
            amount, reason, small = self._decide_amount(
                job, scored, source=lead.source, lane=lane
            )
            payload["pricing"] = {
                "amount": amount,
                "small_job": small,
                "reason": reason,
            }
        if lead.source in EXTERNAL_SOURCES and lead.contact_email:
            return await self._draft_email(payload, reasons, lead, attempt=attempt)
        args_hash = _sha(f"{lead.job_id}:draft")
        try:
            data = await asyncio.to_thread(
                self.llm.draft,
                self.profile,
                payload,
                reasons,
                **_lead_kwargs(self.llm.draft, lead),
            )
        except LlmError:
            self.db.audit(
                tool="claude",
                action="draft",
                args_hash=args_hash,
                outcome="error",
                lead_id=lead.id,
            )
            raise
        self.db.audit(
            tool="claude",
            action="draft",
            args_hash=args_hash,
            outcome="ok",
            lead_id=lead.id,
        )
        self._record_draft_provider(lead)
        return self._validate_draft_output(
            lead,
            attempt,
            data,
            lambda: validate_draft(
                data,
                self.settings.ai_line,
                job_type=job.get("job_type"),
                max_words=110 if lead.source == "upwork" else None,
            ),
        )

    def _owner_email(self) -> str | None:
        smtp = self.settings.load_smtp()
        return smtp.sender if smtp is not None else None

    async def _draft_email(
        self,
        payload: dict,
        reasons: dict[str, str],
        lead: Lead,
        *,
        attempt: int = 1,
    ) -> dict:
        args_hash = _sha(f"{lead.job_id}:draft_email")
        try:
            data = await asyncio.to_thread(
                self.llm.draft_email,
                self.profile,
                payload,
                reasons,
                allowed_links=self.settings.email_allowed_links,
                **_lead_kwargs(self.llm.draft_email, lead),
            )
        except LlmError:
            self.db.audit(
                tool="claude",
                action="draft_email",
                args_hash=args_hash,
                outcome="error",
                lead_id=lead.id,
            )
            raise
        self.db.audit(
            tool="claude",
            action="draft_email",
            args_hash=args_hash,
            outcome="ok",
            lead_id=lead.id,
        )
        self._record_draft_provider(lead)

        def build() -> dict:
            validated = validate_email_draft(
                data,
                self.settings.ai_line,
                allowed_links=self.settings.email_allowed_links,
                owner_email=self._owner_email(),
            )
            return {
                "cover_letter": validated["body"],
                "subject": validated["subject"],
                "answers": [],
                "charged_amount": None,
                "amount_reason": "",
                "estimated_duration": None,
                "link_warning": validated["removed_links"],
            }

        return self._validate_draft_output(lead, attempt, data, build)

    async def _draft_with_retry(
        self, job: dict, scored: dict, lead: Lead, *, lane: bool = False
    ) -> dict | None:
        try:
            return await self._draft(job, scored, lead, attempt=1, lane=lane)
        except (DraftContactError, DraftLengthError):
            pass
        except (LlmError, RubricError) as exc:
            await self._draft_failed(lead, exc)
            return None
        except Exception as exc:  # noqa: BLE001
            await self._draft_unexpected(lead, exc)
            return None
        try:
            return await self._draft(job, scored, lead, attempt=2, lane=lane)
        except DraftContactError as exc:
            self._mark_error(lead, f"LLM draft: {exc}")
            await self.notifier.send(
                f"El borrador de «{lead.title}» insistió en incluir contacto "
                f"externo ({exc}). Queda en error."
            )
            return None
        except (LlmError, RubricError) as exc:
            await self._draft_failed(lead, exc)
            return None
        except Exception as exc:  # noqa: BLE001
            await self._draft_unexpected(lead, exc)
            return None

    async def _draft_unexpected(self, lead: Lead, exc: Exception) -> None:
        logger.exception(
            "error inesperado al redactar lead=%s job=%s",
            lead.id,
            lead.job_id,
        )
        self._mark_error(lead, f"Error inesperado al redactar: {type(exc).__name__}")
        await self.notifier.send(
            f"Error inesperado al redactar el borrador: {type(exc).__name__}. "
            "Queda en error."
        )

    async def _draft_failed(self, lead: Lead, exc: Exception) -> None:
        self._mark_error(lead, f"LLM draft: {exc}")
        await self.notifier.send(
            f"Error al redactar «{lead.title}»: {exc}. Queda en error."
        )

    # ------------------------------------------------------------------
    # Tarjetas y estados
    # ------------------------------------------------------------------
    async def _notify_for_lead(
        self,
        lead: Lead,
        text: str,
        buttons: list[list[tuple[str, str]]] | None = None,
    ) -> None:
        message_id = await self.notifier.send(text, buttons=buttons)
        if message_id is not None and lead.id is not None:
            self.db.record_message(int(message_id), lead.id, self.clock())

    def _invite_buttons(self, lead: Lead) -> list[list[tuple[str, str]]]:
        return [
            [
                (self._t("Editar", "Edit"), f"edit:{lead.id}"),
                (self._t("Descartar", "Discard"), f"discard:{lead.id}"),
            ]
        ]

    def _card_payload(self, lead: Lead) -> tuple[str, list[list[tuple[str, str]]]]:
        if lead.meta.get("invited"):
            return self.render_card(lead), self._invite_buttons(lead)
        buttons = [
            [
                (self._t("Preparar envío", "Prepare proposal"), f"prepare:{lead.id}"),
                (self._t("Editar", "Edit"), f"edit:{lead.id}"),
                (self._t("Descartar", "Discard"), f"discard:{lead.id}"),
            ]
        ]
        if lead.source == "upwork" and self.portfolio:
            selected = self.portfolio.get(lead.meta.get("portfolio_id"))
            label = selected or self._t("Elegir muestra", "Choose sample")
            buttons.append([(f"📎 {label}", f"portfolio:{lead.id}")])
        return self.render_card(lead), buttons

    async def choose_portfolio(self, lead_id: int, uid: str | None) -> None:
        async with self._prepare_lock:
            lead = self.db.get_lead(lead_id)
            if (
                not lead
                or lead.source != "upwork"
                or not self.portfolio
                or lead.meta.get("invited")
                or lead.status != "carded"
            ):
                raise ServiceError(self._t("Tarjeta no disponible", "Card unavailable"))
            if uid is None:
                rows = [
                    [(name, f"portfolio:{lead.id}:{key}")]
                    for key, name in self.portfolio.items()
                ]
                rows.append(
                    [(self._t("Sin muestra", "No sample"), f"portfolio:{lead.id}:none")]
                )
                await self._notify_for_lead(
                    lead,
                    self._t("Elige una muestra", "Choose one sample")
                    + f" · {lead.title}",
                    buttons=rows,
                )
                return
            if uid == "none":
                lead.meta.pop("portfolio_id", None)
            elif uid in self.portfolio:
                lead.meta["portfolio_id"] = uid
            else:
                raise ServiceError(self._t("Muestra desconocida", "Unknown sample"))
            self.db.update_lead(lead)
            await self._send_card(lead)

    async def _send_card(self, lead: Lead) -> None:
        text, buttons = self._card_payload(lead)
        await self._notify_for_lead(lead, text, buttons=buttons)
        current = self.db.get_lead(lead.id) if lead.id is not None else None
        target = current if current is not None else lead
        changed = False
        if lead.meta.get("invited") and target.meta.get("invite_card_pending"):
            target.meta["invite_card_pending"] = False
            changed = True
        if (
            not target.meta.get("invited")
            and target.meta.get("lane") == REPUTATION_LANE
            and not target.meta.get("lane_carded_at")
        ):
            target.meta["lane_carded_at"] = _as_utc(self.clock()).isoformat()
            changed = True
        if changed and current is not None:
            self.db.update_lead(current)
        if target is not lead:
            if "invite_card_pending" in target.meta:
                lead.meta["invite_card_pending"] = target.meta["invite_card_pending"]
            if "lane_carded_at" in target.meta:
                lead.meta["lane_carded_at"] = target.meta["lane_carded_at"]

    async def _send_invite_or_card(self, lead: Lead, *, invited: bool) -> None:
        if not invited:
            if lead.meta.get("lane") == REPUTATION_LANE and not lead.meta.get(
                "lane_carded_at"
            ):
                lead.meta["lane_carded_at"] = _as_utc(self.clock()).isoformat()
                self.db.update_lead(lead)
            await self._send_card(lead)
            return
        lead.meta["invite_card_sent"] = True
        self.db.update_lead(lead)
        await self._send_card(lead)

    async def _refuse_invited(self, lead: Lead) -> Lead:
        message = INVITED_REFUSAL
        if lead.url:
            message = f"{message}: {lead.url}"
        await self.notifier.send(message)
        return lead

    def _is_priority(self, lead: Lead) -> bool:
        return lead.score is not None and lead.score >= self.rubric.decisions.get(
            "priority_min", 75
        )

    def _auto_send_floor_failure(self, lead: Lead) -> str | None:
        english = self.settings.ui_language == "en"
        labels = (
            {"autonomy": "autonomy", "fit": "fit", "client": "client"}
            if english
            else {"autonomy": "autonomía", "fit": "encaje", "client": "cliente"}
        )
        breakdown = lead.meta.get("breakdown") or {}
        failed: list[str] = []
        for key, floor in self.rubric.auto_send_floors.items():
            if key == "client" and lead.source != "upwork":
                continue
            item = breakdown.get(key)
            if not isinstance(item, dict):
                continue
            points = item.get("points")
            if not isinstance(points, (int, float)):
                continue
            if points < floor:
                failed.append(f"{labels.get(key, key)} {points:g}/{floor}")
        if not failed:
            return None
        prefix = (
            "Auto-send floor not met: "
            if english
            else "Piso de autoenvío no cumplido: "
        )
        return prefix + ", ".join(failed)

    def _freelancer_config(self) -> dict:
        return self.sources.get("freelancer") or {}

    def _freelancer_bids_enabled(self) -> bool:
        return self._freelancer_config().get("bids_enabled") is True

    def _source_auto_send_allowed(self, lead: Lead) -> bool:
        if not self.settings.auto_send:
            return False
        if lead.source == "freelancer":
            return self._freelancer_bids_enabled()
        return True

    def render_card(self, lead: Lead) -> str:
        job = lead.meta.get("job", {})
        invited = bool(lead.meta.get("invited"))
        headline = (
            self._t(
                "⭐ Postulación prioritaria · ",
                "⭐ Priority proposal · ",
            )
            if self._is_priority(lead)
            else ""
        )
        if invited:
            lines = [
                self._t("📩 Invitación de cliente", "📩 Client invitation"),
                f"*{lead.title}*",
            ]
        else:
            lines = [f"*{headline}{lead.title}*"]
        if lead.meta.get("lane") == REPUTATION_LANE and not invited:
            lines.insert(
                0,
                self._t(
                    "Carril reputación: trabajo chico y automatizable para "
                    "sumar reseñas.",
                    "Reputation lane: small automatable job to earn reviews.",
                ),
            )
        if lead.score is not None:
            lines.append(self._t("Puntaje:", "Score:") + f" *{lead.score}/100*")
        if self._is_priority(lead) and (
            floor_failure := self._auto_send_floor_failure(lead)
        ):
            lines.append(floor_failure)
        if lead.charged_amount is not None:
            unit = "USD/h" if job.get("job_type") == "hourly" else "USD"
            lines.append(
                self._t("Monto propuesto:", "Proposed amount:")
                + f" {lead.charged_amount:g} {unit}"
            )
            if lead.meta.get("amount_reason"):
                lines.append(str(lead.meta["amount_reason"]))
        if lead.connects_cost is not None:
            lines.append(
                self._t("Connects estimados:", "Estimated Connects:")
                + f" {lead.connects_cost}"
            )
        lines.append(self._t("Origen:", "Source:") + f" {lead.source}")
        if attribution := SOURCE_ATTRIBUTION.get(lead.source):
            lines.append(attribution)
        if job.get("job_type") == "hourly":
            low = job.get("hourly_min")
            high = job.get("hourly_max")
            if low or high:
                lines.append(
                    self._t("Tarifa:", "Rate:") + f" {low or '?'}-{high or '?'} USD/h"
                )
        else:
            amount = job.get("fixed_amount")
            if amount is not None:
                lines.append(self._t("Presupuesto:", "Budget:") + f" {amount:g} USD")
        if lead.source == "freelancer":
            if lead.meta.get("period_days"):
                lines.append(
                    self._t("Plazo sugerido:", "Suggested period:")
                    + f" {lead.meta['period_days']} "
                    + self._t("días", "days")
                )
            if lead.meta.get("bid_count") is not None:
                lines.append(
                    self._t("Bids recibidos:", "Bids received:")
                    + f" {lead.meta['bid_count']}"
                )
        record = job.get("client_record") or {}
        signals = []
        if job.get("client_country"):
            signals.append(str(job["client_country"]))
        if record.get("hire_rate_percent") is not None:
            signals.append(
                self._t("contratación", "hire rate")
                + f" {record['hire_rate_percent']:g}%"
            )
        if record.get("feedback_score") is not None:
            signals.append(
                f"feedback {record['feedback_score']:g}"
                f" ({record.get('feedback_count', '?')})"
            )
        if record.get("contracts_total") is not None:
            signals.append(
                f"{record['contracts_total']} " + self._t("contratos", "contracts")
            )
        if record.get("jobs_with_hires") is not None:
            signals.append(
                f"{record['jobs_with_hires']} "
                + self._t("jobs con contratación", "jobs with hires")
            )
        if signals:
            lines.append(self._t("Cliente:", "Client:") + " " + ", ".join(signals))
        if lead.meta.get("payment_verified"):
            lines.append(
                self._t(
                    "Pago verificado (filtro de Upwork)",
                    "Payment verified (Upwork filter)",
                )
            )
        elif lead.source == "freelancer" and record.get("payment_verified") is True:
            lines.append(self._t("Pago verificado", "Payment verified"))
        else:
            lines.append(
                self._t(
                    "Verificación de pago: no disponible por API",
                    "Payment verification: not available via API",
                )
            )
        if lead.milestones:
            lines.append(self._t("Milestones propuestos:", "Proposed milestones:"))
            for item in lead.milestones:
                line = f"- {item['description']}: {item['amount']:g}"
                if item.get("due_date"):
                    line += f" ({item['due_date']})"
                lines.append(line)
        for key, item in (lead.meta.get("breakdown") or {}).items():
            lines.append(f"- {key}: {item['points']}/{item['max']} — {item['reason']}")
        for key, item in (lead.meta.get("bonus") or {}).items():
            if item.get("points"):
                lines.append(f"- bonus {key}: +{item['points']}")
        if lead.meta.get("risks"):
            lines.append(self._t("Riesgos:", "Risks:") + f" {lead.meta['risks']}")
        if lead.url:
            if invited:
                lines.append(
                    self._t(
                        "Responde la invitación en Upwork",
                        "Reply to the invitation on Upwork",
                    )
                    + f": {lead.url}"
                )
            elif lead.source in EXTERNAL_SOURCES:
                lines.append(self._t("Postula aquí:", "Apply here:") + f" {lead.url}")
            elif lead.source == "freelancer":
                lines.append(self._t("Proyecto:", "Project:") + f" {lead.url}")
            else:
                lines.append(str(lead.url))
        if lead.cover_letter:
            lines.append("")
            if lead.meta.get("draft_fallback_provider"):
                lines.append(self._t("Borrador de respaldo", "Fallback draft"))
            lines.append(self._t("Borrador:", "Draft:"))
            lines.append(lead.cover_letter)
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Búsquedas
    # ------------------------------------------------------------------
    @staticmethod
    def _search_action(spec: dict) -> str:
        action = spec.get("action", "search")
        return str(action) if action in {"search", "smart_search"} else "search"

    @staticmethod
    def _search_pages(spec: dict) -> int:
        pages = spec.get("pages", 1)
        if isinstance(pages, bool) or not isinstance(pages, int):
            return 1
        return max(1, min(pages, SEARCH_MAX_PAGES))

    def _search_params(self, spec: dict, action: str) -> dict:
        params = {
            **self.search_defaults,
            **{k: v for k, v in spec.items() if k not in SEARCH_META_KEYS},
        }
        if action == "smart_search":
            params = {k: v for k, v in params.items() if k in SMART_SEARCH_KEYS}
            params["mode"] = spec.get("mode") or "best_match"
            if "days_posted" in spec:
                params["days_posted"] = spec["days_posted"]
        limit = params.get("limit", SEARCH_PAGE_LIMIT)
        if isinstance(limit, bool) or not isinstance(limit, int):
            limit = SEARCH_PAGE_LIMIT
        params["limit"] = max(1, min(limit, SEARCH_PAGE_LIMIT))
        return params

    async def _search_pages_rows(
        self,
        action: str,
        params: dict,
        pages: int,
        *,
        paced: bool,
        search_name: str | None = None,
    ) -> list[dict]:
        rows: list[dict] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        for page_index in range(pages):
            page_params = dict(params)
            if cursor:
                page_params["cursor"] = cursor
            try:
                if action == "smart_search":
                    page_rows, next_cursor = await self.upwork.smart_search_page(
                        page_params,
                        paced=paced,
                        expect_cursor=pages > 1 and page_index == 0,
                    )
                else:
                    page_rows, next_cursor = await self.upwork.search_jobs_page(
                        page_params,
                        paced=paced,
                        expect_cursor=pages > 1 and page_index == 0,
                    )
            except UpworkError as exc:
                if isinstance(exc, (UpworkRateLimit, UpworkAuthError, OrgUidError)):
                    raise
                if page_index == 0:
                    raise
                logger.warning(
                    "busqueda pagina falló name=%s action=%s pagina=%d code=%s",
                    search_name,
                    action,
                    page_index + 1,
                    exc.code or "",
                )
                break
            if not page_rows:
                break
            rows.extend(page_rows)
            if not next_cursor or next_cursor == cursor or next_cursor in seen_cursors:
                break
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        return rows

    def _proposals_max(self, params: dict) -> int | None:
        value = params.get("proposals_max", self.search_defaults.get("proposals_max"))
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return int(value)

    @property
    def search_in_progress(self) -> bool:
        return self._search_lock.locked()

    async def redeliver_cards(self) -> list[Lead]:
        now = self.clock()
        since = now - CARD_REDELIVERY_WINDOW
        until = now - CARD_REDELIVERY_GRACE
        if self._search_lock.locked():
            pending = self.db.carded_leads_without_message(since, until)
            logger.info(
                "búsqueda en curso; se omite el reenvío de tarjetas lead_ids=%s",
                [lead.id for lead in pending],
            )
            return []
        async with self._search_lock:
            pending = self.db.carded_leads_without_message(since, until)
            sent: list[Lead] = []
            for lead in pending:
                fresh = self.db.get_lead(lead.id)
                if fresh is None or fresh.status != "carded":
                    continue
                if self.db.lead_has_message(fresh.id) and not fresh.meta.get(
                    "invite_card_pending"
                ):
                    continue
                try:
                    await self._send_card(fresh)
                except Exception:  # noqa: BLE001
                    logger.exception("no se pudo reenviar la tarjeta lead=%s", fresh.id)
                    continue
                sent.append(fresh)
            return sent

    async def run_searches(self, *, paced: bool = False) -> list[Lead]:
        if self._search_lock.locked():
            raise SearchBusy()
        async with self._search_lock:
            return await self._run_searches(paced=paced)

    async def run_searches_if_idle(self, *, paced: bool = False) -> list[Lead] | None:
        if self._search_lock.locked():
            logger.info("búsqueda ya en curso; se omite esta corrida")
            return None
        return await self.run_searches(paced=paced)

    async def _run_searches(self, *, paced: bool = False) -> list[Lead]:
        leads: list[Lead] = []
        all_stats: list[SearchStats] = []
        limit: LocalRateLimit | None = None
        for spec in self.searches:
            action = self._search_action(spec)
            params = self._search_params(spec, action)
            guard_params = {
                **self.search_defaults,
                **{k: v for k, v in spec.items() if k not in SEARCH_META_KEYS},
            }
            payment_verified = bool(params.get("verified_payment_only"))
            label = str(
                spec.get("name") or params.get("query") or params.get("title") or ""
            )
            stats = SearchStats(label=label)
            try:
                rows = await self._search_pages_rows(
                    action,
                    params,
                    self._search_pages(spec),
                    paced=paced,
                    search_name=spec.get("name"),
                )
                logger.info(
                    "busqueda guardada name=%s action=%s query=%s encontrados=%d",
                    spec.get("name"),
                    action,
                    params.get("query"),
                    len(rows),
                )
                leads.extend(
                    await self._ingest_rows(
                        rows,
                        payment_verified=payment_verified,
                        paced=paced,
                        stats=stats,
                        search_name=spec.get("name"),
                        proposals_max=self._proposals_max(guard_params),
                    )
                )
            except LocalRateLimit as exc:
                limit = exc
                break
            except UpworkError as exc:
                if isinstance(exc, (UpworkRateLimit, UpworkAuthError, OrgUidError)):
                    raise
                stats.errors += 1
                logger.warning(
                    "busqueda guardada falló name=%s action=%s code=%s",
                    spec.get("name"),
                    action,
                    exc.code or "",
                )
            all_stats.append(stats)
        source_leads, source_stats = await self.run_enabled_sources(paced=paced)
        leads.extend(source_leads)
        all_stats.extend(source_stats)
        if all_stats:
            self.last_search_summary = "\n".join(
                render_search_stats(stats) for stats in all_stats
            )
        else:
            self.last_search_summary = None
        self.search_worth_telling = search_worth_telling(all_stats)
        if limit is not None:
            raise limit
        return leads

    async def run_enabled_sources(
        self, *, paced: bool = False
    ) -> tuple[list[Lead], list[SearchStats]]:
        leads: list[Lead] = []
        stats_list: list[SearchStats] = []
        for name, config in self.sources.items():
            if not config.get("enabled", False):
                continue
            source_leads, stats = await self._run_source(name, config)
            leads.extend(source_leads)
            stats_list.append(stats)
        return leads, stats_list

    async def run_source_now(self, name: str) -> list[Lead]:
        if self._search_lock.locked():
            raise SearchBusy()
        async with self._search_lock:
            return await self._run_source_now(name)

    async def _run_source_now(self, name: str) -> list[Lead]:
        config = self.sources.get(name)
        if not config:
            raise ServiceError(
                self._t(
                    f"la fuente {name} no está configurada",
                    f"source {name} is not configured",
                )
            )
        leads, stats = await self._run_source(name, config)
        self.last_search_summary = render_search_stats(stats)
        self.search_worth_telling = search_worth_telling([stats])
        return leads

    async def _run_source(
        self, name: str, config: dict
    ) -> tuple[list[Lead], SearchStats]:
        stats = SearchStats(label=SOURCE_LABELS.get(name, name))
        leads: list[Lead] = []
        try:
            if name == "hn":
                jobs = await fetch_hn(self.http, config)
            elif name == "wwr":
                jobs = await fetch_wwr(self.http, config)
            elif name == "himalayas":
                jobs = await fetch_himalayas(self.http, config)
            elif name == "jobicy":
                jobs = await fetch_jobicy(self.http, config)
            elif name == "pythonorg":
                jobs = await fetch_pythonorg(self.http, config)
            elif name == "workingnomads":
                jobs = await fetch_workingnomads(self.http, config)
            elif name == "freelancer":
                jobs = await fetch_freelancer(
                    self.http,
                    config,
                    token=self.settings.load_freelancer_token(),
                )
            else:
                raise ServiceError(
                    self._t(f"fuente desconocida: {name}", f"unknown source: {name}")
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("fuente %s falló: %s", name, type(exc).__name__)
            stats.errors += 1
            return leads, stats
        stats.found = len(jobs)
        if name == "hn":
            jobs, stats.prefiltered = prefilter_hn(
                jobs, contract_only=bool(config.get("contract_only", True))
            )
        max_new = int(config.get("max_new_per_run", 15))
        max_age_hours = config.get("max_age_hours")
        scored = 0
        stopped_at: int | None = None
        for index, raw in enumerate(jobs):
            job_id = str(raw.get("id") or "")
            existing = self.db.find_lead(name, job_id) if job_id else None
            if existing is not None and existing.status != "new":
                stats.seen += 1
                continue
            if existing is None and scored >= max_new:
                stopped_at = index
                break
            try:
                lead = await self.ingest_job(
                    raw,
                    source=name,
                    stats=stats,
                    max_age_hours=max_age_hours,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "fuente %s error al ingerir job=%s tipo=%s",
                    name,
                    job_id,
                    type(exc).__name__,
                )
                stats.errors += 1
                continue
            leads.append(lead)
            if existing is None and _counts_toward_cap(lead):
                scored += 1
        if stopped_at is not None:
            stats.pending = _unseen_jobs(self.db, name, jobs[stopped_at:])
        return leads, stats

    async def search_query(self, query: str, *, paced: bool = False) -> list[Lead]:
        if self._search_lock.locked():
            raise SearchBusy()
        async with self._search_lock:
            return await self._search_query(query, paced=paced)

    async def _search_query(self, query: str, *, paced: bool = False) -> list[Lead]:
        params = {**self.search_defaults, "query": query, "limit": 10}
        payment_verified = bool(params.get("verified_payment_only"))
        stats = SearchStats(label=query)
        rows = await self.upwork.search_jobs(params, paced=paced)
        logger.info("busqueda query=%s encontrados=%d", query, len(rows))
        leads = await self._ingest_rows(
            rows,
            payment_verified=payment_verified,
            paced=paced,
            stats=stats,
            proposals_max=self._proposals_max(params),
        )
        self.last_search_summary = render_search_stats(stats)
        self.search_worth_telling = search_worth_telling([stats])
        return leads

    async def _ingest_rows(
        self,
        rows: list[dict],
        *,
        payment_verified: bool,
        paced: bool,
        stats: SearchStats,
        search_name: str | None = None,
        proposals_max: int | None = None,
    ) -> list[Lead]:
        leads: list[Lead] = []

        # Preserve recency within a group, with a first pass for uncrowded jobs.
        def order(row: dict) -> int:
            low = proposal_lower_bound(row.get("proposals_tier"))
            if low is None:
                return 1
            return 0 if low < 10 else 2 if low >= 20 else 1

        for row in sorted(rows, key=order):
            stats.found += 1
            job_id = str(row.get("id") or row.get("job_id") or "")
            if not job_id:
                stats.seen += 1
                continue
            existing = self.db.find_lead("upwork", job_id)
            if existing is not None and existing.meta.get("invited"):
                stats.seen += 1
                continue
            if existing is not None and existing.status != "new":
                stats.seen += 1
                continue
            tier_lower = proposal_lower_bound(row.get("proposals_tier"))
            if (
                proposals_max is not None
                and tier_lower is not None
                and tier_lower > proposals_max
            ):
                stats.saturated += 1
                continue
            try:
                detail = await self.upwork.get_job(job_id, paced=paced)
            except UpworkError as exc:
                if is_job_closed_or_private(exc):
                    existing = self.db.find_lead("upwork", job_id)
                    if existing is None:
                        existing = Lead(
                            id=None,
                            source="upwork",
                            job_id=job_id,
                            title=str(row.get("title") or ""),
                            url=row.get("url"),
                        )
                        self.db.add_lead(existing)
                    existing.decision = "discard"
                    existing.discard_reason = _JOB_CLOSED_REASON
                    if existing.status != "discarded":
                        self.db.set_status(existing, "discarded")
                    else:
                        self.db.update_lead(existing)
                    logger.info(
                        "lead descartado lead=%s job=%s motivo=%s",
                        existing.id,
                        existing.job_id,
                        _JOB_CLOSED_REASON,
                    )
                    stats.seen += 1
                    leads.append(existing)
                    continue
                detail = {}
            merged = {**row, **detail}
            merged.setdefault("id", job_id)
            leads.append(
                await self.ingest_job(
                    merged,
                    source="upwork",
                    payment_verified=payment_verified,
                    stats=stats,
                    search_name=search_name,
                )
            )
        return leads

    async def _invitation_pages(
        self, job_posting_id: str | None = None, *, paced: bool = False
    ):
        cursor: str | None = None
        seen_cursors: set[str] = set()
        for _ in range(INVITATIONS_MAX_PAGES):
            page = await self.upwork.invitations_page(
                job_posting_id,
                cursor=cursor,
                limit=INVITATIONS_PAGE_LIMIT,
                paced=paced,
            )
            yield page
            next_cursor = page.get("cursor")
            if not page.get("has_next"):
                break
            if not next_cursor or next_cursor == cursor or next_cursor in seen_cursors:
                break
            seen_cursors.add(next_cursor)
            cursor = next_cursor

    async def _proposal_pages(self, status: str, *, paced: bool = False):
        cursor: str | None = None
        seen_cursors: set[str] = set()
        for _ in range(_PROPOSAL_GUARD_CAP):
            proposals, next_cursor = await self.upwork.proposals_page(
                status,
                limit=_PROPOSAL_GUARD_LIMIT,
                cursor=cursor,
                sort_field="CREATEDDATETIME",
                sort_order="DESC",
                paced=paced,
            )
            yield proposals
            if not next_cursor or next_cursor == cursor or next_cursor in seen_cursors:
                break
            seen_cursors.add(next_cursor)
            cursor = next_cursor

    async def sync_invitations(self, *, paced: bool = False) -> list[Lead]:
        leads: list[Lead] = []
        cap = self.settings.invitations_max_new_per_tick
        async for page in self._invitation_pages(paced=paced):
            for item in page["items"]:
                lead = await self._ingest_invitation(item, paced=paced)
                if lead is not None:
                    leads.append(lead)
                if len(leads) >= cap:
                    return leads
        return leads

    async def _ingest_invitation(
        self, item: dict, *, paced: bool = False
    ) -> Lead | None:
        job_id = _job_id_from_invitation(item)
        if not job_id:
            return None
        uid = _invitation_uid(item)
        existing = self.db.find_lead("upwork", job_id)
        if existing is not None and existing.meta.get("invited"):
            return None
        try:
            detail = await self.upwork.get_job(job_id, paced=paced)
        except UpworkError as exc:
            logger.warning(
                "invitación job=%s no se pudo leer tipo=%s",
                job_id,
                type(exc).__name__,
            )
            return None
        existing = self.db.find_lead("upwork", job_id)
        if existing is not None and existing.meta.get("invited"):
            return None
        posting = item.get("jobPosting")
        if not isinstance(posting, dict):
            posting = {}
        merged = {**posting, **detail}
        merged.setdefault("id", job_id)
        if merged.get("can_apply") is False:
            logger.info("invitación job=%s omitida: no se puede postular", job_id)
            return None
        if existing is None:
            return await self.ingest_job(
                merged,
                source="upwork",
                apply_filters=True,
                invitation_uid=uid,
                invited=True,
            )
        return await self._upgrade_invitation(existing, merged, uid)

    def _invitation_upgradeable(self, lead: Lead) -> bool:
        if lead.meta.get("invited"):
            return False
        if lead.status == "discarded":
            return bool(lead.discard_reason) and (
                lead.discard_reason != _JOB_CLOSED_REASON
            )
        return lead.status in INVITATION_UPGRADE_STATUSES

    async def _upgrade_invitation(
        self, lead: Lead, raw: dict, uid: str | None
    ) -> Lead | None:
        status = lead.status
        if status in INVITATION_ACTIVE_STATUSES:
            current = self.db.get_lead(lead.id)
            if current is None:
                return None
            current.meta["invited"] = True
            if uid:
                current.meta["invitation_uid"] = uid
            self.db.update_lead(current)
            return None
        if not self._invitation_upgradeable(lead):
            return None
        job = normalize_job(raw)
        if not job["job_id"]:
            return None
        meta = {"job": self._meta_job(job), "invited": True}
        if uid:
            meta["invitation_uid"] = uid
        score = lead.score
        score_meta: dict | None = None
        if status == "preview_ready":
            preview_id = None
            preview: dict = {}
        elif lead.score is None:
            try:
                scored = await self._score(job, lead)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "invitación job=%s no se pudo puntuar tipo=%s",
                    lead.job_id,
                    type(exc).__name__,
                )
            else:
                score = scored["score"]
                score_meta = {
                    "breakdown": scored["breakdown"],
                    "bonus": scored["bonus"],
                    "risks": scored["risks"],
                    "autonomy_notes": scored["autonomy_notes"],
                    "estimated_hours": scored["estimated_hours"],
                }
        current = self.db.get_lead(lead.id)
        if (
            current is None
            or current.status != status
            or not self._invitation_upgradeable(current)
        ):
            logger.info(
                "invitación lead=%s job=%s sin cambios: estado %s",
                lead.id,
                lead.job_id,
                current.status if current is not None else "ausente",
            )
            return None
        current.title = job["title"]
        current.url = job.get("url")
        current.connects_cost = job.get("connects_cost")
        current.meta.update(meta)
        current.last_error = None
        current.decision = "card"
        current.discard_reason = None
        current.score = score
        if score_meta is not None:
            current.meta.update(score_meta)
        if status == "preview_ready":
            current.preview_id = preview_id
            current.preview = preview
        current.status = "carded"
        current.meta["invite_card_sent"] = True
        current.meta["invite_card_pending"] = True
        self.db.update_lead(current)
        try:
            await self._send_card(current)
        except Exception as exc:  # noqa: BLE001
            logger.exception("no se pudo entregar la invitación lead=%s", lead.id)
            try:
                await self.notifier.send(
                    f"No pude entregar la invitación del lead {lead.id}: "
                    f"{type(exc).__name__}. "
                    "La reintento en la próxima búsqueda."
                )
            except Exception:  # noqa: BLE001
                pass
        return current

    async def ingest_link(self, url: str) -> Lead:
        try:
            raw = await self.upwork.get_job(url)
        except UpworkError as exc:
            if is_job_closed_or_private(exc):
                raise ServiceError(_JOB_CLOSED) from exc
            raise
        return await self.ingest_job(raw, source="upwork")

    async def ingest_pasted(self, text: str) -> Lead:
        text = text.strip()
        if not text:
            raise ServiceError(self._t("texto vacío", "empty text"))
        job_id = _sha(text)[:16]
        title = text.splitlines()[0][:120]
        raw = {
            "id": job_id,
            "title": title,
            "description": text,
            "job_type": "fixed",
            "languages": [],
        }
        return await self.ingest_job(raw, source="pasted", apply_filters=False)

    # ------------------------------------------------------------------
    # Preparar y confirmar
    # ------------------------------------------------------------------
    async def _mandatory_checks(self, job_id: str, *, paced: bool = False) -> None:
        async with contextlib.aclosing(
            self._invitation_pages(job_id, paced=paced)
        ) as pages:
            async for page in pages:
                if any(
                    _job_id_from_invitation(item) == job_id for item in page["items"]
                ):
                    raise AlreadyApplied("ya tienes una invitación para este job")
        for status in _UPWORK_OUTCOMES:
            async with contextlib.aclosing(
                self._proposal_pages(status, paced=paced)
            ) as proposals_pages:
                async for proposals in proposals_pages:
                    if any(_job_id_from_proposal(item) == job_id for item in proposals):
                        raise AlreadyApplied(f"ya existe una propuesta ({status})")

    def _today(self) -> datetime:
        tz = ZoneInfo(self.settings.timezone)
        return self.clock().astimezone(tz)

    def _check_limits(self, lead: Lead, *, include_connects: bool = True) -> None:
        if self.db.get_kv("paused") == "1":
            raise LimitRefused(self._t("el envío está en pausa", "sending is paused"))
        limits = self.rubric.limits
        today = self._today()
        sent_today = self.db.sent_count_on(today)
        if sent_today >= int(limits.get("proposals_per_day", 5)):
            raise LimitRefused(
                self._t(
                    "límite diario de propuestas alcanzado",
                    "daily proposal limit reached",
                )
            )
        if include_connects:
            start = today.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            used = self.db.connects_used_between(start, today)
            budget = int(limits.get("monthly_connects", 120))
            cost = lead.connects_cost or 0
            if used + cost > budget:
                raise LimitRefused(
                    self._t(
                        "presupuesto mensual de Connects agotado",
                        "monthly Connects budget exhausted",
                    )
                )
        stop_after = int(limits.get("stop_loss_proposals", 15))
        if self._sent_since_engagement() >= stop_after:
            raise LimitRefused(
                self._t(
                    f"stop-loss: {stop_after} propuestas sin respuesta desde "
                    "el último engagement",
                    f"stop-loss: {stop_after} proposals without a reply since the "
                    "last engagement",
                )
            )

    def _sent_since_engagement(self) -> int:
        base = int(self.db.get_kv("stop_loss_base", "0") or 0)
        return max(self.db.proposal_count() - base, 0)

    def needs_payment_terms(self, lead_id: int) -> bool:
        lead = self.db.get_lead(lead_id)
        if lead is None or lead.source != "upwork":
            return False
        return (lead.meta.get("job") or {}).get("job_type") == "fixed"

    async def start_prepare(self, lead_id: int, telegram_user_id: int) -> Lead:
        lead = self.db.get_lead(lead_id)
        if lead is None:
            raise ServiceError(self._t("lead inexistente", "lead does not exist"))
        if lead.meta.get("invited"):
            if lead.status == "preview_ready":
                lead.preview_id = None
                lead.preview = {}
                lead.status = "carded"
                self.db.update_lead(lead)
            return await self._refuse_invited(lead)
        if self.needs_payment_terms(lead_id):
            return await self.ask_payment(lead_id)
        return await self.prepare(lead_id, telegram_user_id)

    async def ask_payment(self, lead_id: int) -> Lead:
        lead = self.db.get_lead(lead_id)
        if lead is None:
            raise ServiceError(self._t("lead inexistente", "lead does not exist"))
        if lead.status == "preview_ready":
            await self.notifier.send(
                self._t(
                    "Ya está preparado; usa los botones del último mensaje.",
                    "It is already prepared; use the buttons on the last message.",
                )
            )
            return lead
        lines = [
            self._t("*Pago del job fijo:", "*Fixed-price payment:") + f" {lead.title}*"
        ]
        if lead.charged_amount is not None:
            lines.append(self._t("Monto:", "Amount:") + f" {lead.charged_amount:g} USD")
        if lead.milestones:
            lines.append(self._t("Propuesta por milestones:", "Proposed milestones:"))
            for item in lead.milestones:
                lines.append(f"- {item['description']}: {item['amount']:g} USD")
        lines.append(self._t("¿Cómo quieres cobrar?", "How do you want to get paid?"))
        await self._notify_for_lead(
            lead,
            "\n".join(lines),
            buttons=[
                [
                    (
                        self._t("Por milestones", "By milestones"),
                        f"terms:{lead.id}:by_milestone",
                    ),
                    (
                        self._t("Por proyecto", "By project"),
                        f"terms:{lead.id}:by_project",
                    ),
                ]
            ],
        )
        return lead

    async def prepare(
        self,
        lead_id: int,
        telegram_user_id: int | None,
        *,
        payment_mode: str | None = None,
        milestones: list[dict] | None = None,
        automatic: bool = False,
        auto_send: bool = False,
    ) -> Lead:
        async with self._prepare_lock:
            return await self._prepare(
                lead_id, payment_mode, milestones, automatic, auto_send
            )

    async def _prepare(
        self,
        lead_id: int,
        payment_mode: str | None,
        milestones: list[dict] | None,
        automatic: bool,
        auto_send: bool,
    ) -> Lead:
        lead = self.db.get_lead(lead_id)
        if lead is None:
            raise ServiceError(self._t("lead inexistente", "lead does not exist"))
        if lead.meta.get("invited"):
            if lead.status == "preview_ready":
                lead.preview_id = None
                lead.preview = {}
                lead.status = "carded"
                self.db.update_lead(lead)
            return await self._refuse_invited(lead)
        if lead.status == "preview_ready":
            await self.notifier.send(
                self._t(
                    "Ya está preparado; usa los botones del último mensaje.",
                    "It is already prepared; use the buttons on the last message.",
                )
            )
            return lead
        if lead.status not in {"carded", "digest"}:
            raise ServiceError(
                self._t(
                    f"el lead está en estado {lead.status}",
                    f"the lead is in status {lead.status}",
                )
            )
        if lead.source == "freelancer":
            return await self._prepare_freelancer(lead, auto_send=auto_send)
        if lead.source in EXTERNAL_SOURCES:
            return await self._prepare_email(lead, auto_send=auto_send)
        if lead.source == "pasted":
            lead.preview = {
                "pasted": True,
                "final_text": lead.cover_letter,
            }
            self.db.set_status(lead, "preview_ready")
            await self._notify_for_lead(
                lead,
                self.render_preview(lead),
                buttons=[[("Ver texto final", f"confirm:{lead.id}")]],
            )
            return lead
        if self.settings.is_live and (self.settings.prepare_priority or automatic):
            if any(
                pending.source == "upwork"
                and pending.preview_id
                and not _preview_is_expired(pending.preview, self.clock())
                for pending in self.db.list_leads(status="preview_ready")
            ):
                if automatic:
                    return lead
                raise ServiceError(
                    self._t(
                        "revisa o cancela primero la vista previa pendiente de Upwork",
                        "review or cancel the pending Upwork preview first",
                    )
                )
            if automatic:
                self._check_limits(lead)
        self._check_lane_limits(lead)
        try:
            await self._mandatory_checks(lead.job_id, paced=automatic)
        except AlreadyApplied:
            lead.decision = "discard"
            lead.discard_reason = (
                "chequeo obligatorio: ya existe propuesta o invitación"
            )
            self.db.set_status(lead, "discarded")
            await self.notifier.send(
                "Ese job ya tiene propuesta o invitación; lo descarté."
            )
            return lead
        except UpworkAuthError:
            if self.settings.is_live:
                raise
            await self.notifier.send(
                self._t(
                    "No pude verificar Upwork (credenciales); sigo en DRY RUN.",
                    "Could not verify Upwork (credentials); staying in DRY RUN.",
                )
            )
        except UpworkRateLimit:
            raise
        except UpworkError as exc:
            if self.settings.is_live:
                if is_job_closed_or_private(exc):
                    return await self._discard_closed_job(lead, automatic=automatic)
                return await self._prepare_upwork_failed(lead, exc, automatic=automatic)
            await self.notifier.send(
                self._t(
                    "No pude verificar Upwork: {exc}",
                    "Could not verify Upwork: {exc}",
                    exc=exc,
                )
            )
        except LocalRateLimit as exc:
            await self._notify_local_limit(exc)
            return lead

        self._check_limits(lead)
        job_type = (lead.meta.get("job") or {}).get("job_type")
        fixed = lead.source == "upwork" and job_type == "fixed"
        if payment_mode is not None:
            if payment_mode not in PAYMENT_MODES:
                raise ServiceError(
                    self._t("modo de pago inválido", "invalid payment mode")
                )
            lead.payment_mode = payment_mode
        if automatic and fixed and lead.payment_mode is None:
            lead.payment_mode = "by_milestone" if lead.milestones else "by_project"
        if fixed and lead.payment_mode == "by_milestone":
            chosen = milestones if milestones is not None else lead.milestones
            try:
                lead.milestones = validate_milestones(chosen, lead.charged_amount)
            except TermsError as exc:
                raise ServiceError(str(exc)) from exc
        if self.settings.is_live:
            duration = (
                lead.meta.get("estimated_duration") if job_type == "fixed" else None
            )
            send_mode = lead.payment_mode if fixed else None
            send_milestones = (
                lead.milestones if fixed and send_mode == "by_milestone" else None
            )
            highlight = {}
            if (
                not automatic
                and lead.source == "upwork"
                and "portfolio_id" in lead.meta
            ):
                uid = lead.meta["portfolio_id"]
                if uid not in self.portfolio:
                    raise ServiceError(
                        self._t("Elige otra muestra", "Choose another sample")
                    )
                highlight["portfolio_project_id"] = uid
            try:
                preview = await self.upwork.create_proposal_preview(
                    **highlight,
                    job_reference=lead.job_id,
                    cover_letter=lead.cover_letter or "",
                    charged_amount=lead.charged_amount or 0,
                    answers=lead.screening_answers,
                    estimated_duration=duration,
                    payment_mode=send_mode,
                    milestones=send_milestones,
                    lead_id=lead.id,
                )
            except ProposalRequirementError as exc:
                lead.decision = "discard"
                lead.discard_reason = str(exc)
                self.db.set_status(lead, "discarded")
                await self.notifier.send(
                    self._t(
                        "No postulo: {exc}. Lead descartado.",
                        "Not applying: {exc}. Lead discarded.",
                        exc=exc,
                    )
                )
                return lead
            except (UpworkAuthError, UpworkRateLimit):
                raise
            except UpworkError as exc:
                if is_job_closed_or_private(exc):
                    return await self._discard_closed_job(lead, automatic=automatic)
                if _job_no_longer_available(exc):
                    lead.decision = "discard"
                    lead.discard_reason = str(exc)
                    self.db.set_status(lead, "discarded")
                    await self.notifier.send(_JOB_UNAVAILABLE)
                    return lead
                if await self._probe_job_closed_or_private(lead.job_id):
                    return await self._discard_closed_job(lead, automatic=automatic)
                return await self._prepare_upwork_failed(lead, exc, automatic=automatic)
            except LocalRateLimit as exc:
                await self._notify_local_limit(exc)
                return lead
            if preview.get("can_apply") is False:
                return await self._discard_closed_job(lead, automatic=automatic)
            if automatic and _preview_is_expired(preview, self.clock()):
                return lead
            lead.preview = preview
            lead.preview_id = (
                str(preview.get("preview_id") or preview.get("id") or "") or None
            )
            if not lead.preview_id:
                status = preview.get("status")
                next_step = preview.get("next_step")
                lead.preview = {}
                lead.preview_id = None
                if lead.status != "carded":
                    self.db.set_status(lead, "carded")
                if next_step:
                    message = str(next_step)
                elif status:
                    message = f"Upwork no preparó la propuesta (estado: {status})."
                else:
                    message = (
                        "No pude preparar el envío: Upwork no devolvió preview_id."
                    )
                await self._notify_for_lead(lead, message)
                return lead
            cost = preview.get("connects_cost")
            if isinstance(cost, (int, float)):
                lead.connects_cost = int(cost)
        else:
            lead.preview = {
                "dry_run": True,
                "connects_cost": lead.connects_cost,
                "connects_balance": None,
                "charged_amount": lead.charged_amount,
                "answers": lead.screening_answers,
                "payment_mode": lead.payment_mode,
                "milestones": lead.milestones,
            }
            lead.preview_id = None
        self.db.set_status(lead, "preview_ready")
        if auto_send and lead.preview_id:
            if lead.preview.get("ask_user"):
                logger.info(
                    "términos de Upwork aceptados automáticamente lead=%s",
                    lead.id,
                )
            return await self.confirm(lead.id, None, automatic=True)
        confirm_label = (
            self._t("Entiendo y confirmo", "I understand and confirm")
            if lead.preview.get("ask_user")
            else self._t(
                "Confirmar (gasta {cost} Connects)",
                "Confirm (spends {cost} Connects)",
                cost=lead.connects_cost or "?",
            )
        )
        confirmation = f"confirm:{lead.id}"
        if lead.preview_id:
            confirmation += f":{_sha(lead.preview_id)[:16]}"
        text = self.render_preview(lead)
        if automatic:
            text = (
                self._t("⭐ Postulación prioritaria ·", "⭐ Priority proposal ·")
                + f" *{lead.score}/100*\n{text}"
            )
        preview_buttons = [
            (confirm_label, confirmation),
            (self._t("Cancelar", "Cancel"), f"cancel:{lead.id}"),
        ]
        if self.settings.demo:
            preview_buttons.insert(1, (self._t("Editar", "Edit"), f"edit:{lead.id}"))
        await self._notify_for_lead(
            lead,
            text,
            buttons=[preview_buttons],
        )
        return lead

    async def _probe_job_closed_or_private(self, job_id: str) -> bool:
        try:
            await self.upwork.get_job(job_id)
        except UpworkError as exc:
            return is_job_closed_or_private(exc)
        except LocalRateLimit:
            return False
        return False

    async def _discard_closed_job(self, lead: Lead, *, automatic: bool) -> Lead:
        lead.decision = "discard"
        lead.discard_reason = _JOB_CLOSED_REASON
        self.db.set_status(lead, "discarded")
        logger.info(
            "lead descartado lead=%s job=%s motivo=%s",
            lead.id,
            lead.job_id,
            _JOB_CLOSED_REASON,
        )
        if not automatic:
            await self._notify_for_lead(lead, _JOB_CLOSED)
        return lead

    def _retry_buttons(
        self, lead: Lead, *, automatic: bool
    ) -> list[list[tuple[str, str]]] | None:
        if automatic:
            return None
        if lead.payment_mode in PAYMENT_MODES:
            data = f"terms:{lead.id}:{lead.payment_mode}"
        else:
            data = f"prepare:{lead.id}"
        return [[("Reintentar", data)]]

    async def _prepare_upwork_failed(
        self, lead: Lead, exc: UpworkError, *, automatic: bool
    ) -> Lead:
        logger.info(
            "preparación fallida lead=%s job=%s tipo=%s",
            lead.id,
            lead.job_id,
            type(exc).__name__,
        )
        text = f"Upwork falló al preparar la propuesta: {exc}. No se envió nada."
        await self._notify_for_lead(
            lead,
            text,
            buttons=self._retry_buttons(lead, automatic=automatic),
        )
        return lead

    async def _prepare_email(self, lead: Lead, *, auto_send: bool = False) -> Lead:
        if auto_send and not lead.contact_email:
            if lead.source not in CARD_ONLY_SOURCES:
                await self.notifier.send(
                    f"No envié «{lead.title}» sola: la publicación no trae correo."
                )
            return lead
        if not lead.contact_email:
            lead.preview = {
                "manual": True,
                "final_text": lead.cover_letter,
                "url": lead.url,
            }
        else:
            lead.preview = {
                "email": True,
                "to": lead.contact_email,
                "subject": lead.meta.get("email_subject") or lead.title,
                "body": lead.cover_letter or "",
                "dry_run": not self.settings.is_live,
            }
        if auto_send and lead.contact_email:
            self._check_limits(lead, include_connects=False)
        self.db.set_status(lead, "preview_ready")
        if auto_send and lead.contact_email:
            return await self.confirm(lead.id, None, automatic=True)
        await self._notify_for_lead(
            lead,
            self.render_preview(lead),
            buttons=[
                [
                    (self._t("Confirmar", "Confirm"), f"confirm:{lead.id}"),
                    (self._t("Cancelar", "Cancel"), f"cancel:{lead.id}"),
                ]
            ],
        )
        return lead

    async def prepare_followups(self) -> list[Lead]:
        """Ofrece un único seguimiento por correo a leads sin respuesta."""
        now = self.clock()
        newest = now - timedelta(days=self.settings.email_follow_up_days)
        oldest = now - timedelta(
            days=(
                self.settings.email_follow_up_days
                + self.settings.email_follow_up_window_days
            )
        )
        prepared: list[Lead] = []
        for lead in self.db.list_leads(status="sent"):
            if lead.source not in EXTERNAL_SOURCES or not lead.contact_email:
                continue
            if lead.sent_at is None or lead.sent_at > newest:
                continue
            if lead.sent_at < oldest:
                continue
            if outcome_rank(lead.outcome) >= outcome_rank("replied"):
                continue
            entry = lead.meta.get("follow_up")
            entry = entry if isinstance(entry, dict) else None
            if entry is not None and entry.get("body"):
                if not entry.get("card_sent"):
                    try:
                        await self._send_followup_card(lead)
                    except Exception:  # noqa: BLE001
                        logger.exception(
                            "no pude enviar la tarjeta de seguimiento lead=%s",
                            lead.id,
                        )
                        continue
                    entry["card_sent"] = True
                    lead.meta["follow_up"] = entry
                    self.db.update_lead(lead)
                continue
            attempts = int(entry.get("attempts") or 0) if entry else 0
            if attempts >= 2:
                continue
            try:
                draft = await self._draft_followup(lead)
            except (LlmError, RubricError):
                attempts += 1
                entry = dict(entry or {})
                entry["attempts"] = attempts
                entry["last_attempt_at"] = now.isoformat()
                lead.meta["follow_up"] = entry
                self.db.update_lead(lead)
                logger.info("seguimiento falló lead=%s intento=%s", lead.id, attempts)
                continue
            entry = dict(entry or {})
            entry.update(
                {
                    "offered_at": now.isoformat(),
                    "sent_at": None,
                    "state": "offered",
                    "subject": draft["subject"],
                    "body": draft["body"],
                    "link_warning": draft["link_warning"],
                }
            )
            lead.meta["follow_up"] = entry
            self.db.update_lead(lead)
            try:
                await self._send_followup_card(lead)
            except Exception:  # noqa: BLE001
                logger.exception(
                    "no pude enviar la tarjeta de seguimiento lead=%s", lead.id
                )
                continue
            entry["card_sent"] = True
            lead.meta["follow_up"] = entry
            self.db.update_lead(lead)
            prepared.append(lead)
        return prepared

    async def _draft_followup(self, lead: Lead) -> dict[str, Any]:
        if not self.profile:
            raise RubricError("falta el perfil del dueño")
        first = {
            "subject": lead.meta.get("email_subject") or lead.title,
            "body": lead.cover_letter or "",
        }
        reasons = {
            key: str(value.get("reason") or "")
            for key, value in (lead.meta.get("breakdown") or {}).items()
            if isinstance(value, dict)
        }
        data = await asyncio.to_thread(
            self.llm.draft_email_followup,
            self.profile,
            lead.meta.get("job") or {},
            reasons,
            first,
            allowed_links=self.settings.email_allowed_links,
            **_lead_kwargs(self.llm.draft_email_followup, lead),
        )
        validated = validate_email_draft(
            data,
            self.settings.ai_line,
            allowed_links=self.settings.email_allowed_links,
            owner_email=self._owner_email(),
        )
        return {
            "subject": validated["subject"],
            "body": validated["body"],
            "link_warning": validated["removed_links"],
        }

    def render_followup(self, lead: Lead) -> str:
        data = lead.meta.get("follow_up") or {}
        lines = [
            f"*{self._t('Seguimiento de correo', 'Email follow-up')}: {lead.title}*"
        ]
        if not self.settings.is_live:
            lines.append(self._t("DRY RUN: no enviado", "DRY RUN: not sent"))
        if data.get("link_warning"):
            lines.append(_LINK_REMOVED_WARNING)
        lines.append(self._t("Para:", "To:") + f" {lead.contact_email}")
        lines.append(self._t("Asunto:", "Subject:") + f" {data.get('subject')}")
        lines.append("")
        lines.append(str(data.get("body") or ""))
        return "\n".join(lines)

    async def _send_followup_card(self, lead: Lead) -> None:
        await self._notify_for_lead(
            lead,
            self.render_followup(lead),
            buttons=[
                [
                    (self._t("Confirmar", "Confirm"), f"followup:{lead.id}"),
                    (self._t("Cancelar", "Cancel"), f"followup_cancel:{lead.id}"),
                ]
            ],
        )

    def _followup_blocked(self, lead: Lead, data: dict[str, Any]) -> str | None:
        if data.get("cancelled_at"):
            return "Ese seguimiento fue cancelado; no se envía."
        if outcome_rank(lead.outcome) >= outcome_rank("replied"):
            return "El lead ya tiene una respuesta registrada; no envío el seguimiento."
        if data.get("sent_at") or data.get("state") == "sent":
            return "Ese seguimiento ya se envió."
        if data.get("state") == "send_unknown":
            return (
                "No sé si el seguimiento salió: revisa la carpeta de enviados. "
                "No lo reenvío."
            )
        if data.get("state") == "sending":
            return "Ese seguimiento ya se está enviando."
        return None

    async def confirm_followup(
        self, lead_id: int, telegram_user_id: int | None = None
    ) -> Lead:
        lead = self.db.get_lead(lead_id)
        if lead is None:
            raise ServiceError(self._t("lead inexistente", "lead does not exist"))
        data = lead.meta.get("follow_up")
        if not isinstance(data, dict) or not data.get("body"):
            await self.notifier.send(
                self._t(
                    "No hay seguimiento pendiente para ese lead.",
                    "There is no pending follow-up for that lead.",
                )
            )
            return lead
        blocked = self._followup_blocked(lead, data)
        if blocked is not None:
            await self.notifier.send(blocked)
            return lead
        recipient = lead.contact_email
        body = str(data.get("body") or "")
        if not recipient:
            await self.notifier.send(
                self._t(
                    "Ese lead no tiene correo de destino.",
                    "That lead has no destination email.",
                )
            )
            return lead
        smtp = self.settings.load_smtp()
        if smtp is None:
            await self.notifier.send(
                "No hay correo configurado (falta smtp.env). Envía este "
                f"seguimiento a {recipient}:\n\n{body}"
            )
            return lead
        if not self.settings.is_live:
            logger.info("email followup dry-run lead=%s job=%s", lead.id, lead.job_id)
            await self.notifier.send(
                self._t(
                    "DRY RUN: no enviado (destinatario {recipient})",
                    "DRY RUN: not sent (recipient {recipient})",
                    recipient=recipient,
                )
            )
            return lead
        now = self.clock()
        if not self.db.claim_followup_send(lead.id, now):
            current = self.db.get_lead(lead.id) or lead
            current_data = current.meta.get("follow_up")
            current_data = current_data if isinstance(current_data, dict) else {}
            blocked = self._followup_blocked(current, current_data)
            await self.notifier.send(
                blocked
                or self._t(
                    "No hay seguimiento pendiente para ese lead.",
                    "There is no pending follow-up for that lead.",
                )
            )
            return current
        data["state"] = "sending"
        data["claimed_at"] = now.isoformat()
        lead.meta["follow_up"] = data
        subject = str(data.get("subject") or lead.meta.get("email_subject") or "")
        result = await asyncio.to_thread(
            emailer.send_email,
            smtp,
            recipient=recipient,
            subject=subject,
            body=body,
            factory=self.smtp_factory,
        )
        logger.info(
            "email followup lead=%s job=%s destino=%s resultado=%s",
            lead.id,
            lead.job_id,
            _email_domain(recipient),
            result.outcome,
        )
        if result.outcome == emailer.SENT:
            data["state"] = "sent"
            data["sent_at"] = self.clock().isoformat()
            data.pop("last_error", None)
            lead.meta["follow_up"] = data
            self.db.update_lead(lead)
            await self.notifier.send(
                self._t(
                    "Seguimiento enviado a {recipient}.",
                    "Follow-up sent to {recipient}.",
                    recipient=recipient,
                )
            )
        elif result.outcome == emailer.SEND_UNKNOWN:
            data["state"] = "send_unknown"
            data["last_error"] = result.error
            lead.meta["follow_up"] = data
            lead.last_error = f"email followup: {result.error}"
            self.db.update_lead(lead)
            await self.notifier.send(
                f"No sé si el seguimiento a {recipient} salió: {result.error}. "
                "Revisa la carpeta de enviados; no lo reenvío."
            )
        else:
            data["state"] = "offered"
            data.pop("claimed_at", None)
            data["last_error"] = result.error
            lead.meta["follow_up"] = data
            lead.last_error = f"email followup: {result.error}"
            self.db.update_lead(lead)
            await self.notifier.send(
                f"No se envió el seguimiento a {recipient}: {result.error}. "
                "Puedes reintentarlo con el botón."
            )
        return lead

    async def cancel_followup(self, lead_id: int) -> Lead:
        lead = self.db.get_lead(lead_id)
        if lead is None:
            raise ServiceError(self._t("lead inexistente", "lead does not exist"))
        data = lead.meta.get("follow_up")
        if (
            isinstance(data, dict)
            and not data.get("sent_at")
            and data.get("state") not in {"sending", "send_unknown"}
        ):
            data["cancelled_at"] = self.clock().isoformat()
            lead.meta["follow_up"] = data
            self.db.update_lead(lead)
            await self.notifier.send(
                self._t("Seguimiento cancelado.", "Follow-up cancelled.")
            )
        elif isinstance(data, dict) and data.get("state") in {
            "sending",
            "send_unknown",
        }:
            await self.notifier.send(
                self._t(
                    "Ese seguimiento ya está en curso o salió; no puedo cancelarlo.",
                    "That follow-up is already in progress or went out; "
                    "I cannot cancel it.",
                )
            )
        else:
            await self.notifier.send(
                self._t(
                    "No hay seguimiento pendiente para ese lead.",
                    "There is no pending follow-up for that lead.",
                )
            )
        return lead

    async def _prepare_freelancer(self, lead: Lead, *, auto_send: bool = False) -> Lead:
        if not self._freelancer_bids_enabled():
            await self._notify_for_lead(
                lead,
                f"Los bids automáticos de Freelancer están apagados. "
                f"Puedes postular a mano aquí: {lead.url}\n\n"
                f"{lead.cover_letter or ''}".strip(),
            )
            return lead
        if self.settings.is_live:
            if not self.settings.load_freelancer_token():
                raise ServiceError(
                    "Falta FREELANCER_TOKEN en ~/.config/ronin/freelancer.env; "
                    "no envío el bid a Freelancer."
                )
            self._check_freelancer_caps()
        amount = lead.charged_amount or 0
        period = int(lead.meta.get("period_days") or bid_period_days(None))
        lead.preview = {
            "freelancer": True,
            "amount": amount,
            "period_days": period,
            "description": bid_description(lead.cover_letter),
            "url": lead.url,
            "dry_run": not self.settings.is_live,
        }
        self.db.set_status(lead, "preview_ready")
        if auto_send and self.settings.is_live:
            return await self.confirm(lead.id, None, automatic=True)
        await self._notify_for_lead(
            lead,
            self.render_preview(lead),
            buttons=[
                [
                    (self._t("Confirmar", "Confirm"), f"confirm:{lead.id}"),
                    (self._t("Cancelar", "Cancel"), f"cancel:{lead.id}"),
                ]
            ],
        )
        return lead

    def _check_freelancer_caps(self) -> None:
        if self.db.get_kv("paused") == "1":
            raise LimitRefused(self._t("el envío está en pausa", "sending is paused"))
        config = self._freelancer_config()
        per_day = int(config.get("bids_per_day", 2))
        per_month = int(config.get("bids_per_month", 6))
        today = self._today()
        day_start = today.replace(hour=0, minute=0, second=0, microsecond=0)
        day_end = day_start + timedelta(days=1)
        sent_today = self.db.sent_by_source_between("freelancer", day_start, day_end)
        if sent_today >= per_day:
            raise LimitRefused(
                f"límite diario de bids de Freelancer alcanzado ({per_day}/día)"
            )
        month_start = today.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        month_end = (month_start + timedelta(days=32)).replace(day=1)
        sent_month = self.db.sent_by_source_between(
            "freelancer", month_start, month_end
        )
        if sent_month >= per_month:
            raise LimitRefused(
                f"cuota mensual de bids de Freelancer alcanzada ({per_month}/mes)"
            )

    def _freelancer_client(self) -> FreelancerClient:
        factory = getattr(self, "freelancer_client_factory", None)
        if factory is not None:
            return factory()
        return FreelancerClient(
            token=self.settings.load_freelancer_token(), http=self.http
        )

    async def _freelancer_bidder_id(self, client: FreelancerClient) -> int:
        cached = self.db.get_kv("freelancer_bidder_id")
        if cached:
            try:
                return int(cached)
            except ValueError:
                pass
        value = await client.bidder_id()
        self.db.set_kv("freelancer_bidder_id", str(value))
        return value

    async def _confirm_freelancer(self, lead: Lead, *, automatic: bool = False) -> Lead:
        if not self._freelancer_bids_enabled():
            await self._confirm_notice(
                lead,
                f"Los bids automáticos de Freelancer están apagados. "
                f"Postula a mano aquí: {lead.url}",
                automatic=automatic,
            )
            return lead
        preview = lead.preview or {}
        amount = (
            preview.get("amount")
            if isinstance(preview.get("amount"), (int, float))
            else lead.charged_amount
        )
        period = int(
            preview.get("period_days")
            or lead.meta.get("period_days")
            or bid_period_days(None)
        )
        if not self.settings.is_live:
            await self._confirm_notice(
                lead,
                self._t("DRY RUN: no enviado", "DRY RUN: not sent"),
                automatic=automatic,
            )
            return lead
        if not self.settings.load_freelancer_token():
            raise ServiceError(
                "Falta FREELANCER_TOKEN en ~/.config/ronin/freelancer.env; "
                "no envío el bid a Freelancer."
            )
        self._check_freelancer_caps()
        try:
            client = self._freelancer_client()
            bidder = await self._freelancer_bidder_id(client)
        except FreelancerAuthError:
            lead.last_error = "Freelancer rechazó el token"
            self.db.set_status(lead, "failed")
            await self._confirm_notice(
                lead,
                "Freelancer rechazó el token; revisa FREELANCER_TOKEN. "
                "No se envió nada.",
                automatic=automatic,
            )
            return lead
        except (FreelancerError, HttpError) as exc:
            lead.last_error = f"no pude leer usuario de Freelancer: {exc}"
            self.db.set_status(lead, "failed")
            await self._confirm_notice(
                lead,
                f"No pude consultar tu usuario en Freelancer: {exc}. No se envió nada.",
                automatic=automatic,
            )
            return lead
        key = _sha(f"freelancer:{lead.job_id}:{amount}:{period}")
        if not self.db.claim_for_sending(lead.id, key, self.clock()):
            current = self.db.get_lead(lead.id) or lead
            if current.status in {"sending", "sent", "send_unknown"}:
                await self._confirm_notice(
                    lead,
                    self._t("Ya se envió.", "Already sent."),
                    automatic=automatic,
                )
                return current
            raise ServiceError(
                self._t(
                    "usa el botón de la vista previa más reciente",
                    "use the most recent preview button",
                )
            )
        lead.idempotency_key = key
        lead.status = "sending"
        try:
            result = await client.place_bid(
                project_id=int(lead.job_id),
                bidder_id=bidder,
                amount=float(amount or 0),
                period=period,
                description=bid_description(lead.cover_letter),
            )
        except FreelancerAuthError:
            lead.last_error = "Freelancer rechazó el token"
            self.db.set_status(lead, "failed")
            await self._confirm_notice(
                lead,
                "Freelancer rechazó el token; revisa FREELANCER_TOKEN. "
                "No se envió nada.",
                automatic=automatic,
            )
            return lead
        except FreelancerAmbiguousError as exc:
            lead.last_error = f"bid ambiguo: {exc}"
            self.db.set_status(lead, "send_unknown")
            await self._confirm_notice(
                lead,
                "No sé si Freelancer alcanzó a crear el bid. No reintento.",
                automatic=automatic,
            )
            return lead
        except FreelancerApiError as exc:
            lead.last_error = f"error al enviar bid: {exc}"
            self.db.set_status(lead, "failed")
            await self._confirm_notice(
                lead,
                f"Freelancer rechazó el bid: {exc}. No reintento.",
                automatic=automatic,
            )
            return lead
        except FreelancerError as exc:
            lead.last_error = f"error al enviar bid: {exc}"
            self.db.set_status(lead, "send_unknown")
            await self._confirm_notice(
                lead,
                "No sé si Freelancer alcanzó a crear el bid. No reintento.",
                automatic=automatic,
            )
            return lead
        bid_id = result.get("id")
        lead.meta["freelancer_bid"] = {
            "id": bid_id,
            "status": result.get("status") or result.get("bid_status"),
            "amount": amount,
            "period_days": period,
        }
        self.db.set_status(lead, "sent")
        if automatic:
            await self.notifier.send(self._auto_sent_text(lead))
        else:
            await self.notifier.send(
                self._t(
                    "Bid enviado a Freelancer (id {bid_id}).",
                    "Bid sent to Freelancer (id {bid_id}).",
                    bid_id=bid_id or "?",
                )
            )
        return lead

    def render_preview(self, lead: Lead) -> str:
        preview = lead.preview or {}
        if preview.get("freelancer"):
            amount = preview.get("amount")
            unit = (
                "USD/h"
                if (lead.meta.get("job") or {}).get("job_type") == "hourly"
                else "USD"
            )
            lines = [
                self._t(
                    "Bid para Freelancer: {title}",
                    "Bid for Freelancer: {title}",
                    title=lead.title,
                )
            ]
            if preview.get("dry_run"):
                lines.append(self._t("DRY RUN: no enviado", "DRY RUN: not sent"))
            lines.append(self._t("Monto:", "Amount:") + f" {amount:g} {unit}")
            lines.append(
                self._t("Plazo:", "Period:")
                + f" {preview.get('period_days')} "
                + self._t("días", "days")
            )
            lines.append(self._t("Milestone inicial: 100%", "Initial milestone: 100%"))
            if preview.get("url"):
                lines.append(str(preview["url"]))
            lines.append("")
            lines.append(str(preview.get("description") or ""))
            return "\n".join(lines)
        if preview.get("manual"):
            lines = ["Texto final para copiar (la publicación no trae correo):"]
            if preview.get("url"):
                lines.append(str(preview["url"]))
            lines.append("")
            lines.append(lead.cover_letter or "")
            return "\n".join(lines)
        if preview.get("email"):
            lines = [
                self._t(
                    "Borrador de correo: {title}",
                    "Email draft: {title}",
                    title=lead.title,
                )
            ]
            if preview.get("dry_run"):
                lines.append(self._t("DRY RUN: no enviado", "DRY RUN: not sent"))
            if lead.meta.get("email_link_warning"):
                lines.append(_LINK_REMOVED_WARNING)
            lines.append(self._t("Para:", "To:") + f" {preview.get('to')}")
            lines.append(self._t("Asunto:", "Subject:") + f" {preview.get('subject')}")
            lines.append("")
            lines.append(str(preview.get("body") or ""))
            return "\n".join(lines)
        if preview.get("pasted"):
            return "Texto final para copiar (nada se envía desde Ronin):\n\n" + (
                lead.cover_letter or ""
            )
        lines = [
            self._t("Preview de propuesta:", "Proposal preview:") + f" {lead.title}"
        ]
        if preview.get("dry_run"):
            lines.append(self._t("DRY RUN: no enviado", "DRY RUN: not sent"))
        lines.append(
            self._t("Connects requeridos:", "Connects required:")
            + f" {preview.get('connects_cost', '?')}"
        )
        lines.append(
            self._t("Connects disponibles:", "Connects available:")
            + f" {preview.get('connects_balance', '?')}"
        )
        amount = preview.get("charged_amount")
        if not isinstance(amount, (int, float)) or isinstance(amount, bool):
            amount = lead.charged_amount
        unit = (
            "USD/h" if lead.meta.get("job", {}).get("job_type") == "hourly" else "USD"
        )
        lines.append(
            self._t("Monto propuesto:", "Proposed amount:")
            + f" {_format_amount(amount)} {unit}"
        )
        payment = preview.get("payment") or lead.payment_mode
        if payment:
            labels = {
                "by_milestone": self._t("Por milestones", "By milestones"),
                "by_project": self._t("Por proyecto", "By project"),
            }
            lines.append(
                self._t("Forma de pago:", "Payment method:")
                + f" {labels.get(payment, payment)}"
            )
        milestones = preview.get("milestones") or lead.milestones
        if payment == "by_milestone" or milestones:
            for item in milestones or []:
                line = (
                    f"- {item.get('description')}: {_format_amount(item.get('amount'))}"
                )
                if item.get("due_date"):
                    line += f" ({item['due_date']})"
                lines.append(line)
        if lead.screening_answers:
            lines.append(self._t("Respuestas de screening:", "Screening answers:"))
            for item in lead.screening_answers:
                lines.append(f"- {item['question']}: {item['answer']}")
        if sample := self.portfolio.get(lead.meta.get("portfolio_id")):
            lines.append(
                self._t("Sin boost. Muestra", "No boost. Sample") + f" · {sample}"
            )
        else:
            lines.append(
                self._t("Sin boost, sin adjuntos.", "No boost, no attachments.")
            )
        if lead.cover_letter:
            lines.append("")
            lines.append(lead.cover_letter)
        ask_user = preview.get("ask_user")
        if ask_user:
            lines.append("")
            lines.append(format_ask_user(ask_user))
        return "\n".join(lines)

    async def confirm(
        self,
        lead_id: int,
        telegram_user_id: int | None,
        *,
        preview_token: str | None = None,
        automatic: bool = False,
        silent_if_sent: bool = False,
    ) -> Lead:
        lead = self.db.get_lead(lead_id)
        if lead is None:
            raise ServiceError(self._t("lead inexistente", "lead does not exist"))
        if lead.meta.get("invited"):
            if lead.status == "preview_ready":
                lead.preview_id = None
                lead.preview = {}
                lead.status = "carded"
                self.db.update_lead(lead)
            return await self._refuse_invited(lead)
        if preview_token is not None and (
            not lead.preview_id or _sha(lead.preview_id)[:16] != preview_token
        ):
            raise ServiceError(
                self._t(
                    "usa el botón de la vista previa más reciente",
                    "use the most recent preview button",
                )
            )
        if lead.status in {"sending", "sent"}:
            message = self._t("Ya se envió.", "Already sent.")
            if silent_if_sent:
                raise AlreadySent(message)
            await self._confirm_notice(lead, message, automatic=automatic)
            return lead
        if lead.status == "send_unknown":
            message = self._t(
                "Ese envío ya está en curso o terminado.",
                "That send is already in progress or finished.",
            )
            if silent_if_sent:
                raise AlreadySent(message)
            await self._confirm_notice(lead, message, automatic=automatic)
            return lead
        if lead.status != "preview_ready":
            await self._confirm_notice(
                lead,
                self._t(
                    "Ese lead no está listo para confirmar.",
                    "That lead is not ready to confirm.",
                ),
                automatic=automatic,
            )
            return lead
        if lead.source == "freelancer":
            return await self._confirm_freelancer(lead, automatic=automatic)
        if lead.source in EXTERNAL_SOURCES:
            return await self._confirm_email(
                lead, telegram_user_id, automatic=automatic
            )
        if lead.source == "pasted":
            await self.notifier.send(
                self._t(
                    "Copia y pega este texto en la plataforma:\n\n",
                    "Copy and paste this text on the platform:\n\n",
                )
                + (lead.cover_letter or "")
            )
            return lead
        if not self.settings.is_live:
            logger.info("envio dry-run lead=%s job=%s", lead.id, lead.job_id)
            await self._confirm_notice(
                lead,
                self._t("DRY RUN: no enviado", "DRY RUN: not sent"),
                automatic=automatic,
            )
            return lead
        if not lead.preview_id:
            await self._confirm_notice(
                lead,
                self._t(
                    "No hay preview_id de Upwork para confirmar; no envío nada.",
                    "There is no Upwork preview_id to confirm; nothing is sent.",
                ),
                automatic=automatic,
            )
            return lead
        if _preview_is_expired(lead.preview, self.clock()):
            return await self._expire_preview(lead)
        self._check_limits(lead)
        self._check_lane_limits(lead)
        key = _sha(f"{lead.source}:{lead.job_id}:{lead.preview_id}")
        if not self.db.claim_for_sending(lead.id, key, self.clock()):
            current = self.db.get_lead(lead.id) or lead
            if current.status in {"sending", "sent", "send_unknown"}:
                message = self._t("Ya se envió.", "Already sent.")
                if silent_if_sent:
                    raise AlreadySent(message)
                await self._confirm_notice(lead, message, automatic=automatic)
                return current
            raise ServiceError(
                self._t(
                    "usa el botón de la vista previa más reciente",
                    "use the most recent preview button",
                )
            )
        lead.idempotency_key = key
        lead.status = "sending"
        if automatic:
            logger.info(
                "envio automatico lead=%s job=%s score=%s",
                lead.id,
                lead.job_id,
                lead.score,
            )
        try:
            await self.upwork.confirm_proposal(
                preview_id=lead.preview_id or "",
                telegram_user_id=telegram_user_id,
                lead_id=lead.id,
            )
        except LocalRateLimit as exc:
            logger.warning(
                "limite local al confirmar lead=%s retry_after=%.0f s",
                lead.id,
                exc.retry_after,
            )
            lead.last_error = f"límite local al confirmar: {exc}"
            self.db.set_status(lead, "failed")
            await self._confirm_notice(
                lead,
                self._t(
                    f"límite local, reintenta en {exc.retry_after:.0f} s; no se envió.",
                    f"local limit, retry in {exc.retry_after:.0f} s; not sent.",
                ),
                automatic=automatic,
            )
            return lead
        except UpworkRateLimit as exc:
            logger.warning(
                "rate limit de Upwork al confirmar lead=%s retry_after=%s",
                lead.id,
                exc.retry_after,
            )
            lead.last_error = f"rate limit al confirmar: {exc}"
            self.db.set_status(lead, "send_unknown")
            await self._confirm_notice(
                lead,
                self._t(
                    "No sé si Upwork alcanzó a enviar la propuesta. No reintento.",
                    "I do not know whether Upwork sent the proposal. I will not retry.",
                ),
                automatic=automatic,
            )
            return lead
        except UpworkError as exc:
            if _upwork_preview_gone(exc):
                return await self._expire_preview(lead)
            lead.last_error = f"error al confirmar: {exc}"
            if _job_no_longer_available(exc):
                self.db.set_status(lead, "failed")
                await self._confirm_notice(lead, _JOB_UNAVAILABLE, automatic=automatic)
            elif exc.code and exc.code in PRE_EXECUTION_REJECTION_CODES:
                self.db.set_status(lead, "failed")
                await self._confirm_notice(
                    lead,
                    self._t("Upwork rechazó el envío:", "Upwork rejected the send:")
                    + f" {exc}",
                    automatic=automatic,
                )
            else:
                self.db.set_status(lead, "send_unknown")
                await self._confirm_notice(
                    lead,
                    self._t(
                        "No sé si Upwork alcanzó a enviar la propuesta. No reintento.",
                        "I do not know whether Upwork sent the proposal. "
                        "I will not retry.",
                    ),
                    automatic=automatic,
                )
            return lead
        self.db.set_status(lead, "sent")
        await self._confirm_notice(
            lead,
            self._t("Propuesta enviada a Upwork.", "Proposal sent to Upwork."),
            automatic=automatic,
        )
        return lead

    async def _confirm_notice(self, lead: Lead, text: str, *, automatic: bool) -> None:
        if automatic and text in {
            "Propuesta enviada a Upwork.",
            "Proposal sent to Upwork.",
        }:
            text = self._auto_sent_text(lead)
        elif automatic:
            text = f"*{lead.title}* · {lead.score}/100\n{text}"
        await self.notifier.send(text)

    def _auto_sent_text(self, lead: Lead) -> str:
        job = lead.meta.get("job") or {}
        unit = "USD/h" if job.get("job_type") == "hourly" else "USD"
        lines = [
            self._t("Enviada sola", "Sent automatically") + f" · {lead.score}/100",
            lead.title,
        ]
        if lead.charged_amount is not None:
            lines.append(
                self._t("Monto:", "Amount:") + f" {lead.charged_amount:g} {unit}"
            )
        if lead.source == "freelancer" and lead.meta.get("period_days"):
            lines.append(
                self._t("Plazo:", "Period:")
                + f" {lead.meta['period_days']} "
                + self._t("días", "days")
            )
        if lead.connects_cost is not None:
            lines.append(f"Connects: {lead.connects_cost}")
        platform = "Freelancer" if lead.source == "freelancer" else "Upwork"
        lines.append(
            self._t(
                "Propuesta enviada a {platform}.",
                "Proposal sent to {platform}.",
                platform=platform,
            )
        )
        if lead.source == "upwork" and (lead.preview or {}).get("ask_user"):
            lines.append(
                self._t(
                    "Términos de Upwork aceptados (Dispute Assistance).",
                    "Upwork terms accepted (Dispute Assistance).",
                )
            )
        if lead.cover_letter:
            lines.append("")
            lines.append(lead.cover_letter)
        return "\n".join(lines)

    async def _confirm_email(
        self, lead: Lead, telegram_user_id: int | None, *, automatic: bool = False
    ) -> Lead:
        recipient = lead.contact_email
        body = lead.cover_letter or ""
        if not recipient:
            message = "Copia y pega este texto donde corresponda"
            if lead.url:
                message += f" ({lead.url})"
            await self._confirm_notice(
                lead, f"{message}:\n\n{body}", automatic=automatic
            )
            return lead
        smtp = self.settings.load_smtp()
        if smtp is None:
            await self._confirm_notice(
                lead,
                "No hay correo configurado (falta smtp.env). Envía este texto a "
                f"{recipient}:\n\n{body}",
                automatic=automatic,
            )
            if automatic and lead.status == "preview_ready":
                self.db.set_status(lead, "carded")
            return lead
        if not self.settings.is_live:
            logger.info("email dry-run lead=%s job=%s", lead.id, lead.job_id)
            await self._confirm_notice(
                lead,
                self._t(
                    "DRY RUN: no enviado (destinatario {recipient})",
                    "DRY RUN: not sent (recipient {recipient})",
                    recipient=recipient,
                ),
                automatic=automatic,
            )
            return lead
        self._check_limits(lead, include_connects=False)
        previous = self.db.recent_recipient_send(
            recipient, self.clock() - timedelta(days=30)
        )
        if previous is not None:
            await self._confirm_notice(
                lead,
                f"Ya hay un envío a {recipient} en los últimos 30 días "
                f"(lead {previous.id}); no envío otro.",
                automatic=automatic,
            )
            if automatic and lead.status == "preview_ready":
                self.db.set_status(lead, "carded")
            return lead
        key = _sha(f"{lead.source}:{lead.job_id}:{recipient.lower()}")
        if not self.db.claim_for_sending(lead.id, key, self.clock()):
            current = self.db.get_lead(lead.id) or lead
            await self._confirm_notice(
                lead,
                "Ese envío ya está en curso o terminado.",
                automatic=automatic,
            )
            return current
        lead.idempotency_key = key
        lead.status = "sending"
        if automatic:
            logger.info(
                "envio automatico lead=%s job=%s score=%s destino=%s",
                lead.id,
                lead.job_id,
                lead.score,
                _email_domain(recipient),
            )
        subject = lead.meta.get("email_subject") or lead.title or "Freelance"
        result = await asyncio.to_thread(
            emailer.send_email,
            smtp,
            recipient=recipient,
            subject=subject,
            body=body,
            factory=self.smtp_factory,
        )
        logger.info(
            "email lead=%s job=%s destino=%s resultado=%s",
            lead.id,
            lead.job_id,
            _email_domain(recipient),
            result.outcome,
        )
        if result.outcome == emailer.SENT:
            self.db.set_status(lead, "sent")
            if automatic:
                await self.notifier.send(self._auto_email_sent_text(lead))
            else:
                await self.notifier.send(
                    self._t(
                        "Correo enviado a {recipient}.",
                        "Email sent to {recipient}.",
                        recipient=recipient,
                    )
                )
        elif result.outcome == emailer.FAILED:
            lead.last_error = f"email: {result.error}"
            self.db.set_status(lead, "failed")
            await self._confirm_notice(
                lead,
                f"No se envió a {recipient}: {result.error}. No reintento.",
                automatic=automatic,
            )
        else:
            lead.last_error = f"email: {result.error}"
            self.db.set_status(lead, "send_unknown")
            await self._confirm_notice(
                lead,
                "No sé si el correo a "
                f"{recipient} salió: {result.error}. No reintento.",
                automatic=automatic,
            )
        return lead

    def _auto_email_sent_text(self, lead: Lead) -> str:
        lines = [
            self._t("Enviada sola", "Sent automatically") + f" · {lead.score}/100",
            lead.title,
            self._t(
                "Correo enviado a {recipient}.",
                "Email sent to {recipient}.",
                recipient=lead.contact_email,
            ),
        ]
        if lead.cover_letter:
            lines.append("")
            lines.append(lead.cover_letter)
        return "\n".join(lines)

    async def cancel(self, lead_id: int) -> Lead:
        lead = self.db.get_lead(lead_id)
        if lead is None:
            raise ServiceError(self._t("lead inexistente", "lead does not exist"))
        if lead.status == "preview_ready":
            self.db.set_status(lead, "carded")
            if (
                lead.source == "upwork"
                and self.settings.prepare_priority
                and not lead.meta.get("invited")
            ):
                await self._notify_for_lead(
                    lead,
                    self._t("Envío cancelado.", "Send cancelled."),
                    buttons=[
                        [
                            (
                                self._t("Preparar envío", "Prepare proposal"),
                                f"prepare:{lead.id}",
                            )
                        ]
                    ],
                )
            else:
                await self.notifier.send(self._t("Envío cancelado.", "Send cancelled."))
        else:
            await self.notifier.send(
                self._t(
                    "Ese lead ya no está en vista previa.",
                    "That lead is no longer in preview.",
                )
            )
        return lead

    async def _expire_preview(self, lead: Lead) -> Lead:
        lead.preview_id = None
        lead.last_error = "preview de Upwork caducada"
        if lead.status == "sending":
            self.db.set_status(lead, "failed")
        if lead.status != "carded":
            self.db.set_status(lead, "carded")
        if lead.meta.get("invited"):
            await self._notify_for_lead(
                lead, self.render_card(lead), buttons=self._invite_buttons(lead)
            )
        else:
            await self._notify_for_lead(
                lead,
                _PREVIEW_EXPIRED,
                buttons=[[("Preparar envío", f"prepare:{lead.id}")]],
            )
        return lead

    async def discard(self, lead_id: int) -> DiscardResult:
        lead = self.db.get_lead(lead_id)
        if lead is None:
            raise ServiceError(self._t("lead inexistente", "lead does not exist"))
        if lead.status == "discarded":
            return DiscardResult(lead, "already_discarded")
        if lead.status in {"sent", "sending", "send_unknown"}:
            return DiscardResult(lead, "protected")
        try:
            self.db.set_status(lead, "discarded")
        except StateError as exc:
            raise ServiceError(
                self._t(
                    f"no se puede descartar un lead en estado {lead.status}",
                    f"cannot discard a lead in status {lead.status}",
                )
            ) from exc
        return DiscardResult(lead, "discarded")

    async def apply_edit(self, lead_id: int, text: str) -> Lead:
        lead = self.db.get_lead(lead_id)
        if lead is None:
            raise ServiceError(self._t("lead inexistente", "lead does not exist"))
        amount_words = "monto|amount" if self.settings.ui_language == "en" else "monto"
        amount_match = re.fullmatch(
            rf"\s*(?:{amount_words})\s+([0-9]+(?:[.,][0-9]+)?)\s*", text, re.I
        )
        if amount_match:
            lead.charged_amount = float(amount_match.group(1).replace(",", "."))
            rescaled = self._rescale_lead_milestones(lead)
            invalidated = self._invalidate_preview(lead)
            if not invalidated:
                self.db.update_lead(lead)
            message = (
                self._t("Monto actualizado a", "Amount updated to")
                + f" {_format_amount(lead.charged_amount)}."
            )
            if rescaled:
                message += " " + self._t(
                    "Milestones reescalados.", "Milestones rescaled."
                )
            message += self._invalidated_note(invalidated)
            await self.notifier.send(
                message, buttons=self._invalidate_buttons(lead, invalidated)
            )
            return lead
        lead.cover_letter = self._letter_with_ai_line(text)
        invalidated = self._invalidate_preview(lead)
        if not invalidated:
            self.db.update_lead(lead)
        message = self._t("Borrador actualizado.", "Draft updated.")
        message += self._invalidated_note(invalidated)
        await self.notifier.send(
            message, buttons=self._invalidate_buttons(lead, invalidated)
        )
        return lead

    def _invalidate_preview(self, lead: Lead) -> bool:
        if lead.status != "preview_ready":
            return False
        lead.preview_id = None
        lead.preview = {}
        self.db.set_status(lead, "carded")
        return True

    def _invalidated_note(self, invalidated: bool) -> str:
        if not invalidated:
            return ""
        return " " + self._t(
            "La vista previa anterior ya no sirve; prepara la propuesta de nuevo.",
            "The previous preview is stale; prepare the proposal again.",
        )

    def _invalidate_buttons(
        self, lead: Lead, invalidated: bool
    ) -> list[list[tuple[str, str]]] | None:
        if not invalidated:
            return None
        return [[(self._t("Preparar envío", "Prepare proposal"), f"prepare:{lead.id}")]]

    def _rescale_lead_milestones(self, lead: Lead) -> bool:
        if not lead.milestones or lead.charged_amount is None:
            return False
        total = round(
            sum(float(item.get("amount") or 0) for item in lead.milestones), 2
        )
        if total == round(float(lead.charged_amount), 2):
            return False
        lead.milestones = rescale_milestones(lead.milestones, lead.charged_amount)
        return True

    def _letter_with_ai_line(self, text: str) -> str:
        body = text.strip()
        marker = self.settings.ai_line.strip()
        if body.endswith(marker):
            body = body[: -len(marker)].rstrip()
        if not body:
            raise ServiceError(
                self._t("la carta no puede quedar vacía", "the letter cannot be empty")
            )
        hit = find_contact(body)
        if hit:
            raise ServiceError(
                self._t(f"la carta contiene {hit}", f"the letter contains {hit}")
            )
        full = f"{body}\n\n{marker}"
        if len(full) >= 5000:
            raise ServiceError(
                self._t(
                    "la carta final supera 5000 caracteres",
                    "the final letter exceeds 5000 characters",
                )
            )
        return full

    # ------------------------------------------------------------------
    # Conversación sobre un lead
    # ------------------------------------------------------------------
    @staticmethod
    def _empty_thread() -> dict:
        return {"messages": [], "pending_proposal": None, "pending_research": []}

    def _load_thread(self, lead: Lead) -> dict:
        stored = self.db.get_thread(lead.id) if lead.id is not None else None
        if stored is None:
            return self._empty_thread()
        try:
            data = json.loads(self.crypto.decrypt(stored[0]))
        except Exception:  # noqa: BLE001
            return self._empty_thread()
        if not isinstance(data, dict):
            return self._empty_thread()
        thread = self._empty_thread()
        messages = data.get("messages")
        if isinstance(messages, list):
            thread["messages"] = [item for item in messages if isinstance(item, dict)]
        proposal = data.get("pending_proposal")
        thread["pending_proposal"] = proposal if isinstance(proposal, dict) else None
        queries = data.get("pending_research")
        if isinstance(queries, list):
            thread["pending_research"] = [
                str(item) for item in queries if str(item).strip()
            ][:2]
        return thread

    def _save_thread(self, lead: Lead, thread: dict) -> None:
        blob = self.crypto.encrypt(json.dumps(thread, ensure_ascii=False))
        self.db.store_thread(lead.id, blob, self.clock())

    def lead_for_reply(self, message_id: int | None) -> int | None:
        if message_id is None:
            return None
        return self.db.lead_for_message(int(message_id))

    def latest_lead(self) -> int | None:
        return self.db.latest_message_lead()

    def _decrypted_job_text(self, lead: Lead) -> str | None:
        stored = self.db.get_raw(lead.id) if lead.id is not None else None
        if stored is None:
            return None
        try:
            return self.crypto.decrypt(stored[0])
        except Exception:  # noqa: BLE001
            return None

    def _answer_payload(
        self,
        lead: Lead,
        thread: dict,
        job_text: str | None,
        failed_research_query: str | None = None,
    ) -> dict:
        return {
            "job_text": job_text,
            "job_text_purged": job_text is None,
            "score_breakdown": lead.meta.get("breakdown"),
            "current_letter": lead.cover_letter,
            "charged_amount": lead.charged_amount,
            "payment_mode": lead.payment_mode,
            "milestones": lead.milestones,
            "profile": self.profile,
            "rubric": self.rubric.raw,
            "ai_line": self.settings.ai_line,
            "thread": thread["messages"],
            "failed_research_query": failed_research_query,
        }

    async def converse(self, lead_id: int, text: str) -> Lead:
        lead = self.db.get_lead(lead_id)
        if lead is None:
            raise ServiceError(self._t("lead inexistente", "lead does not exist"))
        thread = self._load_thread(lead)
        thread["messages"].append({"role": "owner", "text": text.strip()})
        await self._answer_step(lead, thread)
        return lead

    async def _answer_step(
        self,
        lead: Lead,
        thread: dict,
        failed_research_query: str | None = None,
    ) -> None:
        job_text = self._decrypted_job_text(lead)
        payload = self._answer_payload(lead, thread, job_text, failed_research_query)
        logger.info("conversa lead=%s job=%s", lead.id, lead.job_id)
        try:
            data = await asyncio.to_thread(
                self.llm.answer,
                payload,
                **_lead_kwargs(self.llm.answer, lead),
            )
        except LlmError as exc:
            await self._notify_for_lead(
                lead,
                self._t(
                    f"No pude responder: {exc}.",
                    f"Could not answer: {exc}.",
                ),
            )
            return
        answer = str(data.get("answer") or "").strip() or self._t(
            "No supe qué responder.", "I did not know what to answer."
        )
        thread["messages"].append({"role": "ronin", "text": answer})
        proposal = data.get("proposal")
        thread["pending_proposal"] = proposal if isinstance(proposal, dict) else None
        raw_queries = data.get("research_queries")
        queries: list[str] = []
        if isinstance(raw_queries, list):
            queries = [
                str(item).strip()
                for item in raw_queries
                if isinstance(item, str) and str(item).strip()
            ][:2]
        if failed_research_query:
            repeated = failed_research_query.strip().casefold()
            queries = [item for item in queries if item.casefold() != repeated]
        thread["pending_research"] = queries
        self._save_thread(lead, thread)
        buttons: list[list[tuple[str, str]]] = []
        if thread["pending_proposal"]:
            buttons.append(
                [
                    (
                        self._t("Usar esta versión", "Use this version"),
                        f"useproposal:{lead.id}",
                    ),
                    (self._t("Descartar", "Discard"), f"dropproposal:{lead.id}"),
                ]
            )
        for index, query in enumerate(queries):
            buttons.append(
                [
                    (
                        self._t("Buscar: {query}", "Search: {query}", query=query),
                        f"research:{lead.id}:{index}",
                    )
                ]
            )
        await self._notify_for_lead(lead, answer, buttons=buttons or None)

    def _research_text(self, data: dict) -> str:
        findings = str(data.get("findings") or "").strip()
        sources = [
            str(item).strip() for item in data.get("sources") or [] if str(item).strip()
        ]
        text = findings
        if sources:
            text += (
                "\n"
                + self._t("Fuentes:", "Sources:")
                + "\n"
                + "\n".join(f"- {source}" for source in sources)
            )
        return text[:RESEARCH_MAX_CHARS].strip()

    async def research(self, lead_id: int, index: int) -> Lead:
        lead = self.db.get_lead(lead_id)
        if lead is None:
            raise ServiceError(self._t("lead inexistente", "lead does not exist"))
        thread = self._load_thread(lead)
        queries = thread.get("pending_research") or []
        if not isinstance(index, int) or not 0 <= index < len(queries):
            await self._notify_for_lead(
                lead,
                self._t(
                    "Esa búsqueda ya no está disponible.",
                    "That search is no longer available.",
                ),
            )
            return lead
        query = str(queries[index])
        if UPWORK_HOST in query.lower():
            await self._notify_for_lead(
                lead,
                self._t(
                    "No consulto upwork.com; pregúntame por otra fuente.",
                    "I do not query upwork.com; ask me about another source.",
                ),
            )
            return lead
        logger.info("investigacion lead=%s job=%s", lead.id, lead.job_id)
        try:
            data = await asyncio.to_thread(self.llm.research, query)
        except LlmError:
            await self._research_failed(lead, thread, query)
            return lead
        if not str(data.get("findings") or "").strip():
            await self._research_failed(lead, thread, query)
            return lead
        text = self._research_text(data)
        thread["messages"].append({"role": "research", "text": text})
        thread["pending_research"] = []
        await self._answer_step(lead, thread)
        return lead

    async def _research_failed(self, lead: Lead, thread: dict, query: str) -> None:
        thread["messages"].append(
            {
                "role": "research",
                "text": self._t(
                    f'No se pudo completar la búsqueda de "{query}".',
                    f'Could not complete the search for "{query}".',
                ),
            }
        )
        thread["pending_research"] = []
        self._save_thread(lead, thread)
        await self._notify_for_lead(
            lead,
            self._t(
                "No pude completar la búsqueda; te respondo con lo que tengo.",
                "I could not complete the search; I will answer with what I have.",
            ),
        )
        await self._answer_step(lead, thread, failed_research_query=query)

    def _apply_proposal_fields(self, lead: Lead, proposal: dict) -> bool:
        changed = False
        letter = proposal.get("cover_letter")
        if isinstance(letter, str) and letter.strip():
            lead.cover_letter = self._letter_with_ai_line(letter)
            changed = True
        amount = proposal.get("charged_amount")
        if amount is not None:
            try:
                value = float(amount)
            except (TypeError, ValueError) as exc:
                raise ServiceError(self._t("monto inválido", "invalid amount")) from exc
            if value <= 0:
                raise ServiceError(
                    self._t("el monto debe ser positivo", "the amount must be positive")
                )
            lead.charged_amount = value
            changed = True
        milestones = proposal.get("milestones")
        rescaled = False
        if milestones is not None:
            try:
                lead.milestones = validate_milestones(milestones, lead.charged_amount)
            except TermsError as exc:
                raise ServiceError(str(exc)) from exc
            lead.payment_mode = "by_milestone"
            changed = True
        else:
            rescaled = self._rescale_lead_milestones(lead)
        if not changed:
            raise ServiceError(
                self._t(
                    "la propuesta no trae cambios válidos",
                    "the proposal has no valid changes",
                )
            )
        return rescaled

    async def apply_proposal(self, lead_id: int) -> Lead:
        lead = self.db.get_lead(lead_id)
        if lead is None:
            raise ServiceError(self._t("lead inexistente", "lead does not exist"))
        thread = self._load_thread(lead)
        proposal = thread.get("pending_proposal")
        if not isinstance(proposal, dict):
            await self._notify_for_lead(
                lead,
                self._t("No hay propuesta pendiente.", "There is no pending proposal."),
            )
            return lead
        try:
            rescaled = self._apply_proposal_fields(lead, proposal)
        except (ServiceError, RubricError) as exc:
            await self._notify_for_lead(
                lead,
                self._t(
                    f"No apliqué la propuesta: {exc}",
                    f"I did not apply the proposal: {exc}",
                ),
            )
            return lead
        thread["pending_proposal"] = None
        self._save_thread(lead, thread)
        invalidated = self._invalidate_preview(lead)
        if not invalidated:
            self.db.update_lead(lead)
        message = self._t("Cambios aplicados.", "Changes applied.")
        if rescaled:
            message += " " + self._t("Milestones reescalados.", "Milestones rescaled.")
        message += self._invalidated_note(invalidated)
        await self._notify_for_lead(
            lead, message, buttons=self._invalidate_buttons(lead, invalidated)
        )
        return lead

    async def discard_proposal(self, lead_id: int) -> Lead:
        lead = self.db.get_lead(lead_id)
        if lead is None:
            raise ServiceError(self._t("lead inexistente", "lead does not exist"))
        thread = self._load_thread(lead)
        if thread.get("pending_proposal") is None:
            await self._notify_for_lead(
                lead,
                self._t("No hay propuesta pendiente.", "There is no pending proposal."),
            )
            return lead
        thread["pending_proposal"] = None
        self._save_thread(lead, thread)
        await self._notify_for_lead(
            lead, self._t("Propuesta descartada.", "Proposal discarded.")
        )
        return lead

    async def add_note(self, text: str) -> None:
        text = text.strip()
        if not text:
            raise ServiceError(self._t("la nota está vacía", "the note is empty"))
        self.db.add_note(text, self.clock())
        logger.info("nota guardada")

    # ------------------------------------------------------------------
    # Recuperación y mantenimiento
    # ------------------------------------------------------------------
    async def recover_sending(self) -> list[Lead]:
        recovered = self.db.recover_sending()
        for lead in recovered:
            await self.notifier.send(
                f"Había un envío a medias para «{lead.title}»; "
                "lo marqué como desconocido y lo verificaré."
            )
            if lead.source == "upwork":
                await self.resolve_send_unknown(lead)
        return recovered

    async def resolve_send_unknown(self, lead: Lead) -> Lead:
        found = False
        balance = None
        try:
            dashboard = await self.upwork.dashboard()
            balance = _find_key(dashboard, "connects_balance")
        except (UpworkError, LocalRateLimit):
            pass
        try:
            for status in _UPWORK_OUTCOMES:
                async with contextlib.aclosing(
                    self._proposal_pages(status)
                ) as proposal_pages:
                    async for proposals in proposal_pages:
                        if any(
                            _job_id_from_proposal(item) == lead.job_id
                            for item in proposals
                        ):
                            found = True
                            break
                if found:
                    break
        except (UpworkError, LocalRateLimit) as exc:
            await self.notifier.send(
                f"No pude resolver el envío dudoso de «{lead.title}»: {exc}."
            )
            return lead
        extra = f" Connects disponibles: {balance}." if balance is not None else ""
        if found:
            self.db.set_status(lead, "sent")
            await self.notifier.send(
                f"Confirmado: la propuesta de «{lead.title}» sí se envió.{extra}"
            )
        else:
            self.db.set_status(lead, "failed")
            await self.notifier.send(
                f"Confirmado: la propuesta de «{lead.title}» no se envió.{extra}"
            )
        return lead

    async def maintenance(self) -> None:
        cutoff = self.clock() - timedelta(hours=24)
        self.db.purge_threads(cutoff)
        self.db.purge_derived(cutoff)
        self.db.purge_rejected_drafts(self.clock() - timedelta(days=30))
        engaged = await self.sync_upwork_outcomes()
        self.mark_no_response()
        await self.prepare_followups()
        await self._notify_reputation_closed()
        if engaged:
            self.db.set_kv("stop_loss_base", str(self.db.proposal_count()))
        limits = self.rubric.limits
        if (
            self._sent_since_engagement() >= int(limits.get("stop_loss_proposals", 15))
            and self.db.get_kv("paused") != "1"
        ):
            self.db.set_kv("paused", "1")
            await self.notifier.send(
                "Stop-loss: 15 propuestas sin respuesta desde el último engagement. "
                "Envío pausado."
            )

    def _apply_outcome(self, lead: Lead, outcome: str, source: str) -> bool:
        if lead.status != "sent":
            return False
        try:
            return self.db.set_outcome(lead, outcome, source=source, when=self.clock())
        except ValueError:
            return False

    async def sync_upwork_outcomes(self) -> bool:
        engaged = False
        for requested, default_outcome in _UPWORK_OUTCOMES.items():
            cursor = None
            seen_cursors: set[str] = set()
            for _ in range(_PROPOSAL_PAGE_CAP):
                try:
                    proposals, cursor = await self.upwork.proposals_page(
                        requested,
                        limit=_PROPOSAL_PAGE_LIMIT,
                        cursor=cursor,
                        sort_field="MODIFIEDDATETIME",
                        sort_order="DESC",
                    )
                except (UpworkError, LocalRateLimit):
                    break
                for item in proposals:
                    raw_status = _proposal_status(item)
                    outcome = default_outcome
                    if raw_status:
                        mapped = _UPWORK_STATUS_OUTCOMES.get(
                            raw_status.casefold(), _UNKNOWN_STATUS
                        )
                        if mapped is _UNKNOWN_STATUS:
                            logger.info(
                                "estado de propuesta Upwork desconocido: %s (%s)",
                                raw_status,
                                _proposal_status_label(item),
                            )
                        else:
                            outcome = mapped
                    if _proposal_viewed(item) and (
                        outcome is None
                        or outcome_rank(outcome) < outcome_rank("viewed")
                    ):
                        outcome = "viewed"
                    job_id = _job_id_from_proposal(item)
                    if not job_id:
                        continue
                    lead = self.db.find_lead("upwork", job_id)
                    if lead is None:
                        continue
                    changed = False
                    proposal_id = item.get("id") or item.get("proposal_id")
                    if proposal_id and lead.meta.get("proposal_id") != str(proposal_id):
                        lead.meta["proposal_id"] = str(proposal_id)
                        changed = True
                    if isinstance(item.get("viewedByClient"), bool):
                        viewed = lead.meta.get(
                            "viewed_by_client"
                        ) is True or _proposal_viewed(item)
                        if lead.meta.get("viewed_by_client") != viewed:
                            lead.meta["viewed_by_client"] = viewed
                            changed = True
                    if changed:
                        self.db.update_lead(lead)
                    if outcome is None:
                        continue
                    if outcome == "no_response" and lead.outcome != "none":
                        continue
                    applied = self._apply_outcome(lead, outcome, "upwork_api")
                    if applied and outcome in {"offer", "hired"}:
                        engaged = True
                if not cursor or cursor in seen_cursors:
                    break
                seen_cursors.add(cursor)
        return engaged

    def _normalize_reply_text(self, value: Any) -> str:
        return " ".join(str(value or "").split())

    def _cover_prefix(self, lead: Lead) -> str:
        return self._normalize_reply_text(lead.cover_letter)[:200]

    def _matches_cover(self, text: Any, prefix: str) -> bool:
        return bool(prefix) and self._normalize_reply_text(text).startswith(prefix)

    def _own_identities(self, lead: Lead, messages: list[dict]) -> set[str]:
        """Identidades propias vistas en esta sala, no solo configuradas.

        El org_uid solo cuenta si aparece como remitente; si los ids de la
        sala son ids de usuario, comparar contra el org_uid no distingue al
        dueño y una respuesta propia se tomaría por del cliente.
        """
        own: set[str] = set()
        mine = getattr(self.upwork, "org_uid", None)
        mine_id = str(mine).strip().casefold() if mine else ""
        prefix = self._cover_prefix(lead)
        for message in messages:
            sender = message.get("sender")
            if not sender:
                continue
            identity = str(sender).strip().casefold()
            if (mine_id and identity == mine_id) or (
                prefix and self._matches_cover(message.get("text"), prefix)
            ):
                own.add(identity)
        return own

    def _is_system_message(self, message: dict) -> bool:
        kind = str(message.get("kind") or "").casefold().replace("_", "-")
        return any(
            token in kind
            for token in (
                "system",
                "event",
                "offer",
                "invitation",
                "proposal-submitted",
            )
        )

    def _reply_seen_state(self, lead: Lead) -> tuple[datetime | None, list[str]]:
        high = _meta_time(lead.meta.get("client_reply_seen_at"))
        if high is None:
            high = _meta_time(lead.meta.get("client_reply_at"))
        raw = lead.meta.get("client_reply_seen_ids")
        seen = [str(item) for item in raw] if isinstance(raw, list) else []
        legacy_id = lead.meta.get("client_reply_id")
        if legacy_id and str(legacy_id) not in seen:
            seen.append(str(legacy_id))
        return high, seen

    def _store_reply_seen(self, lead: Lead, high: datetime, seen: list[str]) -> None:
        lead.meta["client_reply_seen_at"] = _as_utc(high).isoformat()
        lead.meta["client_reply_seen_ids"] = list(seen)[-_CLIENT_REPLY_SEEN_LIMIT:]
        lead.meta.pop("client_reply_at", None)
        lead.meta.pop("client_reply_id", None)
        self.db.update_lead(lead)

    def _advance_reply_seen(
        self,
        lead: Lead,
        ordered: list[dict],
        high: datetime | None,
        seen: list[str],
    ) -> None:
        identifiers = list(seen)
        current = high
        for message in ordered:
            identifier = str(message.get("id"))
            if identifier not in identifiers:
                identifiers.append(identifier)
            when = _as_utc(message["timestamp"])
            if current is None or when > current:
                current = when
        self._store_reply_seen(lead, current or _as_utc(self.clock()), identifiers)

    def _timed_reply_messages(self, lead: Lead, messages: list[dict]) -> list[dict]:
        ordered: list[dict] = []
        missing = 0
        for message in messages:
            if message.get("timestamp") is None:
                missing += 1
                continue
            ordered.append(message)
        if missing and not lead.meta.get("client_reply_missing_time_logged"):
            lead.meta["client_reply_missing_time_logged"] = True
            self.db.update_lead(lead)
            logger.info(
                "mensajes de sala sin fecha ignorados lead=%s cantidad=%s",
                lead.id,
                missing,
            )
        ordered.sort(key=lambda message: _as_utc(message["timestamp"]))
        return ordered

    def _log_missing_identity(self, lead: Lead, messages: list[dict]) -> None:
        if lead.meta.get("client_reply_identity_logged"):
            return
        keys = sorted({str(key) for message in messages for key in message})
        lead.meta["client_reply_identity_logged"] = True
        self.db.update_lead(lead)
        logger.info(
            "sala sin identidad propia lead=%s claves=%s",
            lead.id,
            ",".join(keys),
        )

    def _client_reply_candidates(
        self,
        lead: Lead,
        ordered: list[dict],
        own: set[str],
        high: datetime | None,
        seen: list[str],
    ) -> list[dict]:
        sent_at = _as_utc(lead.sent_at) if lead.sent_at else None
        cover = self._normalize_reply_text(lead.cover_letter)
        candidates: list[dict] = []
        for message in ordered:
            sender = str(message.get("sender") or "").strip()
            if not sender or sender.casefold() in own:
                continue
            if self._is_system_message(message):
                continue
            text = message.get("text")
            if not isinstance(text, str) or not text.strip():
                continue
            if cover and self._normalize_reply_text(text) == cover:
                continue
            if str(message.get("id")) in seen:
                continue
            when = _as_utc(message["timestamp"])
            if high is not None and when <= high:
                continue
            if sent_at is not None and when <= sent_at:
                continue
            candidates.append(message)
        return candidates

    async def _draft_reply(self, lead: Lead, client_message: str) -> str | None:
        if not self.profile:
            return None
        job = lead.meta.get("job") or {}
        try:
            data = await asyncio.to_thread(
                self.llm.draft_reply,
                self.profile,
                json_safe(dict(job)),
                client_message,
                source=lead.source,
                lead_id=lead.id,
            )
        except Exception as exc:  # noqa: BLE001
            logger.info(
                "no pude redactar la respuesta lead=%s tipo=%s",
                lead.id,
                type(exc).__name__,
            )
            return None
        reply = data.get("reply") if isinstance(data, dict) else None
        text = str(reply).strip() if reply else ""
        return text or None

    async def _notify_client_reply(self, lead: Lead, message: dict) -> None:
        text = str(message.get("text") or "").strip()
        if not text:
            return
        title = lead.title or "Propuesta"
        url = lead.meta.get("room_url") or lead.url
        url_buttons = [("Abrir en Upwork", url)] if url else None
        await self.notifier.send(
            f"💬 *{title}*\n\nEl cliente respondió:\n{text}",
            url_buttons=url_buttons,
        )
        draft = await self._draft_reply(lead, text)
        if draft:
            await self.notifier.send(f"```\n{draft}\n```")
        self.db.set_outcome(lead, "replied", source="auto", when=self.clock())

    def _reply_poll_order(self, lead: Lead) -> tuple:
        polled = _meta_time(lead.meta.get("client_replies_polled_at"))
        sent_at = (
            _as_utc(lead.sent_at) if lead.sent_at else datetime.min.replace(tzinfo=UTC)
        )
        if polled is None:
            return (0, datetime.min.replace(tzinfo=UTC), sent_at)
        return (1, polled, sent_at)

    async def poll_client_replies(self, *, force: bool = False) -> int:
        """Revisa las salas de propuestas enviadas y avisa respuestas nuevas.

        Nunca escribe en Upwork. Devuelve cuántos leads recibieron tarjeta.
        """
        if not self.settings.client_replies_enabled:
            return 0
        now = self.clock()
        interval = timedelta(minutes=self.settings.client_replies_poll_minutes)
        last_poll = _meta_time(self.db.get_kv(_CLIENT_REPLIES_LAST_POLL))
        if not force and last_poll is not None and now - last_poll < interval:
            return 0
        cutoff = now - timedelta(days=_CLIENT_REPLY_MAX_AGE_DAYS)
        candidates: list[tuple[Lead, str]] = []
        for lead in self.db.list_leads(status="sent"):
            if lead.source != "upwork" or lead.sent_at is None:
                continue
            if _as_utc(lead.sent_at) < cutoff:
                continue
            proposal_id = lead.meta.get("proposal_id") or lead.meta.get("room_id")
            if not proposal_id:
                continue
            candidates.append((lead, str(proposal_id)))
        candidates.sort(key=lambda item: self._reply_poll_order(item[0]))
        cap = self.settings.client_replies_max_rooms_per_tick
        carded = 0
        for lead, proposal_id in candidates[:cap]:
            try:
                messages = await self.upwork.get_room(proposal_id)
            except UpworkAuthError:
                raise
            except UpworkError as exc:
                logger.info(
                    "sala de propuesta no disponible lead=%s tipo=%s",
                    lead.id,
                    type(exc).__name__,
                )
                lead.meta["client_replies_polled_at"] = now.isoformat()
                self.db.update_lead(lead)
                continue
            lead.meta["client_replies_polled_at"] = now.isoformat()
            self.db.update_lead(lead)
            if not messages:
                continue
            ordered = self._timed_reply_messages(lead, messages)
            if not ordered:
                continue
            high, seen = self._reply_seen_state(lead)
            own = self._own_identities(lead, ordered)
            if not own:
                self._log_missing_identity(lead, ordered)
                continue
            new_messages = self._client_reply_candidates(lead, ordered, own, high, seen)
            if not new_messages:
                self._advance_reply_seen(lead, ordered, high, seen)
                continue
            await self._notify_client_reply(lead, new_messages[-1])
            carded += 1
            self._advance_reply_seen(lead, ordered, high, seen)
        self.db.set_kv(_CLIENT_REPLIES_LAST_POLL, now.isoformat())
        return carded

    def mark_no_response(self) -> int:
        cutoff = self.clock() - timedelta(days=14)
        changed = 0
        for lead in self.db.list_leads(status="sent"):
            if lead.outcome != "none" or lead.sent_at is None:
                continue
            if lead.sent_at <= cutoff and self._apply_outcome(
                lead, "no_response", "auto"
            ):
                changed += 1
        return changed

    def set_outcome_manual(self, lead_id: int, value: str) -> Lead:
        lead = self.db.get_lead(lead_id)
        if lead is None:
            raise ServiceError(self._t("lead inexistente", "lead does not exist"))
        outcome = normalize_outcome(value)
        if outcome is None or outcome not in OUTCOMES:
            raise ServiceError(
                self._t(
                    "resultado no válido; usa viewed, replied, interview, offer, "
                    "hired, declined o no_response",
                    "invalid outcome; use viewed, replied, interview, offer, "
                    "hired, declined or no_response",
                )
            )
        if lead.status != "sent":
            raise ServiceError(
                self._t(
                    "solo las propuestas enviadas pueden tener resultado",
                    "only sent proposals can have an outcome",
                )
            )
        if outcome == lead.outcome:
            return lead
        if outcome_rank(outcome) < outcome_rank(lead.outcome):
            raise ServiceError(
                self._t(
                    "el resultado no puede retroceder",
                    "the outcome cannot move backwards",
                )
            )
        self.db.set_outcome(lead, outcome, source="owner", when=self.clock())
        return lead

    def report(self, *, days: int = 28) -> str:
        return render_report(
            self.db,
            days=days,
            now=self.clock(),
            language=self.settings.ui_language,
        )

    async def _notify_local_limit(self, exc: LocalRateLimit) -> None:
        logger.warning("limite local retry_after=%.0f s", exc.retry_after)
        await self.notifier.send(
            self._t(
                "límite local, reintenta en {seconds:.0f} s.",
                "local limit, retry in {seconds:.0f} s.",
                seconds=exc.retry_after,
            )
        )

    async def notify_auth_once(self) -> None:
        if self.db.get_kv("auth_notified") == "1":
            return
        self.db.set_kv("auth_notified", "1")
        await self.notifier.send(
            "La sesión de Upwork venció y no se pudo renovar sola. "
            "Hay que volver a iniciar sesión con `ronin upwork-login`. "
            "Mientras tanto no busco ni envío nada en Upwork."
        )

    async def notify_score_unavailable_once(self) -> None:
        if self.db.get_kv("score_unavailable_notified") == "1":
            return
        self.db.set_kv("score_unavailable_notified", "1")
        await self.notifier.send(
            "No hay modelo disponible para puntuar; reintento en la próxima búsqueda."
        )

    async def notify_org_uid_once(self) -> None:
        if self.db.get_kv("org_uid_notified") == "1":
            return
        self.db.set_kv("org_uid_notified", "1")
        await self.notifier.send(
            "No pude elegir una única cuenta TALENT en Upwork. Define "
            "upwork.org_uid en ronin.yaml y vuelvo a intentarlo."
        )

    def status_text(self) -> str:
        today = self._today()
        sent_today = self.db.sent_count_on(today)
        start = today.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        used = self.db.connects_used_between(start, today)
        paused = self.db.get_kv("paused") == "1"
        by_source = self.db.sent_by_source_on(today)
        email_status = (
            self._t("configurado", "configured")
            if self.settings.email_configured
            else self._t("no configurado", "not configured")
        )
        lines = [
            self._t("Modo:", "Mode:") + f" {self.settings.mode}",
            self._t("Enviadas hoy:", "Sent today:") + f" {sent_today}",
            self._t("Email:", "Email:") + f" {email_status}",
        ]
        if by_source:
            detail = ", ".join(
                f"{SOURCE_LABELS.get(name, name)}: {count}"
                for name, count in by_source.items()
            )
            lines.append(
                self._t("Enviadas hoy por fuente:", "Sent today by source:")
                + f" {detail}"
            )
        else:
            lines.append(
                self._t(
                    "Enviadas hoy por fuente: ninguna", "Sent today by source: none"
                )
            )
        lines.extend(
            [
                self._t("Connects este mes:", "Connects this month:") + f" {used}",
                self._t("Pausado:", "Paused:")
                + f" {self._t('sí', 'yes') if paused else self._t('no', 'no')}",
            ]
        )
        config = self._lane_config()
        if config.get("enabled"):
            lane_open, lane_reason, lane_state = self._lane_state()
            lane_status = (
                self._t("abierto", "open")
                if lane_open
                else self._t("cerrado", "closed")
                + f" ({self._lane_reason_text(lane_reason)})"
            )
            lines.extend(
                [
                    self._t("Carril reputación:", "Reputation lane:")
                    + f" {lane_status}",
                    self._t(
                        "Carril reputación enviadas esta semana:",
                        "Reputation lane sent this week:",
                    )
                    + f" {lane_state['sent_week']}/{config.get('per_week')}",
                    self._t(
                        "Carril reputación Connects este mes:",
                        "Reputation lane Connects this month:",
                    )
                    + " "
                    + f"{lane_state['connects_month']}/"
                    + f"{config.get('connects_per_month')}",
                    self._t(
                        "Carril reputación contrataciones:",
                        "Reputation lane hires:",
                    )
                    + f" {lane_state['hired']}/{config.get('until_hired')}",
                ]
            )
        return "\n".join(lines)

    def set_paused(self, paused: bool) -> None:
        self.db.set_kv("paused", "1" if paused else "0")
        if not paused:
            self.db.set_kv("stop_loss_base", str(self.db.proposal_count()))


__all__ = [
    "AlreadyApplied",
    "LimitRefused",
    "RoninService",
    "ServiceError",
    "extract_upwork_job_id",
]
