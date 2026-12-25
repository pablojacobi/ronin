"""Contrato de un portal: datos, contexto, métodos por capacidad y errores.

Un portal lee avisos de un sitio y, si puede, envía propuestas. El núcleo decide
qué se envía y cuándo; un portal nunca envía por su cuenta.

SEARCH y SAVED_SEARCHES son las dos formas de buscar: el portal que decide solo qué
trae, y el que corre las búsquedas que el dueño escribe en `searches:`.
"""

from __future__ import annotations

import math
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, ClassVar

from ..errors import BilingualError
from ..http import Http
from ..models import Lead
from ..pricing import decide_amount

RawJob = dict[str, Any]


class Capability(StrEnum):
    SEARCH = "search"
    SAVED_SEARCHES = "saved_searches"
    QUERY = "query"
    FETCH_JOB = "fetch_job"
    INVITATIONS = "invitations"
    SUBMIT = "submit"
    OUTCOMES = "outcomes"
    REPLIES = "replies"
    LOGIN = "login"


CAPABILITY_METHODS: dict[Capability, tuple[str, ...]] = {
    Capability.SEARCH: ("fetch",),
    Capability.SAVED_SEARCHES: ("search_run",),
    Capability.QUERY: ("query",),
    Capability.FETCH_JOB: ("job_id_from_url", "get_job"),
    Capability.INVITATIONS: ("invitations",),
    Capability.SUBMIT: ("prepare", "confirm"),
    Capability.OUTCOMES: ("outcomes",),
    Capability.REPLIES: ("replies",),
    Capability.LOGIN: ("login",),
}


AUTH_NOTIFIED_KEY = "auth_notified"
"""Clave de `ctx.store` del aviso de sesión. El núcleo la baja tras una búsqueda."""


class PortalError(BilingualError):
    """Base de los errores de un portal: `PortalError(español, inglés)`.

    El inglés es opcional; sin él, el mismo texto sirve para los dos idiomas. El
    mensaje llega al dueño y a `last_error`. El núcleo le quita los secretos del
    portal y los datos de contacto; no va al log ni a la auditoría.

    Fuera de `confirm()` solo dice que la operación falló, con dos excepciones:
    `PortalJobClosed` en `prepare()` descarta el lead, y `before_confirm()` explica las
    suyas. En `confirm()` el tipo decide el estado del lead: `PortalAuthNeeded`,
    `PortalRateLimited`, `PortalJobClosed`, `PortalRejected` y `PortalPolicyRefused`
    aseguran que no se envió nada, y el lead queda en `failed`. Con cualquier otra
    excepción queda en `send_unknown`.

    Un problema que dura se avisa una vez cada 24 horas. `code` separa dos problemas del
    mismo tipo, como «sin servicio» y «cuenta bloqueada»: cada uno tiene su aviso.
    """

    portal: str = ""
    """Nombre del portal que falló. Si el portal no lo pone, lo pone el núcleo."""
    code: str | None = None

    def __init__(
        self, message: object = "", en: str = "", *, code: str | None = None
    ) -> None:
        super().__init__(message, en)
        if code is not None:
            self.code = code


class PortalAuthNeeded(PortalError):
    """Falta la sesión o el token, o el dueño debe arreglarlo. Ver `Portal.notice`."""


