"""Constructor, avisos comunes y la clase que une las partes del servicio."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Iterator
from datetime import datetime, timedelta
from itertools import islice
from typing import Any
from zoneinfo import ZoneInfo

from ..config import (
    Rubric,
    Settings,
    load_portfolio,
    load_profile,
    load_search_defaults,
    load_searches,
    load_sources,
)
from ..crypto import Crypto
from ..db import Database
from ..errors import english
from ..http import Http
from ..i18n import localized, tr
from ..llm import LlmClient, LlmError, LlmUnavailable, ProfileError
from ..models import Lead, utcnow
from ..notifier import Notifier
from ..portals.base import (
    Capability,
    Notice,
    Portal,
    PortalError,
    PortalInfo,
    PortalRateLimited,
)
from ..portals.registry import (
    PortalRegistry,
    check_llm_keys,
    check_search_portals,
    load_registry,
    switched_off,
)
from ..portals.upwork.client import LocalRateLimit, UpworkClient
from ..reading import is_there
from ..rules.links import Site
from .cards import CardsMixin
from .common import (
    SCORE_NOTICE_GAP,
    _lead_kwargs,
    _sha,
    limit_wait,
    logger,
    portal_guard,
)
from .confirm import ConfirmMixin
from .conversation import ConversationMixin
from .drafting import DraftingMixin
from .edits import EditsMixin
from .email_apply import EmailApplyMixin
from .followups import FollowupsMixin
from .holds import HoldsMixin
from .ingest import IngestMixin
from .invitations import InvitationsMixin
from .lane import LaneMixin
from .outcomes import OutcomesMixin
from .portal_failures import PortalFailuresMixin
from .portal_send import PortalSendMixin, _without_secrets
from .prepare import PrepareMixin
from .replies import RepliesMixin
from .report import ReportMixin
from .searches import SearchesMixin


def _checked_notice(notice: object) -> Notice | None:
    """El aviso que armó el portal; si no es un `Notice` con textos, un error."""
    if notice is None:
        return None
    if not isinstance(notice, Notice) or not all(
        isinstance(text, str) for text in (notice.key, notice.es, notice.en)
    ):
        raise TypeError("notice() no devolvió un aviso")
    return notice


_MAX_OTHER_IDS = 50
_MAX_ID_LENGTH = 200
"""Lo más que se acepta de `other_job_ids()`: van todos en una consulta."""

_LOOKUP_ORDER = (
    "sent",
    "sending",
    "send_unknown",
    "preview_ready",
    "carded",
    "digest",
    "scored",
    "failed",
    "discarded",
    "error",
    "new",
)
"""Qué lead manda cuando un aviso tiene más de uno.

