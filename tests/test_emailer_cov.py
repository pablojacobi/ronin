from __future__ import annotations

import contextlib
import smtplib
import socket
import ssl
import threading
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from ronin import emailer
from ronin.emailer import (
    FAILED,
    SEND_UNKNOWN,
    SENT,
    EmailResult,
    SmtpConfig,
    build_message,
    send_email,
)
from ronin.errors import english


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

    def ehlo(self) -> tuple[int, bytes]:
        return 250, b"ok"

    def starttls(self, context=None) -> None:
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


@pytest.fixture
def machine_name(monkeypatch):
    """Falla si algo pregunta cómo se llama este equipo."""

    def ask(*args):
        raise AssertionError("se preguntó el nombre del equipo")

    monkeypatch.setattr(socket, "getfqdn", ask)
    monkeypatch.setattr(socket, "gethostname", ask)


SENDERS = [
    ("a@example.com", "example.com"),
    ("Ana Pérez <ana@mail.example.com>", "mail.example.com"),
    ("ana@example.com.", "example.com"),
    ("sin-arroba", None),
    ("ana@mi_equipo.example", None),
    ("ana@-malo.example", None),
    ("ana@192.0.2.7", None),
    ("ana@[192.0.2.7]", None),
    ("ana@ñandú.example", None),
    ("ana@" + "a" * 64 + ".example", None),
]


@pytest.mark.parametrize(("sender", "domain"), SENDERS)
def test_message_id_has_the_sender_domain(machine_name, sender, domain) -> None:
    message = build_message(
        sender=sender, recipient="b@example.com", subject="Asunto", body="Hi"
    )
    assert message["Message-ID"].endswith(f"@{domain or 'localhost'}>")


@pytest.mark.parametrize(("sender", "domain"), SENDERS)
def test_the_greeting_has_the_sender_domain(
    machine_name, monkeypatch, sender, domain
) -> None:
    greeted: list[str] = []

    class Refusing(smtplib.SMTP):
        def __init__(self, *args, local_hostname, **kwargs):
            greeted.append(local_hostname)
            raise ConnectionRefusedError

    monkeypatch.setattr(smtplib, "SMTP", Refusing)
    send_email(_smtp(sender=sender), recipient="b@c.test", subject="A", body="B")
    assert greeted == [domain or "[127.0.0.1]"]


def test_a_sender_without_a_domain_gives_none() -> None:
    # Sin pasar por la biblioteca: con este valor, la de Python 3.12.3 falla sola.
    assert emailer._sender_host("ana@") is None


CUT, SILENT = "corta la conexión", "no contesta"