def known_wait(value: object) -> float | None:
    """Los segundos de una espera, también escritos como texto, o None si no se sabe."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        seconds = float(value)
    except (OverflowError, ValueError):
        return None
    return max(0.0, seconds) if math.isfinite(seconds) else None


class PortalRateLimited(PortalError):
    """El portal pide esperar `wait_seconds` y no ejecutó la petición.

    Un número escrito como texto vale igual. Cualquier otra cosa queda en None: no se
    sabe cuánto esperar, y lo que se cortó lo toma la próxima búsqueda programada.

    En `confirm()` se usa solo si consta que el envío no salió. Si el portal
    limita después de recibirlo, corresponde `PortalResultUnknown`.
    """

    local: bool = False
    """El tope es de Ronin, que no llegó a llamar al portal."""

    def __init__(
        self,
        message: str,
        en: str = "",
        *,
        wait_seconds: float | str | None,
        code: str | None = None,
    ) -> None:
        super().__init__(message, en, code=code)
        self.wait_seconds = known_wait(wait_seconds)


class PortalJobClosed(PortalError):
    """El aviso está cerrado, es privado o ya no existe.

    En `prepare()` descarta el lead; en `before_confirm()` y `confirm()` lo deja en
    `failed`.
    """


class PortalRejected(PortalError):
    """El portal rechazó la petición y no la ejecutó.

    `code` es el código del portal. `notice` reemplaza el aviso al dueño cuando lo
    que falló no fue el envío mismo, sino un paso previo; puede ser un
    `BilingualText`.
    """

    def __init__(
        self,
        message: str,
        en: str = "",
        *,
        code: str | None = None,
        notice: str | None = None,
    ) -> None:
        super().__init__(message, en, code=code)
        self.notice = notice


class PortalResultUnknown(PortalError):
    """No se sabe si el envío salió. Se concilia a mano y nunca se reintenta."""


class PortalPolicyRefused(PortalError):
    """La petición va contra las reglas del portal; repetirla no sirve."""


@dataclass(frozen=True)
class Notice:
    """Aviso al dueño que se manda una sola vez mientras el problema siga."""

    key: str
    """Clave de `ctx.store` que lo marca con `1`. Con `0` se vuelve a avisar."""
    es: str
    en: str
    """Los textos pueden usar `{until}`: la hora local en que termina la espera."""


@dataclass(frozen=True)
class SubmitInfo:
    """Cómo se nombra y se limita el envío de un portal con SUBMIT."""

    name: str = ""
    """Nombre corto para los avisos de envío. Vacío: `PortalInfo.label`."""
    noun: str = "propuesta"
    noun_en: str = "proposal"
    masculine: bool = False
    """Género de `noun`: «el bid» o «la propuesta»."""
    enabled_key: str = "send_enabled"
    """Clave de su sección de `searches.yaml` que enciende el envío con `true`.

    Esta clave y las de los topes no pueden repetirse ni ser del núcleo
    (`CORE_CONFIG_KEYS`): el registro rechaza el portal.
    """
    per_day_key: str = "send_per_day"
    per_month_key: str = "send_per_month"
    per_day: int = 2
    """Tope diario si la config no trae otro."""
    per_month: int = 6
    receipt_key: str = "receipt"
    """Clave de `lead.meta` donde queda lo que devuelve `confirm()`.

    No puede ser del núcleo (`CORE_META_KEYS`), `period_days` ni `bid_count`.
    """
    prepare_seconds: float = 60.0
    """Tope de `prepare()` y de `before_confirm()`, cada uno por su cuenta.

    Pasarlo es un fallo normal: no se envió nada.
    """
    confirm_seconds: float = 120.0
    """Tope de `confirm()`. Pasarlo deja el lead en `send_unknown`.

    Los topes solo cortan en un `await`: el código síncrono que bloquea no se puede
    interrumpir y detiene a todo el bot mientras corre.
    """


@dataclass(frozen=True)
class PortalInfo:
    """Datos de un portal. Solo `name` y `label` son obligatorios.

    Los rasgos tienen un valor neutro: un portal sin ninguno declarado lee avisos y
    el dueño postula por correo o a mano.
    """

    name: str
    """Se guarda en `leads.source` y es el comando del bot. No se cambia nunca.

    No puede ser un comando, una fuente, un archivo `.env` ni una clave de la vista
    previa del núcleo (`CORE_PREVIEW_KEYS`).
    """
    label: str
    homepage: str = ""
    hosts: tuple[str, ...] = ()
    """Dominios de sus avisos, para reconocer un enlace pegado."""
    attribution: str = ""
    """Línea que el portal exige mostrar en cada tarjeta.

    Con palabras de un idioma, conviene un `BilingualText`.
    """
    capabilities: frozenset[Capability] = frozenset()
    config_help: str = ""
    """Claves propias que acepta en `searches.yaml`, en una línea, para leer.

    Con palabras de un idioma, conviene un `BilingualText`.
    """
    config_keys: Mapping[str, str] = field(default_factory=dict)
    """Las mismas claves con su tipo, para el setup y `ronin check`.

    El tipo es uno de `CONFIG_KINDS`. Sin declararlas, no se revisan.
    """
    secrets: tuple[str, ...] = ()
    """Variables que lee de `<name>.env`. Para enviar tienen que estar todas."""

    submit: SubmitInfo = SubmitInfo()
    """Solo cuenta si declara SUBMIT."""
    card_only: bool = False
    """Sus avisos no suelen traer correo: no se avisa que no hubo envío automático."""

    posting_rules: bool = False
    """La carta sigue las reglas del sitio.

    El modelo devuelve la palabra pedida al inicio, los datos que pide el aviso, la
    experiencia central y las horas; el núcleo las revisa y puede retener la carta.
    También agrega los enlaces propios que el sitio admite.
    """
    max_words: int = 0
    """Tope de palabras de la carta. Con 0 vale el del núcleo."""
    client_signals: bool = False
    """El aviso trae el historial del cliente y el tramo de propuestas.

    Con esto se puntúan el cliente y la competencia, y se retiene un aviso lleno o
    con un cliente bajo el mínimo.
    """
    proposal_extras: bool = False
    """La propuesta admite hitos de pago y muestras del portafolio."""
    daily_searches: int = 0
    """Cuota diaria de consultas de búsqueda, para mostrarla en `/estado`."""
    auto_prepare: bool = False
    """El núcleo prepara solo la vista previa de los mejores avisos."""
    letter_hosts: tuple[str, ...] = ()
    """Dominios que puede nombrar la carta de un lead que se envía por este portal.

    La de un lead que se postula por fuera, por correo o a mano, puede nombrar los
    de todos los portales.
    """
    research_blocked_hosts: tuple[str, ...] = ()
    """Dominios que la búsqueda web del modelo no puede abrir."""


CONFIG_KINDS: Mapping[str, tuple[type, ...]] = {
    "bool": (bool,),
    "number": (int, float),
    "text": (str,),
    "texts": (list,),
    "map": (dict,),
}
"""Tipos de una clave de config. `texts` es una lista de textos."""


def _nothing(new_found: int, errors: int, exc: PortalError | None = None) -> None:
    pass


@dataclass(frozen=True)
class SearchBatch:
    """Lo que trajo una búsqueda."""

    label: str
    rows: Sequence[RawJob]
    """Con FETCH_JOB bastan resúmenes: el núcleo pide el detalle con `get_job()` a
    los que no conoce."""
    finish: Callable[[int, int, PortalError | None], None] = _nothing
    """`finish(new_found, errors, exc)`: el núcleo la llama al terminar de revisarla.

    Lleva cuántos avisos nuevos hubo, cuántos errores (el de `failed` incluido) y el
    `PortalRateLimited` o `PortalAuthNeeded` que cortó la revisión, o None. Con `exc`
    no se pide otra búsqueda. Aquí el portal guarda hasta dónde llegó. No se llama si
    la revisión termina en un error inesperado o cancelada.
    """
    name: str | None = None
    payment_verified: bool = False
    """La búsqueda solo pide clientes con el pago verificado."""
    proposals_max: int | None = None
    """Sobre este número de propuestas el aviso no se revisa."""
    failed: bool = False
    """No se pudo leer. Cuenta como error y las demás siguen."""


class SearchRun:
    """Una corrida de las búsquedas guardadas de un portal."""

    skipped: int = 0
    """Búsquedas que quedaron fuera por la cuota del portal.

    El núcleo la lee antes de la primera búsqueda: tiene que estar puesta al crearla.
    """

    def batches(self) -> AsyncIterator[SearchBatch]:
        """Una búsqueda por vez; consulta la siguiente después de `finish()`.

        Una búsqueda que no se pudo leer va con `failed`. `PortalRateLimited` y
        `PortalAuthNeeded` cortan la corrida: antes de lanzarlos hay que guardar lo que
        haga falta para retomarla. Cada una tiene `PORTAL_CALL_TIMEOUT_SECONDS`
        (`service/common.py`), que solo corta en un `await`.
        """
        raise NotImplementedError


class PortalStore:
    """Pares clave-valor persistentes que solo ve un portal."""

    def __init__(
        self,
        name: str,
        *,
        get: Callable[[str], str | None],
        set: Callable[[str, str], None],
        legacy: Mapping[str, str] | None = None,
        prefix: str | None = None,
    ) -> None:
        self._prefix = f"portal:{name}:" if prefix is None else prefix
        self._get = get
        self._set = set
        self._legacy = legacy or {}

    def get(self, key: str, default: str | None = None) -> str | None:
        value = self._get(self._prefix + key)
        if value is None and key in self._legacy:
            value = self._get(self._legacy[key])
        return default if value is None else value

    def set(self, key: str, value: str) -> None:
        self._set(self._prefix + key, value)


@dataclass(frozen=True)
class PortalContext:
    """Todo lo que un portal recibe del núcleo. Nunca el servicio ni la base."""

    config: Mapping[str, Any]
    """Copia de su sección de `sources` en `searches.yaml`.

    Con SAVED_SEARCHES trae además `searches`, las búsquedas de este portal, y
    `defaults`, los valores comunes.
    """
    secrets: Mapping[str, str] = field(repr=False)
    """Las variables que declaró en `info.secrets` y tienen valor."""
    http: Http
    clock: Callable[[], datetime]
    store: PortalStore
    session_path: Path | None = None
    """Archivo donde LOGIN guarda la sesión: `<name>-oauth.json` en los datos."""
    paced: bool = False
    """Corrida programada: conviene esperar entre consultas en vez de fallar."""
    interval_minutes: int | None = None
    """Cada cuánto busca el bot. None si busca a horas fijas."""
    ticks_per_day: int = 1
    """Búsquedas programadas por día, para repartir una cuota diaria."""
    client: Any = None
    """Cliente que el núcleo comparte con el portal mientras su envío no esté aquí."""
    language: str = "es"
    """`ui_language` del dueño, para lo que el portal le muestra en la terminal."""


class Portal:
    """Clase base. Un portal declara `info` e implementa lo que `capabilities` dice.

    Se crea una instancia por operación: lo que deba durar va en `ctx.store`.
    """

    info: ClassVar[PortalInfo]

    def __init__(self, ctx: PortalContext) -> None:
        self.ctx = ctx

    @classmethod
    def validate_config(cls, raw: Mapping[str, Any]) -> list[str]:
        """Problemas de su sección de config, sin red. Vacío si está bien.

        Cada uno puede ser un `BilingualText`, con su versión en inglés.

        Con SAVED_SEARCHES recibe también `searches` y `defaults`, como en
        `PortalContext.config`.
        """
        return []

    @classmethod
    def starter_searches(cls, keywords: Sequence[str]) -> dict[str, Any]:
        """Con SAVED_SEARCHES, lo que `ronin setup` escribe en `searches.yaml`.

        Trae `searches` y, si los usa, `defaults`.
        """
        return {"searches": [{"name": word, "query": word} for word in keywords]}

    @classmethod
    def session_status(cls, session_path: Path) -> tuple[bool, str, str]:
        """Con LOGIN: si hay una sesión guardada y su estado en español e inglés.

        Es para `ronin check`: sin red.
        """
        name = cls.info.name
        if session_path.exists():
            return True, f"{name}: sesión guardada", f"{name}: session saved"
        return False, f"{name}: sin sesión", f"{name}: no session"

    @classmethod
    def amount(
        cls,
        job: Mapping[str, Any],
        estimated_hours: float | None,
        pricing: Mapping[str, Any],
        *,
        rate_min: float,
        llm_amount: float | None = None,
        language: str = "es",
        lane: bool = False,
    ) -> tuple[int, str, bool]:
        """Monto en USD, su razón y si es un trabajo pequeño.

        Si falla o no da un número finito, la tarjeta sale sin monto y el lead no se
        envía solo.
        """
        return decide_amount(
            job,
            estimated_hours,
            pricing,
            rate_min=rate_min,
            llm_amount=llm_amount,
            language=language,
            lane=lane,
        )

    @classmethod
    def draft_meta(
        cls, job: Mapping[str, Any], estimated_hours: float | None
    ) -> dict[str, Any]:
        """Datos que se guardan en `lead.meta` con el borrador.

        La tarjeta muestra `period_days` y `bid_count` si están. Tiene que ser un dict
        de JSON sin claves del núcleo (`CORE_META_KEYS`): si falla o no se puede
        guardar, la tarjeta sale igual y el lead no se envía solo.
        """
        return {}

    @classmethod
    def other_job_ids(cls, job_id: str) -> Sequence[str]:
        """Las otras formas en que el sitio puede escribir el id de ese aviso.

        Es para un sitio que da el mismo aviso con más de un id: el núcleo busca el
        lead por todas y no crea otro. Son pocas y salen del id, sin red. Si falla, da
        más de 50 o una de más de 200 caracteres, solo se busca el id recibido.
        """
        return ()

    def notice(self, exc: PortalError) -> Notice | None:
        """Qué decirle al dueño, una sola vez, si `exc` necesita que haga algo."""
        if not isinstance(exc, PortalAuthNeeded):
            return None
        label = self.info.label
        return Notice(
            AUTH_NOTIFIED_KEY,
            f"{label} no aceptó la sesión o el token: revísalo. "
            f"Mientras tanto no busco en {label}.",
            f"{label} did not accept the session or token: check it. "
            f"Until then I will not search {label}.",
        )

    # SEARCH
    async def fetch(self) -> list[RawJob]:
        """Avisos para una búsqueda programada o el comando del portal.

        Cada aviso lleva `id` (estable: con el portal forma la clave para no
        repetirlo), `title`, `url` y `description` en texto plano; si los hay,
        `created_at` en ISO 8601, `job_type` y `budget`. El correo de postulación
        lo saca el núcleo de la descripción.

        El núcleo corta la búsqueda que pasa de `PORTAL_FETCH_TIMEOUT_SECONDS`
        (`service/searches.py`). Solo puede cortarla en un `await`.
        """
        raise NotImplementedError

    def prefilter(self, jobs: list[RawJob]) -> tuple[list[RawJob], int]:
        """Avisos que siguen y cuántos se descartan antes de puntuar.

        Es síncrono y bloquea al bot mientras corre: sin red ni esperas.
        """
        return jobs, 0

    # SAVED_SEARCHES
    def search_run(self, *, manual: bool = False, resume: bool = False) -> SearchRun:
        """Las búsquedas de `ctx.config["searches"]` que tocan ahora.

        Es síncrono y sin red. `manual` las pide todas, según la cuota. `resume` sigue
        la corrida que cortó un límite, donde quedó. El núcleo no recuerda cuál era:
        el portal guarda su ciclo en `ctx.store`, y sin uno guardado no hace nada.

        Para cargar un portal instalado no basta su búsqueda: también tiene que estar
        en `sources` con `enabled: true`.
        """
        raise NotImplementedError

    # QUERY
    async def query(self, text: str) -> SearchBatch:
        """Avisos para una búsqueda de texto libre."""
        raise NotImplementedError

    # FETCH_JOB
    def job_id_from_url(self, url: str) -> str | None:
        """Id del aviso de un enlace, o None si el enlace no es de un aviso."""
        raise NotImplementedError

    async def get_job(self, job_id: str) -> RawJob:
        """Detalle actual de un aviso. `PortalJobClosed` si ya no está abierto."""
        raise NotImplementedError

    # INVITATIONS
    def invitations(self) -> AsyncIterator[list[RawJob]]:
        """Páginas de avisos con invitación del cliente.

        `id` es el del aviso, sin el cual se ignora, e `invitation_id` el de la
        invitación. Lo demás es como en `fetch()`; con FETCH_JOB el núcleo pide además
        el detalle. Con `can_apply` en False se omite. Puede repetir las que ya dio.
        """
        raise NotImplementedError

    # SUBMIT
    async def prepare(self, lead: Lead, draft: str) -> dict[str, Any]:
        """Vista previa que el dueño confirma, sin enviar nada.

        Es un dict serializable a JSON: el núcleo le agrega `dry_run` y su nombre
        como marca, lo guarda con el lead, lo muestra y lo devuelve a `confirm()`.
        Muestra `amount`, `period_days`, `url` y `description` (sin ella, la carta)
        si están. `amount`, si viene, tiene que ser un número finito mayor que cero.

        `PortalJobClosed` descarta el lead. Cualquier otro error, o pasar de
        `SubmitInfo.prepare_seconds`, es un fallo y no se envió nada.

        En DRY RUN también se llama, y ahí pueden faltar los secretos.
        """
        raise NotImplementedError

    @classmethod
    def preview_lines(cls, preview: Mapping[str, Any], language: str) -> list[str]:
        """Líneas propias de la vista previa, después del monto y el plazo.

        Se llama en la clase, igual que `amount()` y `draft_meta()`: tiene que ser
        `classmethod` o `staticmethod`, y síncrono.
        """
        return []

    def key_parts(self, lead: Lead, preview: Mapping[str, Any]) -> tuple[Any, ...]:
        """Qué distingue este envío de otro del mismo aviso, además de su id.

        Es síncrono: el núcleo no lo espera.
        """
        return ()

    async def before_confirm(self, lead: Lead, preview: Mapping[str, Any]) -> None:
        """Revisa lo que haga falta antes de reservar el lead, sin enviar nada.

        Es opcional y tiene el mismo tope que `prepare()`. Aquí van las consultas
        previas al envío: si fallan, no gastan tope ni dejan dudas. Con un error que
        asegura que no se envió nada el lead queda en `failed`; con cualquier otro
        sigue en `preview_ready` y se puede confirmar de nuevo. `confirm()` corre en
        la misma instancia.
        """

    async def confirm(self, lead: Lead, preview: Mapping[str, Any]) -> dict[str, Any]:
        """Envía una vez lo que muestra la vista previa y devuelve el recibo.

        El núcleo ya revisó interruptor, pausa, topes y secretos, y reservó el
        lead. Nunca se llama dos veces por la misma reserva. Volver sin excepción
        significa enviado; el `id` del recibo se muestra al dueño. Si no consta que
        el envío no salió, lanza `PortalResultUnknown`. Pasar de
        `SubmitInfo.confirm_seconds` también deja el lead en `send_unknown`.
        """
        raise NotImplementedError

    # OUTCOMES
    def outcomes(self) -> AsyncIterator[list[dict[str, Any]]]:
        """Páginas con el estado de las propuestas enviadas.

        Cada una lleva `job_id`, `proposal_id`, `outcome` (uno de `models.OUTCOMES` o
        None si no cambió) y `viewed`, None si el portal no lo dice. El núcleo guarda
        `proposal_id` en `lead.meta`, y con eso empieza a pedir `replies()`.
        """
        raise NotImplementedError

    # REPLIES
    async def replies(self, lead: Lead) -> list[dict[str, Any]]:
        """Mensajes de la conversación con el cliente, en cualquier orden.

        Cada uno lleva `id`, `sender`, `text`, `timestamp` (un `datetime`: sin él se
        ignora) y, si es del dueño, `own` en True. Si ninguno es del dueño ni empieza
        como la carta, no se avisa nada. `kind` es opcional: si contiene `system`,
        `event`, `offer`, `invitation` o `proposal-submitted`, no es una respuesta.

        Solo se pide para leads enviados en los últimos 30 días con `proposal_id` o
        `room_id` en `lead.meta`. Un `PortalError` que no sea de sesión ni de límite
        cuenta como falla de esa conversación.
        """
        raise NotImplementedError

    # LOGIN
    async def login(self) -> None:
        """Inicio de sesión interactivo desde la terminal."""
        raise NotImplementedError