Los que se vuelven a puntuar van al final: uno descartado no revive por su doble.
"""


class RoninService(
    IngestMixin,
    LaneMixin,
    DraftingMixin,
    CardsMixin,
    HoldsMixin,
    SearchesMixin,
    InvitationsMixin,
    PrepareMixin,
    EmailApplyMixin,
    PortalSendMixin,
    PortalFailuresMixin,
    ConfirmMixin,
    EditsMixin,
    FollowupsMixin,
    ConversationMixin,
    OutcomesMixin,
    RepliesMixin,
    ReportMixin,
):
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
        portals: PortalRegistry | None = None,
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
        self._sends = 0
        self._search_resuming = False
        self._search_waiting = False
        self._search_retries: dict[str, datetime] = {}
        self.search_defaults = load_search_defaults(
            settings.config_dir / "searches.yaml"
        )
        self.searches = load_searches(settings.config_dir / "searches.yaml")
        self.sources = load_sources(settings.config_dir / "searches.yaml")
        self.portals = portals if portals is not None else load_registry(self.sources)
        check_search_portals(self.searches, self.portals, self.sources)
        check_llm_keys(settings, self.portals)
        self.last_search_summary: str | None = None
        self.search_worth_telling = False
        self.last_search_note: str | None = None
        self.portfolio = load_portfolio(settings.config_dir / "portfolio.yaml")
        self.profile = ""
        if is_there(settings.profile_path):
            self.profile = load_profile(settings.profile_path)

    def _t(self, es: str, en: str, **values: object) -> str:
        return tr(self.settings, es, en, **values)

    def _shown(self, value: object) -> str:
        """Un error o un texto fijo en el idioma del dueño."""
        return localized(self.settings, value)

    def known_lead(self, source: str, job_id: str) -> Lead | None:
        """El lead de ese aviso, aunque se haya guardado con otro de sus ids."""
        return next(iter(self._leads_of_job(source, job_id)), None)

    def _leads_of_job(self, source: str, job_id: str) -> list[Lead]:
        """Los leads de un aviso; primero el que manda.

        Puede haber más de uno si se guardaron antes de reconocer sus otros ids. Manda
        el enviado o en envío, y después el más avanzado (`_LOOKUP_ORDER`).
        """
        others = self._other_job_ids(source, job_id)
        if not others:
            lead = self.db.find_lead(source, job_id)
            return [lead] if lead is not None else []
        return sorted(
            self.db.find_leads(source, (job_id, *others)),
            key=lambda lead: (
                _LOOKUP_ORDER.index(lead.status),
                not lead.meta.get("invited"),
                lead.job_id != job_id,
            ),
        )

    def _other_job_ids(self, source: str, job_id: str) -> tuple[str, ...]:
        portal = self.portals.get(source)
        if portal is None:
            return ()
        try:
            with portal_guard():
                given = portal.other_job_ids(job_id)
                if isinstance(given, str):
                    raise TypeError("other_job_ids() devolvió un solo texto")
                others = tuple(islice(given, _MAX_OTHER_IDS + 1))
                if not all(isinstance(item, str) for item in others):
                    raise TypeError("other_job_ids() solo puede tener textos")
                if len(others) > _MAX_OTHER_IDS or any(
                    len(item) > _MAX_ID_LENGTH for item in others
                ):
                    raise ValueError("other_job_ids() devolvió demasiado")
                for item in others:
                    item.encode()  # SQLite no acepta lo que no es UTF-8.
        except Exception as exc:  # noqa: BLE001
            self._log_unusable(source, "other_job_ids", exc)
            return ()
        return others

    def portal_in_use(self, name: str) -> bool:
        """True si el dueño lo habilitó o le escribió una búsqueda, y no lo apagó.

        La demo no tiene config de portales y los muestra todos.
        """
        return self.settings.demo or self.portals.in_use(
            name, self.sources, self.searches
        )

    def _saved_searches_off(self, name: str) -> bool:
        """True si el dueño apagó con `enabled: false` un portal de búsquedas guardadas.

        Lo que pida sobre un lead suyo se hace igual, pero nada sale solo.
        """
        capabilities = self.portals.traits(name).capabilities
        return Capability.SAVED_SEARCHES in capabilities and switched_off(
            self.sources, name
        )

    def _portals_in_use(self, capability: Capability) -> list[str]:
        return [
            name
            for name in self.portals.names_with(capability)
            if self.portal_in_use(name)
        ]

    def _portal_followed(self, name: str) -> bool:
        """True si está en uso o se envió algo por él, aunque ya no se busque ahí."""
        return self.portal_in_use(name) or any(
            lead.source == name for lead in self.db.list_leads(status="sent")
        )

    def link_labels(self) -> list[str]:
        """Los portales en uso de los que se puede leer un enlace pegado."""
        return [
            self.portals.label(name)
            for name in self._portals_in_use(Capability.FETCH_JOB)
        ]

    def search_commands(self) -> list[str]:
        """Los portales en uso que se buscan con un comando propio."""
        return [
            name for name in self.portals.search_names() if self.portal_in_use(name)
        ]

    def _signals_site(self) -> str:
        """El portal en uso que trae historial del cliente, por su nombre visible."""
        for portal in self.portals:
            if portal.info.client_signals and self.portal_in_use(portal.info.name):
                return portal.info.label
        return ""

    def _own_portal(self, source: str) -> PortalInfo | None:
        """El portal por el que se envía un lead; None si se postula por fuera."""
        if self.portals.applies_outside(source):
            return None
        return self.portals.info(source)

    def _site_label(self, source: str) -> str:
        """El portal que se nombra en los textos de un lead.

        Un lead que se postula por fuera del portal usa el nombre del portal en
        uso con historial del cliente, y ninguno si no hay.
        """
        own = self._own_portal(source)
        return own.label if own is not None else self._signals_site()

    def _site(self, source: str) -> Site:
        own = self._own_portal(source)
        hosts = own.letter_hosts if own is not None else self.portals.letter_hosts()
        return Site(self._site_label(source), hosts)

    def _llm_kwargs(self, func: Any, lead: Lead) -> dict[str, Any]:
        return _lead_kwargs(
            func,
            lead,
            site=self._site_label(lead.source),
            posting_rules=self._posting_rules(lead.source),
        )

    async def _audited_llm(
        self, step: str, action: str, func: Any, *args: Any, lead: Lead, **kwargs: Any
    ) -> tuple[dict, str | None]:
        """Llama al LLM y audita con el proveedor usado.

        Devuelve los datos y el proveedor de respaldo, si contestó uno.
        """
        used: str | None = None

        # El cliente guarda el proveedor por hilo: se lee en el mismo de la llamada.
        def call() -> tuple[dict, str | None]:
            nonlocal used
            try:
                data = func(*args, **kwargs, **self._llm_kwargs(func, lead))
            finally:
                used = getattr(self.llm, "last_provider", None)
            fallback = getattr(self.llm, "last_fallback_provider", None)
            used = used or fallback
            return data, fallback

        def audit(outcome: str) -> None:
            # Si no se llamó a ninguno (falta el perfil o la fuente), el que tocaba.
            first = self.settings.llm_plan().step(step).targets[0].provider
            self.db.audit(
                tool=used or first.name,
                action=action,
                args_hash=_sha(f"{lead.job_id}:{action}"),
                outcome=outcome,
                lead_id=lead.id,
            )

        try:
            result = await asyncio.to_thread(call)
        except LlmError:
            audit("error")
            raise
        audit("ok")
        return result

    def _today(self) -> datetime:
        tz = ZoneInfo(self.settings.timezone)
        return self.clock().astimezone(tz)

    async def _notify_local_limit(self, exc: LocalRateLimit) -> None:
        logger.warning("limite local retry_after=%.0f s", exc.retry_after)
        await self.notifier.send(
            self._t(
                "límite local, reintenta en {seconds:.0f} s.",
                "local limit, retry in {seconds:.0f} s.",
                seconds=exc.retry_after,
            )
        )

    async def notify_portal_problem(
        self, exc: PortalError, *, always: bool = False
    ) -> bool:
        """Avisa una sola vez lo que el portal necesita del dueño, si algo.

        Con `always` contesta a algo que el dueño acaba de pedir: avisa aunque ya
        lo haya dicho o el portal no esté en uso, y si el portal no tiene un aviso va
        el texto del error. Devuelve si había algo que decir.
        """
        name = exc.portal
        if self.portals.get(name) is None:
            return False
        portal = self._portal(name)
        notice = None
        try:
            with portal_guard():
                notice = _checked_notice(portal.notice(exc))
        except Exception as failure:  # noqa: BLE001
            logger.warning(
                "aviso del portal %s falló: %s", name, type(failure).__name__
            )
        if notice is None:
            if always:
                text = PortalSendMixin._portal_error_text(portal, exc)
                await self.notifier.send(f"{portal.info.label}: {text}")
            return always
        if always or self._portal_followed(name):
            await self._send_notice(portal, notice, exc, always=always)
        return True

    async def _send_notice(
        self, portal: Portal, notice: Notice, exc: PortalError, *, always: bool = False
    ) -> None:
        store = portal.ctx.store
        if store.get(notice.key) == "1" and not always:
            return
        store.set(notice.key, "1")
        until = self._until_text(exc)
        text = _without_secrets(portal, self._t(notice.es, notice.en))
        await self.notifier.send(text.replace("{until}", until))

    def _until_text(self, exc: PortalError) -> str:
        """La hora en que termina la espera de `exc`, o `--:--` si no se sabe."""
        wait = limit_wait(exc) if isinstance(exc, PortalRateLimited) else 0.0
        try:
            until = self._today() + timedelta(seconds=wait)
        except (OverflowError, TypeError):
            return "--:--"
        return until.strftime("%H:%M")

    def _told_recently(self, key: str) -> bool:
        told_at = self.db.get_kv(key)
        return bool(told_at) and (
            self.clock() - datetime.fromisoformat(told_at) < SCORE_NOTICE_GAP
        )

    async def notify_score_unavailable_once(self, exc: Exception) -> None:
        profile = isinstance(exc, ProfileError)
        mark = "profile" if profile else "1"
        if self.db.get_kv("score_unavailable_notified") == mark:
            return
        if not profile:
            # Un acierto entre dos cortes borra la marca, pero no la hora.
            if self._told_recently("score_unavailable_told_at"):
                return
            self.db.set_kv("score_unavailable_told_at", self.clock().isoformat())
        self.db.set_kv("score_unavailable_notified", mark)
        # Con respaldos `exc` es solo el fallo del último proveedor.
        explain = profile or (
            isinstance(exc, LlmUnavailable) and not self.settings.llm_fallback
        )
        cause = (
            self._t(f"No puedo puntuar: {exc}", f"I cannot score: {english(exc)}")
            if explain
            else self._t(
                "No hay modelo disponible para puntuar",
                "No model is available to score",
            )
        )
        await self.notifier.send(
            cause
            + self._t(
                "; reintento en la próxima búsqueda.",
                "; I will retry on the next search.",
            )
        )

    @contextlib.contextmanager
    def _sending(self) -> Iterator[None]:
        """Rodea la llamada que envía, para que `/pausa` diga si hay una en curso."""
        self._sends += 1
        try:
            yield
        finally:
            self._sends -= 1

    @property
    def send_in_progress(self) -> bool:
        return self._sends > 0

    def set_paused(self, paused: bool) -> None:
        self.db.set_kv("paused", "1" if paused else "0")
        if not paused:
            self._restart_stop_loss()
