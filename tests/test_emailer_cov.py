from __future__ import annotations

import smtplib

from ronin.emailer import (
    FAILED,
    SEND_UNKNOWN,
    SENT,
    SmtpConfig,
    build_message,
    send_email,
)


class FakeSmtpClient:
    instances: list[FakeSmtpClient] = []

    def __init__(self, host, port, timeout=None) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self.logged_in: list[tuple[str, str]] = []
        self.sent: list = []
        self.quit_calls = 0
        self.close_calls = 0
        self.quit_error: Exception | None = None
        self.send_error: Exception | None = None
        FakeSmtpClient.instances.append(self)

    def ehlo(self) -> None:
        pass

    def starttls(self) -> None:
        pass

    def login(self, user, password) -> None:
        self.logged_in.append((user, password))

    def send_message(self, message) -> None:
        if self.send_error:
            raise self.send_error
        self.sent.append(message)

    def quit(self) -> None:
        self.quit_calls += 1
        if self.quit_error:
            raise self.quit_error

    def close(self) -> None:
        self.close_calls += 1


def _smtp(**overrides) -> SmtpConfig:
    values = {
        "host": "smtp.example.com",
        "port": 587,
        "user": "owner@example.com",
        "password": "secret",
        "sender": "owner@example.com",
    }
    values.update(overrides)
    return SmtpConfig(**values)


def test_smtp_repr_hides_credentials() -> None:
    text = repr(_smtp())
    assert "smtp.example.com" in text
    assert "secret" not in text
    assert "owner@example.com" not in text


def test_send_email_without_user_skips_login() -> None:
    FakeSmtpClient.instances.clear()
    result = send_email(
        _smtp(user=None),
        recipient="jobs@acme.test",
        subject="Hola",
        body="Cuerpo",
        factory=FakeSmtpClient,
    )
    assert result.outcome == SENT
    client = FakeSmtpClient.instances[0]
    assert client.logged_in == []
    assert len(client.sent) == 1
    assert client.quit_calls == 1


def test_send_email_logs_in_with_password() -> None:
    FakeSmtpClient.instances.clear()
    result = send_email(
        _smtp(),
        recipient="jobs@acme.test",
        subject="Hola",
        body="Cuerpo",
        factory=FakeSmtpClient,
    )
    assert result.outcome == SENT
    assert FakeSmtpClient.instances[0].logged_in == [("owner@example.com", "secret")]


def test_quit_failure_falls_back_to_close() -> None:
    FakeSmtpClient.instances.clear()
    original_init = FakeSmtpClient.__init__

    def init_with_quit_error(self, host, port, timeout=None):
        original_init(self, host, port, timeout)
        self.quit_error = OSError("closed")

    FakeSmtpClient.__init__ = init_with_quit_error
    try:
        result = send_email(
            _smtp(),
            recipient="jobs@acme.test",
            subject="Hola",
            body="Cuerpo",
            factory=FakeSmtpClient,
        )
    finally:
        FakeSmtpClient.__init__ = original_init
    assert result.outcome == SENT
    client = FakeSmtpClient.instances[0]
    assert client.quit_calls == 1
    assert client.close_calls == 1


def test_send_email_classifies_failures() -> None:
    FakeSmtpClient.instances.clear()

    def failing(factory_cls):
        class Failing(factory_cls):
            def send_message(self, message):
                raise smtplib.SMTPAuthenticationError(535, b"bad")

        return Failing

    result = send_email(
        _smtp(),
        recipient="jobs@acme.test",
        subject="Hola",
        body="Cuerpo",
        factory=failing(FakeSmtpClient),
    )
    assert result.outcome == FAILED
    assert result.error == "autenticación SMTP rechazada"

    class Refused(FakeSmtpClient):
        def send_message(self, message):
            raise smtplib.SMTPRecipientsRefused({"x": (550, b"no")})

    result = send_email(
        _smtp(),
        recipient="jobs@acme.test",
        subject="Hola",
        body="Cuerpo",
        factory=Refused,
    )
    assert result.outcome == FAILED
    assert result.error == "el destinatario fue rechazado"

    class Broken(FakeSmtpClient):
        def send_message(self, message):
            raise OSError("boom")

    result = send_email(
        _smtp(),
        recipient="jobs@acme.test",
        subject="Hola",
        body="Cuerpo",
        factory=Broken,
    )
    assert result.outcome == SEND_UNKNOWN
    assert result.error and "OSError" in result.error


def test_build_message_sets_headers() -> None:
    message = build_message(
        sender="a@example.com", recipient="b@example.com", subject="Asunto", body="Hi"
    )
    assert message["From"] == "a@example.com"
    assert message["To"] == "b@example.com"
    assert message["Subject"] == "Asunto"
    assert message["Message-ID"]
