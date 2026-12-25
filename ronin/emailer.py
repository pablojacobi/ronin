"""Envío de correo en texto plano con smtplib, sin filtrar credenciales."""

from __future__ import annotations

import ipaddress
import re
import smtplib
import ssl
from collections.abc import Callable
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import make_msgid, parseaddr
from functools import partial

from .errors import BilingualText

TIMEOUT_SECONDS = 20
# Solo si el remitente no trae un dominio que sirva: hay servidores que lo rechazan.
EHLO_FALLBACK = "[127.0.0.1]"
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
# La última parte no puede ser un número: eso es una IP.
_HOST_RE = re.compile(rf"(?=.{{1,253}}\Z)(?:{_LABEL}\.)*(?!\d+\Z){_LABEL}", re.I)

_CERTIFICATE_ERROR = BilingualText(
    "no pude verificar el certificado del servidor de correo; "
    "revisa el nombre del servidor en SMTP_HOST",
    "could not verify the mail server's certificate; "
    "check the server name in SMTP_HOST",
)
# X509_V_ERR_CERT_NOT_YET_VALID y X509_V_ERR_CERT_HAS_EXPIRED, de OpenSSL.
_CERTIFICATE_ERRORS = {
    9: BilingualText(
        "el certificado del servidor de correo todavía no es válido; "
        "revisa la fecha de este equipo",
        "the mail server's certificate is not valid yet; "
        "check the date on this machine",
    ),
    10: BilingualText(
        "el certificado del servidor de correo está vencido; "
        "revisa la fecha de este equipo o avisa a tu proveedor de correo",
        "the mail server's certificate has expired; "
        "check the date on this machine or tell your email provider",
    ),
}

SENT = "sent"
FAILED = "failed"
SEND_UNKNOWN = "send_unknown"


@dataclass(slots=True)
class SmtpConfig:
    host: str
    port: int
    user: str | None
    password: str | None
    sender: str

    def __repr__(self) -> str:
        return f"SmtpConfig(host={self.host!r}, port={self.port})"


@dataclass(slots=True)
class EmailResult:
    outcome: str
    error: str | None = None


def _sender_host(sender: str) -> str | None:
    """El dominio del remitente, si es un nombre de host válido.

    Va en el Message-ID y en el saludo: sin él, la biblioteca pone el nombre de este
    equipo en los dos.
    """
    host = parseaddr(sender)[1].rpartition("@")[2].removesuffix(".")
    return host if "@" in sender and _HOST_RE.fullmatch(host) else None


def build_message(
    *, sender: str, recipient: str, subject: str, body: str
) -> EmailMessage:
    message = EmailMessage()
    message["From"] = sender
    message["To"] = recipient
    message["Subject"] = subject
    message["Message-ID"] = make_msgid(domain=_sender_host(sender) or "localhost")
    message.set_content(body)
    return message


def send_email(
    smtp: SmtpConfig,
    *,
    recipient: str,
    subject: str,
    body: str,
    factory: Callable[..., smtplib.SMTP] | None = None,
) -> EmailResult:
    """Envía un correo y clasifica el resultado; nunca reintenta.

    Hasta el login no se entregó nada: todo error es `failed`. Desde MAIL FROM solo lo
    es un rechazo claro del servidor; lo demás queda en `send_unknown`.
    """
    opener = factory or partial(
        smtplib.SMTP, local_hostname=_sender_host(smtp.sender) or EHLO_FALLBACK
    )
    step = BilingualText("no pude armar el mensaje", "could not build the message")
    try:
        message = build_message(
            sender=smtp.sender, recipient=recipient, subject=subject, body=body
        )
        step = BilingualText(
            "no pude conectar con el servidor", "could not connect to the server"
        )
        client = opener(smtp.host, smtp.port, timeout=TIMEOUT_SECONDS)
        try:
            step = BilingualText(
                "el servidor no aceptó el saludo",
                "the server did not accept the greeting",
            )
            _greet(client)
            step = BilingualText(
                "no pude cifrar la conexión", "could not encrypt the connection"
            )
            _start_tls(client, smtp.host)
            step = BilingualText(
                "el servidor no aceptó el saludo",
                "the server did not accept the greeting",
            )
            _greet(client)
            if smtp.user:
                step = BilingualText("no pude iniciar sesión", "could not sign in")
                client.login(smtp.user, smtp.password or "")
            step = ""
            client.send_message(message)
        finally:
            try:
                client.quit()
            except Exception:  # noqa: BLE001
                client.close()
    except smtplib.SMTPAuthenticationError:
        return EmailResult(
            FAILED,
            BilingualText(
                "autenticación SMTP rechazada", "SMTP authentication rejected"
            ),
        )
    except smtplib.SMTPRecipientsRefused:
        return EmailResult(
            FAILED,
            BilingualText(
                "el destinatario fue rechazado", "the recipient was rejected"
            ),
        )
    except ssl.SSLCertVerificationError as exc:
        return EmailResult(
            FAILED, _CERTIFICATE_ERRORS.get(exc.verify_code, _CERTIFICATE_ERROR)
        )
    except Exception as exc:  # noqa: BLE001
        # Sin el texto del servidor, que puede traer datos de la cuenta.
        code = getattr(exc, "smtp_code", None)
        kind = type(exc).__name__
        es, en = (f"código {code}", f"code {code}") if code else (kind, kind)
        if step:
            return EmailResult(
                FAILED, BilingualText(f"{step} ({es})", f"{step.en} ({en})")
            )
        if _is_refusal(exc):
            return EmailResult(
                FAILED,
                BilingualText(
                    f"el servidor rechazó el correo ({es})",
                    f"the server rejected the email ({en})",
                ),
            )
        return EmailResult(
            SEND_UNKNOWN,
            BilingualText(
                f"no sé si el correo salió ({es})",
                f"I do not know whether the email went out ({en})",
            ),
        )
    return EmailResult(SENT)


def _greet(client: smtplib.SMTP) -> None:
    """EHLO; smtplib no avisa si el servidor lo rechaza."""
    code, text = client.ehlo()
    if code != 250:
        raise smtplib.SMTPHeloError(code, text)


def _start_tls(client: smtplib.SMTP, host: str) -> None:
    """STARTTLS que comprueba el certificado: por ahí pasa la contraseña.

    Salvo en este mismo equipo, donde los puentes de correo locales usan uno propio.
    """
    if _is_this_machine(host):
        client.starttls()
    else:
        # El nombre que se compara con el certificado, que no lleva el punto final.
        client._host = host.removesuffix(".")
        client.starttls(context=ssl.create_default_context())


def _is_this_machine(host: str) -> bool:
    if host.lower().removesuffix(".") == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _is_refusal(exc: Exception) -> bool:
    """El servidor dijo que no al correo, o no se le llegó a ofrecer."""
    if isinstance(exc, smtplib.SMTPNotSupportedError):
        return True
    return (
        isinstance(exc, (smtplib.SMTPSenderRefused, smtplib.SMTPDataError))
        and 400 <= exc.smtp_code < 600
    )


__all__ = [
    "EmailResult",
    "FAILED",
    "SEND_UNKNOWN",
    "SENT",
    "SmtpConfig",
    "build_message",
    "send_email",
]
