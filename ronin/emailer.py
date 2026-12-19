"""Envío de correo en texto plano con smtplib, sin filtrar credenciales."""

from __future__ import annotations

import smtplib
from collections.abc import Callable
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import make_msgid

TIMEOUT_SECONDS = 20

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


def build_message(
    *, sender: str, recipient: str, subject: str, body: str
) -> EmailMessage:
    message = EmailMessage()
    message["From"] = sender
    message["To"] = recipient
    message["Subject"] = subject
    message["Message-ID"] = make_msgid()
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
    """Envía un correo y clasifica el resultado; nunca reintenta."""
    opener = factory or smtplib.SMTP
    try:
        client = opener(smtp.host, smtp.port, timeout=TIMEOUT_SECONDS)
        try:
            client.ehlo()
            client.starttls()
            client.ehlo()
            if smtp.user:
                client.login(smtp.user, smtp.password or "")
            client.send_message(
                build_message(
                    sender=smtp.sender,
                    recipient=recipient,
                    subject=subject,
                    body=body,
                )
            )
        finally:
            try:
                client.quit()
            except Exception:  # noqa: BLE001
                client.close()
    except smtplib.SMTPAuthenticationError:
        return EmailResult(FAILED, "autenticación SMTP rechazada")
    except smtplib.SMTPRecipientsRefused:
        return EmailResult(FAILED, "el destinatario fue rechazado")
    except Exception as exc:  # noqa: BLE001
        return EmailResult(
            SEND_UNKNOWN,
            f"no sé si el correo salió ({type(exc).__name__})",
        )
    return EmailResult(SENT)


__all__ = [
    "EmailResult",
    "FAILED",
    "SEND_UNKNOWN",
    "SENT",
    "SmtpConfig",
    "build_message",
    "send_email",
]