def _write_certificate(folder: Path, first_day: int, last_day: int) -> Path:
    """Certificado para mail.example.com que nadie más firmó; los días, desde hoy."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "mail.example.com")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now + timedelta(days=first_day))
        .not_valid_after(now + timedelta(days=last_day))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName("mail.example.com")]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    path = folder / "server.pem"
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        + cert.public_bytes(serialization.Encoding.PEM)
    )
    return path


def _server_context(certificate: Path) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate)
    return context


@pytest.fixture(scope="module")
def certificate(tmp_path_factory) -> Path:
    return _write_certificate(tmp_path_factory.mktemp("tls"), -1, 1)


@pytest.fixture(scope="module")
def tls(certificate) -> ssl.SSLContext:
    return _server_context(certificate)


class LocalServer:
    """Servidor SMTP de verdad en loopback; `replies` cambia lo que dice en un paso."""

    def __init__(self, tls: ssl.SSLContext, replies: dict[str, str], cut_after: str):
        self.tls = tls
        self.replies = replies
        self.cut_after = cut_after
        self.heard: list[str] = []
        self.accepted: list[bytes] = []
        self._socket = socket.create_server(("127.0.0.1", 0))
        self._socket.settimeout(30)
        self.port = self._socket.getsockname()[1]
        self._thread = threading.Thread(target=self._serve)

    def __enter__(self) -> LocalServer:
        self._thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self._thread.join(30)
        self._socket.close()
        assert not self._thread.is_alive()

    def _serve(self) -> None:
        connection, _ = self._socket.accept()
        connection.settimeout(30)
        with contextlib.suppress(OSError), connection:
            if self._says(connection, "banner", "220 listo"):
                self._talk(connection, "")

    def _says(self, connection: socket.socket, step: str, usual: str) -> bool:
        reply = self.replies.get(step, usual)
        if reply == SILENT:
            while connection.recv(1024):
                pass
        if reply in (CUT, SILENT):
            return False
        if reply:
            connection.sendall(reply.encode() + b"\r\n")
        return step != self.cut_after

    def _talk(self, connection: socket.socket, over: str) -> None:
        usual = {
            "ehlo": "250-hola\r\n250 " + ("AUTH PLAIN" if over else "STARTTLS"),
            "starttls": "220 dale",
            "auth": "235 ok",
            "mail": "250 ok",
            "rcpt": "250 ok",
            "data": "354 dale",
            "rset": "250 ok",
            "quit": "221 chao",
        }
        with connection.makefile("rb") as lines:
            for line in lines:
                self.heard.append(line.decode().strip())
                verb = line.split()[0].split(b":")[0].decode().lower()
                step = verb + over if verb == "ehlo" else verb
                if not self._says(connection, step, usual[verb]) or verb == "quit":
                    return
                if verb == "starttls" and step not in self.replies:
                    break
                if verb == "data" and step not in self.replies:
                    content = b"".join(iter(lines.readline, b".\r\n"))
                    if "message" not in self.replies:
                        self.accepted.append(content)
                    if not self._says(connection, "message", "250 aceptado"):
                        return
            else:
                return
        if self._says(connection, "handshake", ""):
            with self.tls.wrap_socket(connection, server_side=True) as secure:
                self._talk(secure, " con TLS")


def _send_to_local_server(
    tls: ssl.SSLContext,
    replies: dict[str, str] | None = None,
    cut_after: str = "",
    factory=None,
) -> tuple[LocalServer, EmailResult]:
    with LocalServer(tls, replies or {}, cut_after) as server:
        result = send_email(
            _smtp(host="127.0.0.1", port=server.port),
            recipient="jobs@acme.test",
            subject="Hola",
            body="Cuerpo",
            factory=factory,
        )
    return server, result


def test_the_server_never_hears_the_machine_name(machine_name, tls) -> None:
    server, result = _send_to_local_server(tls)
    assert result.outcome == SENT
    assert [line for line in server.heard if line.startswith("ehlo")] == [
        "ehlo example.com",
        "ehlo example.com",
    ]
    assert len(server.accepted) == 1
    assert b"@example.com>" in server.accepted[0]


GREETING = "el servidor no aceptó el saludo"
CIPHER = "no pude cifrar la conexión"
LOGIN = "no pude iniciar sesión"


@pytest.mark.parametrize(
    ("step", "reply", "error"),
    [
        ("banner", "421 ahora no", "no pude conectar con el servidor (código 421)"),
        ("banner", "554 no", "no pude conectar con el servidor (código 554)"),
        ("ehlo", "421 ahora no", f"{GREETING} (código 421)"),
        ("ehlo", "501 mal nombre", f"{GREETING} (código 501)"),
        ("ehlo", "250 sin nada", f"{CIPHER} (SMTPNotSupportedError)"),
        ("starttls", "454 ahora no", f"{CIPHER} (código 454)"),
        ("ehlo con TLS", "421 ahora no", f"{GREETING} (código 421)"),
        ("ehlo con TLS", "501 mal nombre", f"{GREETING} (código 501)"),
        ("ehlo con TLS", "250 sin nada", f"{LOGIN} (SMTPNotSupportedError)"),
        ("auth", "535 clave mala", "autenticación SMTP rechazada"),
        ("auth", "454 ahora no", "autenticación SMTP rechazada"),
        ("mail", "421 ahora no", "el servidor rechazó el correo (código 421)"),
        ("mail", "553 remitente", "el servidor rechazó el correo (código 553)"),
        ("rcpt", "550 no existe", "el destinatario fue rechazado"),
        ("rcpt", "421 ahora no", "el destinatario fue rechazado"),
        ("data", "554 no", "el servidor rechazó el correo (código 554)"),
        ("message", "452 sin espacio", "el servidor rechazó el correo (código 452)"),
        ("message", "554 spam", "el servidor rechazó el correo (código 554)"),
    ],
)
def test_a_refusal_at_any_step_is_failed(tls, step, reply, error) -> None:
    server, result = _send_to_local_server(tls, {step: reply})
    assert result == EmailResult(FAILED, error)
    assert not server.accepted


def _impatient_client(step: str, limits: list[float | None]) -> partial:
    """El cliente de verdad, que se cansa enseguida solo en `step`, que no contesta.

    En los demás pasos espera lo normal: una máquina lenta no cambia cuál se corta.
    `limits` recibe el tope que tenía la conexión al llegar a `step`.
    """
    steps = ["banner", "ehlo", "starttls", "ehlo con TLS", "auth"]
    steps += ["mail", "rcpt", "data", "message", "quit"]

    class Impatient(smtplib.SMTP):
        def _hurry(self) -> None:
            limits.append(self.sock.gettimeout())
            self.sock.settimeout(0.05)

        def getreply(self):
            current = steps.pop(0)
            if current == step:
                self._hurry()
            reply = super().getreply()
            if (current, step) == ("starttls", "handshake"):
                self._hurry()
            return reply

    return partial(Impatient, local_hostname="example.com")


@pytest.mark.parametrize("trouble", [CUT, SILENT])
@pytest.mark.parametrize(
    ("step", "outcome"),
    [
        ("banner", FAILED),
        ("ehlo", FAILED),
        ("starttls", FAILED),
        ("handshake", FAILED),
        ("ehlo con TLS", FAILED),
        ("auth", FAILED),
        ("mail", SEND_UNKNOWN),
        ("rcpt", SEND_UNKNOWN),
        ("data", SEND_UNKNOWN),
        ("message", SEND_UNKNOWN),
        ("quit", SENT),
    ],
)
def test_a_cut_or_a_silence_is_uncertain_only_from_mail_from(
    tls, step, outcome, trouble
) -> None:
    limits: list[float | None] = []
    factory = _impatient_client(step, limits) if trouble == SILENT else None
    server, result = _send_to_local_server(tls, {step: trouble}, factory=factory)
    assert limits == [emailer.TIMEOUT_SECONDS] * (trouble == SILENT)
    assert result.outcome == outcome
    assert len(server.accepted) == (outcome == SENT)


def test_an_accepted_message_is_sent_even_if_the_server_hangs_up(tls) -> None:
    server, result = _send_to_local_server(tls, cut_after="message")
    assert result.outcome == SENT
    assert len(server.accepted) == 1


def test_an_out_of_place_250_to_data_is_uncertain(tls) -> None:
    _, result = _send_to_local_server(tls, {"data": "250 ok"}, cut_after="data")
    assert result == EmailResult(SEND_UNKNOWN, "no sé si el correo salió (código 250)")


def test_nobody_listening_is_failed() -> None:
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
    result = send_email(
        _smtp(host="127.0.0.1", port=port),
        recipient="jobs@acme.test",
        subject="Hola",
        body="Cuerpo",
    )
    assert result == EmailResult(
        FAILED, "no pude conectar con el servidor (ConnectionRefusedError)"
    )


def test_a_message_that_cannot_be_built_never_connects() -> None:
    FakeSmtpClient.instances.clear()
    result = send_email(
        _smtp(),
        recipient="jobs@acme.test",
        subject="Hola\nBcc: otro",
        body="Cuerpo",
        factory=FakeSmtpClient,
    )
    assert result == EmailResult(FAILED, "no pude armar el mensaje (ValueError)")
    assert not FakeSmtpClient.instances


def test_an_address_the_server_cannot_take_is_failed(tls) -> None:
    with LocalServer(tls, {}, "") as server:
        result = send_email(
            _smtp(host="127.0.0.1", port=server.port),
            recipient="ñandú@acme.test",
            subject="Hola",
            body="Cuerpo",
        )
    assert result.outcome == FAILED
    assert not server.accepted


class RemoteSmtp(smtplib.SMTP):
    """El cliente de verdad: cree hablar con otro equipo, pero llega al de la prueba."""

    def _get_socket(self, host, port, timeout):
        return super()._get_socket("127.0.0.1", port, timeout)


def _send_to_remote_host(
    tls: ssl.SSLContext, host: str, replies: dict[str, str] | None = None
) -> tuple[LocalServer, EmailResult]:
    with LocalServer(tls, replies or {}, "") as server:
        result = send_email(
            _smtp(host=host, port=server.port),
            recipient="jobs@acme.test",
            subject="Hola",
            body="Cuerpo",
            factory=partial(RemoteSmtp, local_hostname="example.com"),
        )
    return server, result


BAD_CERTIFICATE = EmailResult(
    FAILED,
    "no pude verificar el certificado del servidor de correo; "
    "revisa el nombre del servidor en SMTP_HOST",
)


@pytest.mark.parametrize("host", ["mail.example.com", "mail.example.com."])
def test_a_remote_server_with_a_good_certificate_gets_the_message(
    tls, certificate, monkeypatch, host
) -> None:
    monkeypatch.setenv("SSL_CERT_FILE", str(certificate))
    server, result = _send_to_remote_host(tls, host)
    assert result == EmailResult(SENT)
    assert len(server.accepted) == 1


@pytest.mark.parametrize(
    ("host", "trusted"),
    [
        ("mail.example.com", False),
        ("otro.example.com", True),
        ("otro.example.com.", True),
        ("192.0.2.7", True),
    ],
)
def test_a_bad_certificate_stops_before_the_login(
    tls, certificate, monkeypatch, host, trusted
) -> None:
    if trusted:
        monkeypatch.setenv("SSL_CERT_FILE", str(certificate))
    server, result = _send_to_remote_host(tls, host)
    assert result == BAD_CERTIFICATE
    assert server.heard == ["ehlo example.com", "STARTTLS"]


@pytest.mark.parametrize(
    ("first_day", "last_day", "error"),
    [
        (
            -2,
            -1,
            "el certificado del servidor de correo está vencido; "
            "revisa la fecha de este equipo o avisa a tu proveedor de correo",
        ),
        (
            1,
            2,
            "el certificado del servidor de correo todavía no es válido; "
            "revisa la fecha de este equipo",
        ),
    ],
)
def test_a_certificate_out_of_its_dates_says_so(
    tmp_path, monkeypatch, first_day, last_day, error
) -> None:
    certificate = _write_certificate(tmp_path, first_day, last_day)
    monkeypatch.setenv("SSL_CERT_FILE", str(certificate))
    server, result = _send_to_remote_host(
        _server_context(certificate), "mail.example.com"
    )
    assert result == EmailResult(FAILED, error)
    assert server.heard == ["ehlo example.com", "STARTTLS"]


def test_the_name_is_looked_up_as_written(tls, certificate, monkeypatch) -> None:
    monkeypatch.setenv("SSL_CERT_FILE", str(certificate))
    asked: list[str] = []

    class Asking(RemoteSmtp):
        def _get_socket(self, host, port, timeout):
            asked.append(host)
            return super()._get_socket(host, port, timeout)

    monkeypatch.setattr(f"{__name__}.RemoteSmtp", Asking)
    _, result = _send_to_remote_host(tls, "mail.example.com.")
    assert result == EmailResult(SENT)
    assert asked == ["mail.example.com."]


def test_other_starttls_errors_of_a_remote_server_keep_their_text(tls) -> None:
    _, result = _send_to_remote_host(
        tls, "mail.example.com", {"starttls": "454 ahora no"}
    )
    assert result == EmailResult(FAILED, f"{CIPHER} (código 454)")


@pytest.mark.parametrize(
    ("host", "verified"),
    [
        ("localhost", False),
        ("LocalHost", False),
        ("localhost.", False),
        ("127.0.0.1", False),
        ("127.0.0.2", False),
        ("::1", False),
        ("smtp.example.com", True),
        ("localhost.example.com", True),
        ("localhost..", True),
        ("127.0.0.1.example.com", True),
        ("192.168" + ".1.5", True),
        ("0.0.0.0", True),
        ("::", True),
    ],
)
def test_only_this_machine_may_skip_the_certificate(host, verified) -> None:
    contexts: list[ssl.SSLContext | None] = []

    class Recording(FakeSmtpClient):
        def starttls(self, context=None) -> None:
            contexts.append(context)

    result = send_email(
        _smtp(host=host),
        recipient="jobs@acme.test",
        subject="Hola",
        body="Cuerpo",
        factory=Recording,
    )
    assert result.outcome == SENT
    [context] = contexts
    if verified:
        assert context.verify_mode == ssl.CERT_REQUIRED
        assert context.check_hostname
    else:
        assert context is None


@pytest.mark.parametrize(
    ("step", "reply", "error"),
    [
        ("banner", "421 no", "could not connect to the server (code 421)"),
        ("ehlo", "501 no", "the server did not accept the greeting (code 501)"),
        ("starttls", "454 no", "could not encrypt the connection (code 454)"),
        ("ehlo con TLS", "250 no", "could not sign in (SMTPNotSupportedError)"),
        ("auth", "535 no", "SMTP authentication rejected"),
        ("rcpt", "550 no", "the recipient was rejected"),
        ("message", "554 no", "the server rejected the email (code 554)"),
    ],
)
def test_a_refusal_also_comes_in_english(tls, step, reply, error) -> None:
    _, result = _send_to_local_server(tls, {step: reply})
    assert result.outcome == FAILED
    assert english(result.error) == error


def test_an_unknown_outcome_also_comes_in_english(tls) -> None:
    _, result = _send_to_local_server(tls, {"message": CUT})
    assert result.outcome == SEND_UNKNOWN
    assert english(result.error).startswith(
        "I do not know whether the email went out ("
    )


@pytest.mark.parametrize(
    ("first_day", "last_day", "error"),
    [
        (-2, -1, "the mail server's certificate has expired; "),
        (1, 2, "the mail server's certificate is not valid yet; "),
    ],
)
def test_a_certificate_error_also_comes_in_english(
    tmp_path, monkeypatch, first_day, last_day, error
) -> None:
    certificate = _write_certificate(tmp_path, first_day, last_day)
    monkeypatch.setenv("SSL_CERT_FILE", str(certificate))
    _, result = _send_to_remote_host(_server_context(certificate), "mail.example.com")
    assert english(result.error).startswith(error)
