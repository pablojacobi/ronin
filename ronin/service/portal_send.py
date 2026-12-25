"""Envío por un portal con SUBMIT: vista previa, topes, reserva y resultado.

Lo que es igual para todos vive aquí. El portal solo arma su vista previa y hace la
petición, y dice con el tipo de su error si consta que no se envió nada.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import math
import re
from collections.abc import Iterator
from datetime import timedelta
from itertools import groupby
from operator import itemgetter
from typing import Any
from urllib.parse import quote

from ..i18n import Language, localized
from ..models import Lead
from ..portals.base import (
    Portal,
    PortalAuthNeeded,
    PortalError,
    PortalInfo,
    PortalJobClosed,
    PortalPolicyRefused,
    PortalRateLimited,
    PortalRejected,
)
from ..pricing import amount_text
from ..rules.contact import _contact_hits, _find_phone, _phones
from ..rules.phone_separators import INVISIBLE, MIDDLE_MARKS
from .common import (
    _JOB_CLOSED,
    LimitRefused,
    ServiceError,
    _portal_value,
    _sha,
    await_portal,
    json_safe,
    limit_wait,
    logger,
    portal_guard,
)

_NOT_SENT = (
    PortalAuthNeeded,
    PortalRateLimited,
    PortalJobClosed,
    PortalRejected,
    PortalPolicyRefused,
)
"""En `confirm()` aseguran que no se envió nada; con lo demás no se sabe."""

_HIDDEN_SECRET = "[oculto]"
_CANCEL_NOTICE_SECONDS = 10.0
_ERROR_TEXT_CHARS = 500
# Lo que separa las cifras de un teléfono, para dentro de unos corchetes.
_PHONE_MARKS = f"{MIDDLE_MARKS}{INVISIBLE}\u2010\u2011\u2013\u2014-"


def _without_secrets(portal: Portal, value: Any) -> Any:
    """Copia de un valor de JSON sin los secretos del portal, tampoco en las claves."""
    values = portal.ctx.secrets.values()
    secrets = {item for item in values if isinstance(item, str) and item}
    # Primero los más largos: uno puede contener a otro.
    hidden = sorted(secrets | {quote(item, safe="") for item in secrets}, key=len)[::-1]

    def clean(item: Any) -> Any:
        if isinstance(item, dict):
            return {clean(key): clean(inner) for key, inner in item.items()}
        if isinstance(item, list):
            return [clean(inner) for inner in item]
        if isinstance(item, str):
            for secret in hidden:
                item = item.replace(secret, _HIDDEN_SECRET)
        elif type(item) is int and str(item) in secrets:
            return _HIDDEN_SECRET
        return item

    return clean(value)


def _without_contact(text: str, links: tuple[str, ...]) -> str:
    """El texto sin correos, teléfonos, handles ni enlaces ajenos a `links`."""
    allowed = list(links)
    # Lo reemplazado puede ser la palabra que delataba al teléfono.
    spaced_amounts = _find_phone(text) is None

    def hits() -> Iterator[tuple[str, str, str, int, int]]:
        return _contact_hits(text, allowed, spaced_amounts=spaced_amounts)

    # Una vuelta por tipo, en su orden: lo reemplazado cuenta para los siguientes.
    while kind := next(groupby(hits(), itemgetter(0)), None):
        spans = {hit[-2:] for hit in kind[1]}
        # Un enlace pegado a un teléfono puede llevarse solo un trozo: se buscan
        # también con lo ajeno al número tapado, con y sin sus puntos.
        found = {hit[-2:] for hit in hits()}
        for other in (rf"[^\d\s().+{_PHONE_MARKS}]", r"[^\d\s()+]"):
            masked = list(text)
            for start, end in found:
                masked[start:end] = re.sub(other, "|", text[start:end])
            phones = _phones("".join(masked), spaced_amounts=spaced_amounts)
            spans.update(phones)
        parts, last = [], 0
        for start, end in sorted(spans):
            if start >= last:
                parts += [text[last:start], _HIDDEN_SECRET]
            last = max(last, end)
        text = "".join(parts) + text[last:]
    return text


def _shortened(text: str) -> tuple[str, str]:
    """El comienzo del texto, sin un dato a medias al final, y `…` si se cortó."""
    if len(text) <= _ERROR_TEXT_CHARS:
        return text, ""
    # Ningún enlace, correo ni handle pasa de un espacio o de `<>`. Un teléfono
    # sí: se quita también lo que podría ser su comienzo.
    text = re.sub(r"[^\s<>]+\Z", "", text[: _ERROR_TEXT_CHARS + 1])
    marks = f"().+{_PHONE_MARKS}"
    while text and (text[-1].isdecimal() or text[-1].isspace() or text[-1] in marks):
        text = text[:-1]
    return text, "…"


def _receipt(portal: Portal, result: object) -> dict[str, Any]:
    """El recibo listo para guardar. El envío ya salió: si no sirve, queda vacío."""
    if not isinstance(result, dict):
        return {}
    try:
        with portal_guard():
            receipt = _without_secrets(portal, json_safe(result))
        json.dumps(receipt, ensure_ascii=False).encode()
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "portal %s: recibo que no se puede guardar tipo=%s",
            portal.info.name,
            type(exc).__name__,
        )
        return {}
    return receipt


def _valid_amount(preview: dict) -> bool:
    """Sin `amount` vale; con él, tiene que ser un número finito y positivo."""
    if "amount" not in preview:
        return True
    amount = preview["amount"]
    if isinstance(amount, bool) or not isinstance(amount, (int, float)):
        return False
    try:
        return math.isfinite(amount) and amount > 0
    except OverflowError:
        return False


class PortalSendMixin:
    def _portal_send_enabled(self, info: PortalInfo) -> bool:
        config = self.sources.get(info.name) or {}
        return config.get(info.submit.enabled_key) is True

    def _portal_off_text(self, lead: Lead, info: PortalInfo) -> str | None:
        """Por qué no se envía ahora: el portal apagado o el modo de prueba."""
        if not self._portal_send_enabled(info):
            off = self._submit_texts(info)["off"]
            manual = self._t(
                f" Postula a mano aquí: {lead.url}",
                f" Apply by hand here: {lead.url}",
            )
            return f"{off}{manual}\n{self._turn_on_text(info)}"
        if not self.settings.is_live:
            return self._t("DRY RUN: no enviado", "DRY RUN: not sent")
        return None

    def _turn_on_text(self, info: PortalInfo) -> str:
        """Lo que falta para prender el envío y en qué archivo va cada cosa."""
        # Solo el nombre: en Docker la ruta es la de adentro del contenedor.
        key = f"sources.{info.name}.{info.submit.enabled_key}: true"
        steps = [self._t(f"`{key}` en searches.yaml", f"`{key}` in searches.yaml")]
        if not self.settings.is_live:
            steps.append(
                self._t("`mode: live` en ronin.yaml", "`mode: live` in ronin.yaml")
            )
        if info.secrets:
            secrets = ", ".join(info.secrets)
            steps.append(
                self._t(
                    f"{secrets} en {info.name}.env (modo 600)",
                    f"{secrets} in {info.name}.env (mode 600)",
                )
            )
        *others, last = steps
        what = ", ".join(others) + self._t(" y ", " and ") + last if others else last
        return self._t(
            f"Para prender el envío, pon {what}, y reinicia Ronin.",
            f"To turn sending on, set {what}, and restart Ronin.",
        )

    def _submit_name(self, info: PortalInfo) -> str:
        return info.submit.name or info.label

    def _submit_texts(self, info: PortalInfo) -> dict[str, str]:
        """Partes de los avisos que cambian con el portal y el género."""
        submit = info.submit
        if self.settings.ui_language == "en":
            name, noun = self._submit_name(info), submit.noun_en
            return {
                "name": name,
                "the_noun": f"the {noun}",
                "off": f"Automatic {name} {noun}s are turned off.",
                "sent": f"{noun.capitalize()} sent",
            }
        ending = "o" if submit.masculine else "a"
        plural = (
            f"Los {submit.noun}s automáticos"
            if submit.masculine
            else f"Las {submit.noun}s automáticas"
        )
        return {
            "name": self._submit_name(info),
            "the_noun": f"{'el' if submit.masculine else 'la'} {submit.noun}",
            "off": (f"{plural} de {self._submit_name(info)} están apagad{ending}s."),
            "sent": f"{submit.noun.capitalize()} enviad{ending}",
        }

    @staticmethod
    def _is_portal_preview(lead: Lead) -> bool:
        return (lead.preview or {}).get(lead.source) is True

    def _other_preview_text(self) -> str:
        return self._t(
            "la vista previa es de otra forma de envío; cancélala y prepara de nuevo",
            "the preview is for another way of sending; cancel it and prepare again",
        )

    async def _prepare_portal(
        self, lead: Lead, portal_class: type[Portal], *, auto_send: bool = False
    ) -> Lead:
        info = portal_class.info
        texts = self._submit_texts(info)
        if not self._portal_send_enabled(info):
            await self._notify_for_lead(
                lead,
                (
                    texts["off"]
                    + self._t(
                        f" Puedes postular a mano aquí: {lead.url}",
                        f" You can apply by hand here: {lead.url}",
                    )
                    + f"\n{self._turn_on_text(info)}"
                    + f"\n\n{lead.cover_letter or ''}"
                ).strip(),
            )
            return lead
        portal = self._sending_portal(info)
        if self.settings.is_live:
            self._check_portal_secrets(portal)
            self._check_portal_caps(info)
        failed = self._t(
            "{name} falló al preparar {the_noun}: {error}. No se envió nada.",
            "{name} failed to prepare the {noun}: {error}. Nothing was sent.",
        )
        names = {
            "name": texts["name"],
            "the_noun": texts["the_noun"],
            "noun": info.submit.noun_en,
        }
        try:
            preview = await await_portal(
                lambda: portal.prepare(copy.deepcopy(lead), lead.cover_letter or ""),
                seconds=info.submit.prepare_seconds,
            )
            if not isinstance(preview, dict):
                raise TypeError("prepare() no devolvió un dict")
            with portal_guard():
                stored = json_safe(preview)
            json.dumps(stored, ensure_ascii=False).encode()
            # Se escribe sobre la fila de ahora: el dueño pudo editar o descartar.
            current = self._unchanged(lead)
            if current is not None:
                lead = current
                lead.preview = {
                    **_without_secrets(portal, stored),
                    # Con qué portal se armó: `confirm()` no la usa para otro envío.
                    info.name: True,
                    "dry_run": not self.settings.is_live,
                }
                if not _valid_amount(lead.preview):
                    raise PortalError(self._t("monto inválido", "invalid amount"))
                shown = _without_secrets(portal, self.render_preview(lead))
        except PortalJobClosed:
            current = self.db.get_lead(lead.id) or lead
            if current.status != lead.status:
                return current
            return await self._discard_closed_job(current, automatic=auto_send)
        except PortalRateLimited as exc:
            raise ServiceError(self._rate_limit_text(texts["name"], exc)) from None
        except PortalError as exc:
            error = self._portal_error_text(portal, exc)
            raise ServiceError(failed.format(**names, error=error)) from None
        except Exception as exc:  # noqa: BLE001
            # El texto de la excepción puede traer secretos: solo va su tipo.
            raise ServiceError(
                failed.format(**names, error=type(exc).__name__)
            ) from None
        if current is None:
            raise ServiceError(
                self._t(
                    "el lead cambió mientras lo preparaba; no se envió nada",
                    "the lead changed while it was being prepared; nothing was sent",
                )
            )
        self.db.set_status(lead, "preview_ready")
        if auto_send and self.settings.is_live:
            try:
                return await self.confirm(lead.id, None, automatic=True)
            except (LimitRefused, ServiceError):
                if self._unchanged(lead) is not None:
                    # Sin sus botones, el dueño no podría enviarla ni cancelarla.
                    await self._notify_preview(lead, shown)
                raise
        await self._notify_preview(lead, shown)
        return lead

    async def _notify_preview(self, lead: Lead, shown: str) -> None:
        await self._notify_for_lead(
            lead,
            shown,
            buttons=[
                [
                    (self._t("Confirmar", "Confirm"), f"confirm:{lead.id}"),
                    (self._t("Cancelar", "Cancel"), f"cancel:{lead.id}"),
                ]
            ],
        )

    def _unchanged(self, lead: Lead) -> Lead | None:
        """La fila de ahora, o None si cambió lo que se envía desde que se leyó."""
        current = self.db.get_lead(lead.id)
        if current is not None and all(
            getattr(current, name) == getattr(lead, name)
            for name in ("status", "preview", "cover_letter", "charged_amount")
        ):
            return current
        return None

    async def _check_before_claim(
        self, lead: Lead, portal: Portal, *, automatic: bool
    ) -> Lead | None:
        """Corre `before_confirm()`. El lead si ya se avisó y no hay que seguir.

        Si falla y otra confirmación reservó el lead, no se dice que no se envió.
        """
        info = portal.info
        texts = self._submit_texts(info)
        failed = self._t(
            "{name} falló antes de enviar {the_noun}: {error}. No se envió nada.",
            "{name} failed before sending the {noun}: {error}. Nothing was sent.",
        )
        names = {
            "name": texts["name"],
            "the_noun": texts["the_noun"],
            "noun": info.submit.noun_en,
        }
        try:
            await await_portal(
                lambda: portal.before_confirm(
                    copy.deepcopy(lead), copy.deepcopy(lead.preview)
                ),
                seconds=info.submit.prepare_seconds,
            )
        except Exception as exc:  # noqa: BLE001
            current = self._unchanged(lead)
            if isinstance(exc, _NOT_SENT) and current is not None:
                return await self._portal_send_failed(
                    current, portal, exc, automatic=automatic
                )
            current = self.db.get_lead(lead.id) or lead
            if message := self._already_sent_text(current):
                await self._confirm_notice(current, message, automatic=automatic)
                return current
            if isinstance(exc, PortalError):
                error = self._portal_error_text(portal, exc)
            else:
                error = type(exc).__name__
            raise ServiceError(failed.format(**names, error=error)) from None
        except asyncio.CancelledError:
            with contextlib.suppress(Exception):
                async with asyncio.timeout(_CANCEL_NOTICE_SECONDS):
                    current = self.db.get_lead(lead.id) or lead
                    if message := self._already_sent_text(current):
                        await self._confirm_notice(
                            current, message, automatic=automatic
                        )
                    else:
                        await self._notify_preview(
                            lead,
                            f"*{lead.title}*\n"
                            + failed.format(
                                **names, error=self._t("interrumpido", "interrupted")
                            ),
                        )
            raise
        return None

    async def _confirm_portal(
        self, lead: Lead, portal_class: type[Portal], *, automatic: bool = False
    ) -> Lead:
        info = portal_class.info
        texts = self._submit_texts(info)
        if off := self._portal_off_text(lead, info):
            await self._confirm_notice(lead, off, automatic=automatic)
            return lead
        if not self._is_portal_preview(lead):
            raise ServiceError(self._other_preview_text())
        if not _valid_amount(lead.preview):
            raise ServiceError(
                self._t(
                    "el monto de la vista previa es inválido; no se envió nada",
                    "the preview amount is invalid; nothing was sent",
                )
            )
        portal = self._sending_portal(info)
        self._check_portal_secrets(portal)
        self._check_portal_caps(info)
        try:
            with portal_guard():
                parts = portal.key_parts(
                    copy.deepcopy(lead), copy.deepcopy(lead.preview)
                )
                key = _sha(":".join(map(str, (info.name, lead.job_id, *parts))))
        except Exception as exc:  # noqa: BLE001
            raise ServiceError(
                self._t(
                    "la vista previa no sirve ({kind}); no se envió nada",
                    "the preview cannot be used ({kind}); nothing was sent",
                    kind=type(exc).__name__,
                )
            ) from None
        refused = await self._check_before_claim(lead, portal, automatic=automatic)
        if refused is not None:
            return refused
        # Desde aquí hasta la reserva no hay esperas: lo revisado no puede cambiar.
        current = self._unchanged(lead)
        if current is not None:
            lead = current
            if off := self._portal_off_text(lead, info):
                raise ServiceError(off)
            self._check_portal_caps(info)
        if current is None or not self.db.claim_for_sending(lead.id, key, self.clock()):
            current = self.db.get_lead(lead.id) or lead
            if message := self._already_sent_text(current):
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
        try:
            with self._sending():
                result = await await_portal(
                    lambda: portal.confirm(
                        copy.deepcopy(lead), copy.deepcopy(lead.preview)
                    ),
                    seconds=info.submit.confirm_seconds,
                )
        except (Exception, asyncio.CancelledError) as exc:  # noqa: BLE001
            # Cancelar no dice si la petición salió. Si Ronin se apaga, el lead queda en
            # `sending`, que no se puede reintentar, y `recover_sending()` lo avisa al
            # arrancar. Si canceló el portal por su cuenta, queda en duda ahora.
            if (
                isinstance(exc, asyncio.CancelledError)
                and asyncio.current_task().cancelling()
            ):
                raise
            return await self._portal_send_failed(
                lead, portal, exc, automatic=automatic
            )
        receipt = _receipt(portal, result)
        lead.meta[info.submit.receipt_key] = receipt
        self.db.set_status(lead, "sent")
        if automatic:
            await self.notifier.send(self._auto_sent_text(lead))
        else:
            await self.notifier.send(
                self._t(
                    "{sent} a {name} (id {receipt_id}).",
                    "{noun} sent to {name} (id {receipt_id}).",
                    sent=texts["sent"],
                    noun=info.submit.noun_en.capitalize(),
                    name=texts["name"],
                    receipt_id=receipt.get("id") or "?",
                )
            )
        return lead

    async def _portal_send_failed(
        self, lead: Lead, portal: Portal, exc: BaseException, *, automatic: bool
    ) -> Lead:
        """Guarda el estado final antes de armar el aviso, para no perderlo.

        Los datos de `exc` son del portal: uno inválido no impide guardar ni avisar.
        """
        info = portal.info
        texts = self._submit_texts(info)
        name = texts["name"]
        status = "failed" if isinstance(exc, _NOT_SENT) else "send_unknown"
        failed = self._t(
            f"error al enviar {info.submit.noun}: ",
            f"error sending the {info.submit.noun_en}: ",
        )
        lead.last_error = failed + type(exc).__name__
        self.db.set_status(lead, status)
        if isinstance(exc, PortalError):
            error = self._portal_error_text(portal, exc)
        else:
            error = type(exc).__name__
        custom = None
        if isinstance(exc, PortalRejected):
            notice = _portal_value(lambda: exc.notice)
            if isinstance(notice, str) and notice:
                custom = self._portal_error_text(portal, notice)
        # Con el prefijo, un texto del portal no pasa por el error de un correo.
        lead.last_error = failed + error
        self.db.update_lead(lead)
        logger.warning(
            "envío por portal lead=%s portal=%s estado=%s tipo=%s",
            lead.id,
            info.name,
            status,
            type(exc).__name__,
        )
        if status == "send_unknown":
            text = self._t(
                f"No sé si {name} alcanzó a crear {texts['the_noun']}. No reintento.",
                f"I do not know whether {name} created {texts['the_noun']}. "
                "I will not retry.",
            )
            text += f" {self._unknown_send_hint(lead)}"
        elif custom:
            text = custom
        elif isinstance(exc, PortalAuthNeeded):
            text = error
            if info.secrets:
                keys = ", ".join(info.secrets)
                text += self._t(f"; revisa {keys}", f"; check {keys}")
            text += self._t(". No se envió nada.", ". Nothing was sent.")
        elif isinstance(exc, PortalRateLimited):
            text = self._rate_limit_text(name, exc)
        elif isinstance(exc, PortalJobClosed):
            text = self._shown(_JOB_CLOSED)
        else:
            text = self._t(
                f"{name} rechazó {texts['the_noun']}: {error}. No reintento.",
                f"{name} rejected {texts['the_noun']}: {error}. I will not retry.",
            )
        await self._confirm_notice(lead, text, automatic=automatic)
        return lead

    def _sending_portal(self, info: PortalInfo) -> Portal:
        try:
            return self._portal(info.name, self.sources.get(info.name) or {})
        except Exception as exc:  # noqa: BLE001
            raise ServiceError(
                self._t(
                    "no se pudo iniciar {name} ({kind}); no se envió nada",
                    "could not start {name} ({kind}); nothing was sent",
                    name=self._submit_name(info),
                    kind=type(exc).__name__,
                )
            ) from None

    def _check_portal_secrets(self, portal: Portal) -> None:
        info = portal.info
        missing = [key for key in info.secrets if not portal.ctx.secrets.get(key)]
        if missing:
            texts = self._submit_texts(info)
            env_file = f"{info.name}.env"
            raise ServiceError(
                self._t(
                    f"Falta {', '.join(missing)} en {env_file}; "
                    f"no envío {texts['the_noun']} a {texts['name']}.",
                    f"{', '.join(missing)} is missing in {env_file}; "
                    f"I will not send {texts['the_noun']} to {texts['name']}.",
                )
            )

    def _check_portal_caps(self, info: PortalInfo) -> None:
        self._check_paused()
        submit = info.submit
        config = self.sources.get(info.name) or {}

        def cap(key: str, default: int) -> int:
            try:
                return int(config.get(key, default))
            except (TypeError, ValueError, OverflowError):
                raise LimitRefused(
                    self._t(
                        "el tope {key} de {name} en searches.yaml tiene que ser un "
                        "número entero; no se envió nada",
                        "the cap {key} of {name} in searches.yaml has to be a whole "
                        "number; nothing was sent",
                        key=key,
                        name=info.name,
                    )
                ) from None

        per_day = cap(submit.per_day_key, submit.per_day)
        per_month = cap(submit.per_month_key, submit.per_month)
        what = self._t(
            f"{submit.noun}s de {self._submit_name(info)}",
            f"{self._submit_name(info)} {submit.noun_en}s",
        )
        today = self._today()
        day_start = today.replace(hour=0, minute=0, second=0, microsecond=0)
        day_end = day_start + timedelta(days=1)
        sent_today = self.db.sent_by_source_between(info.name, day_start, day_end)
        if sent_today >= per_day:
            raise LimitRefused(
                self._t(
                    f"límite diario de {what} alcanzado ({per_day}/día)",
                    f"daily limit of {what} reached ({per_day}/day)",
                )
            )
        month_start = day_start.replace(day=1)
        month_end = (month_start + timedelta(days=32)).replace(day=1)
        sent_month = self.db.sent_by_source_between(info.name, month_start, month_end)
        if sent_month >= per_month:
            raise LimitRefused(
                self._t(
                    f"cuota mensual de {what} alcanzada ({per_month}/mes)",
                    f"monthly quota of {what} reached ({per_month}/month)",
                )
            )

    def _rate_limit_text(self, name: str, exc: PortalRateLimited) -> str:
        wait = limit_wait(exc)
        if wait is None:
            return self._t(
                "límite de {name}; no se envió.", "{name} limit; not sent.", name=name
            )
        return self._t(
            "límite de {name}, reintenta en {seconds} s; no se envió.",
            "{name} limit, retry in {seconds} s; not sent.",
            name=name,
            seconds=f"{wait:.0f}",
        )

    @staticmethod
    def _portal_error_text(portal: Portal, error: PortalError | str) -> str:
        """El mensaje del portal para el dueño, sin secretos ni datos de contacto.

        Se corta antes de limpiarlo: un cuerpo largo dejaría parado todo el bot.
        Puede repetir el aviso o la carta: no va al log ni a la auditoría.
        """
        # `str.encode` también quita lo que la base no puede guardar.
        text = _portal_value(
            lambda: str.encode(
                localized(Language(portal.ctx.language), error), "utf-8", "replace"
            ).decode()
        )
        if text is None:
            return type(error).__name__
        text, more = _shortened(_without_secrets(portal, text))
        return _without_contact(text, portal.info.hosts) + more

    def _render_portal_preview(self, lead: Lead, portal_class: type[Portal]) -> str:
        preview = lead.preview or {}
        info = portal_class.info
        lines = [
            self._t(
                "{noun} para {name}: {title}",
                "{noun_en} for {name}: {title}",
                noun=info.submit.noun.capitalize(),
                noun_en=info.submit.noun_en.capitalize(),
                name=self._submit_name(info),
                title=lead.title,
            )
        ]
        if preview.get("dry_run"):
            lines.append(self._t("DRY RUN: no enviado", "DRY RUN: not sent"))
        amount = preview.get("amount")
        if isinstance(amount, (int, float)):
            hourly = (lead.meta.get("job") or {}).get("job_type") == "hourly"
            unit = "USD/h" if hourly else "USD"
            lines.append(
                self._t("Monto:", "Amount:") + f" {amount_text(amount)} {unit}"
            )
        if preview.get("period_days"):
            lines.append(
                self._t("Plazo:", "Period:")
                + f" {preview['period_days']} "
                + self._t("días", "days")
            )
        language = self.settings.ui_language
        # Una copia: lo que cambie el portal no llega a lo guardado ni a lo enviado.
        with portal_guard():
            extra = portal_class.preview_lines(copy.deepcopy(preview), language)
            lines.extend(map(str, extra))
        if preview.get("url"):
            lines.append(str(preview["url"]))
        lines.append("")
        lines.append(str(preview.get("description") or lead.cover_letter or ""))
        return "\n".join(lines)
