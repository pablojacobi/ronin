"""Lo versionado no lleva datos personales: correos, teléfonos, rutas, IP ni tokens.

Los patrones son genéricos, así que este archivo no delata a nadie. Las palabras
propias del dueño (nombre, usuario, clientes) van en `local/personal-words.txt`, que
git ignora: una por línea, `#` comenta, sin distinguir mayúsculas. Los fallos dicen
archivo, línea y tipo, nunca el dato, porque el log del CI puede ser público; si el
dato está en el nombre del archivo, dicen solo su carpeta.

Límites aceptados: no se lee lo que esté en UTF-16 ni dentro de binarios, y un secreto
se busca por su forma o por el nombre al que se asigna, no por adivinar.
"""

from __future__ import annotations

import ipaddress
import os
import re
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

from ronin.redact import looks_like_secret
from tests.conftest import REPO

WORDS_FILE = "local/personal-words.txt"
# Sale del árbol antes de compartir nada.
EXCLUDED = "research/"
# Lo que se mira para saber si un archivo es binario; git mira lo mismo.
BINARY_BLOCK = 8000

# TEMPORAL: archivos de otra rama en curso, con el motivo. Vacío es lo normal, y una
# entrada que ya no hace falta falla.
TEMPORARY: dict[str, str] = {}

EMAIL_RE = re.compile(r"[\w.%+-]+@((?:[a-z0-9-]+\.)+[a-z]{2,})", re.IGNORECASE)
# Cuentas de servicio y «icon@2x.png».
NOBODY_RE = re.compile(r"(?:git|no-?reply)@.*|.*@\dx\.[a-z]+")
RESERVED_DOMAIN_RE = re.compile(
    r"(?:.+\.)?"
    r"(?:example\.(?:com|net|org)|yourdomain\.com|test|example|invalid|localhost)"
)
# Inventados que los tests usan porque necesitan un dominio corriente.
SAMPLE_EMAILS = frozenset(
    {
        "a@b.co",
        "a@b.com",
        "b@c.com",
        "jobs@acme.com",
        "me@evil.com",
        "tu-correo@gmail.com",
    }
)

HOME_RE = re.compile(r"(?:/Users|/home|\b[A-Z]:\\+Users)[/\\]+([\w.-]+)")
SAMPLE_USERS = frozenset(
    {"me", "name", "ronin", "runner", "ubuntu", "user", "usuario", "you"}
)

IPV4_RE = re.compile(r"(?<![\w.])\d{1,3}(?:\.\d{1,3}){3}(?![\w.]*\d)")
# Lo que va justo antes de una versión de cuatro partes: «==», «version: », «Chrome/».
VERSION_BEFORE_RE = re.compile(
    r"(?:[=<>~!^]=\s*|[~^]|\b(?i:version|versión|release|build)\W{0,5}"
    r"|\b[A-Z][A-Za-z]+/)\Z"
)
IPV6_RE = re.compile(r"(?<![\w:])(?:[0-9a-f]{0,4}:){2,7}[0-9a-f]{0,4}(?![\w:])", re.I)
SAMPLE_NETWORKS = [
    ipaddress.ip_network(network)
    for network in (
        "0.0.0.0/32",
        "127.0.0.0/8",
        "192.0.2.0/24",
        "198.51.100.0/24",
        "203.0.113.0/24",
        "10.0.0.1/32",
        "::/127",
        "2001:db8::/32",
    )
]
# Un monto de los tests del filtro de contacto y los DNS públicos.
SAMPLE_IPS = frozenset({"12.34.56.78", "8.8.8.8", "8.8.4.4", "1.1.1.1"})

PHONE_RE = re.compile(
    r"""
    (?<![\w.+-])
    (?:
        \+\d{1,3}(?:[ .\u2013\u2014-]?\(?\d{1,4}\)?){2,5}
      | \(\d{2,4}\)[ .\u2013\u2014-]?\d{3,4}[ .\u2013\u2014-]?\d{3,4}
      | 9(?:[ .\u2013\u2014-]\d{4}){2}
      | 1[ .\u2013\u2014-]\d{3}[ .\u2013\u2014-]\d{3}[ .\u2013\u2014-]\d{4}
      | \d{2,4}(?:[ \u2013\u2014-]\d{3,4}){2,3}
      | \d{3}\.\d{3}\.\d{4}
    )
    (?![\w-]|\.\d)
    | (?:\btel:|\bwa\.me/|[?&]phone=)\+?(?:\d[ .-]?){8,15}
    """,
    re.VERBOSE | re.IGNORECASE,
)
# Un número de mentira se nota: cifras seguidas («1234», «6543»), el 555 de las
# películas o ceros de relleno.
SAMPLE_PHONE_RE = re.compile(r"1234|2345|3456|5678|9876|555|000|(\d)\1{4}")

# La clave inventada de los tests de proveedores.
SAMPLE_TOKENS_RE = re.compile(r"\bsk-secret-value-123\b")
TOKEN_RE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|\beyJ[\w-]{10,}\.[\w-]{10,}\."
    r"|\b(?:ya29\.|1//0)[\w-]{20,}"
    r"|\b(?:oauth2v2_|xai-)[\w-]{16,}"
    # Una clave Fernet, como la de data.key.
    r"|(?<![\w+/=-])[\w-]{43}=(?!=)"
)
# Lo asignado a un nombre de secreto, o lo que sigue a «Bearer».
ASSIGNED_RE = re.compile(
    r"""
    (?:
        (?:token|secret|password|passwd|pass|pwd|key|credential|clave|contraseña)s?
        ["'`]?\s*(?::\s*\w+\s*=|[:=])\s*
      | \bBearer\s+
    )
    (?: "(?P<double>[^"]+)" | '(?P<single>[^']+)'
      | (?P<app>[a-z]{4}(?:\ [a-z]{4}){3}(?![^\s"'])) | (?P<bare>[^\s"'`,;]+) )
    """,
    re.VERBOSE | re.IGNORECASE,
)
# «<token>», «{token}», «$TOKEN» y «${TOKEN}».
VARIABLE_RE = re.compile(r"<[^<>]*>|\$?\{[^{}]*\}|\$\w+")
CAMEL_CASE_RE = re.compile(r"[A-Za-z]?[a-z]+(?:[A-Z][a-z]+)+")
# «https://usuario:clave@servidor»: la clave puede ser corta, así que basta que no sea
# una muestra. Puede llevar «:» y, mal escrita, «@».
URL_LOGIN_RE = re.compile(
    r"(?<=://)(?P<user>[^\s/?#:@\"'`]*):(?P<password>[^\s/?#\"'`]+)@(?=[\w\[<{$])"
)
SAMPLE_PASSWORD_RE = re.compile(
    r".|[x*.\u2026]*|(?:(?:your|my|tu|mi)[_-]?)?"
    r"(?:pass|passwd|password|pwd|pw|secret|user|token|clave|contraseña)"
    r"|.*(?:example|change-?_?me).*",
    re.IGNORECASE,
)
ONLY_X_RE = re.compile(r"x{4,}", re.IGNORECASE)


def _looks_real(value: str) -> bool:
    """Si un valor parece un secreto y no palabras, una variable o un relleno."""
    value = VARIABLE_RE.sub("", value)
    if len(value) < 12 or re.search(r"example|change-?_?me", value, re.IGNORECASE):
        return False
    if re.fullmatch(r"[a-z]{4}(?: [a-z]{4}){3}", value):
        return True  # Una contraseña de aplicación de Google.
    if re.search(r"[\s()\[\]]", value):
        return False  # Una frase o código.
    pieces = re.findall(r"[A-Za-z0-9]+", ONLY_X_RE.sub("", value))
    if any(len(piece) >= 16 and not CAMEL_CASE_RE.fullmatch(piece) for piece in pieces):
        return True
    mixes = r"(?<=[A-Za-z])(?=[0-9])|(?<=[0-9])(?=[A-Za-z])"
    return sum(len(re.findall(mixes, piece)) for piece in pieces) >= 3


def _has_token(line: str) -> bool:
    known = ONLY_X_RE.sub("", SAMPLE_TOKENS_RE.sub("", line))
    if looks_like_secret(known) or TOKEN_RE.search(known):
        return True
    return any(
        _looks_real(match[match.lastgroup]) for match in ASSIGNED_RE.finditer(line)
    )


def _ip_is_personal(text: str) -> bool:
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return False
    if text in SAMPLE_IPS:
        return False
    return not any(address in network for network in SAMPLE_NETWORKS)


def findings(line: str, words: re.Pattern[str] | None = None) -> Iterator[str]:
    """Los tipos de dato personal que trae una línea."""
    for match in URL_LOGIN_RE.finditer(line):
        password = VARIABLE_RE.sub("", match["password"])
        if not SAMPLE_PASSWORD_RE.fullmatch(password):
            yield "token"
    # Lo que va antes de la «@» de una dirección web no es un correo.
    for match in EMAIL_RE.finditer(URL_LOGIN_RE.sub("", line)):
        address, domain = match.group(0).lower(), match.group(1).lower()
        known = address in SAMPLE_EMAILS or NOBODY_RE.fullmatch(address)
        if not known and not RESERVED_DOMAIN_RE.fullmatch(domain):
            yield "correo"
    for match in HOME_RE.finditer(line):
        if match.group(1).lower() not in SAMPLE_USERS:
            yield "ruta personal"
    for pattern in (IPV4_RE, IPV6_RE):
        for match in pattern.finditer(line):
            version = VERSION_BEFORE_RE.search(line, 0, match.start())
            if not version and _ip_is_personal(match.group(0)):
                yield "IP"
    for match in PHONE_RE.finditer(line):
        digits = re.sub(r"\D", "", match.group(0))
        if 8 <= len(digits) <= 15 and not SAMPLE_PHONE_RE.search(digits):
            yield "teléfono"
    if _has_token(line):
        yield "token"
    if words is not None and words.search(line):
        yield "palabra de la lista local"


def _personal_words(path: Path) -> re.Pattern[str] | None:
    if not path.exists():
        return None
    lines = (line.strip() for line in path.read_text("utf-8").splitlines())
    words = [re.escape(line) for line in lines if line and not line.startswith("#")]
    return re.compile("|".join(words), re.IGNORECASE) if words else None


def _why_no_git(repo: Path) -> str | None:
    """Por qué aquí no se puede preguntar a git; en CI nunca es excusa."""
    if "CI" in os.environ:
        return None
    # En un worktree `.git` es un archivo.
    if not (repo / ".git").exists():
        return "esto no es un checkout de git (¿bajado como ZIP?)"
    return None if shutil.which("git") else "git no está instalado"


def _git(*args: str) -> str:
    if reason := _why_no_git(REPO):
        pytest.skip(f"{reason}: no se puede saber qué está versionado")
    return subprocess.run(
        ["git", *args], cwd=REPO, capture_output=True, text=True, check=True
    ).stdout


def _shared_files() -> list[str]:
    """Lo versionado y lo nuevo que git no ignora, para avisar antes del commit."""
    names = _git("ls-files", "-z", "--cached", "--others", "--exclude-standard")
    return sorted(
        name
        for name in set(names.split("\0"))
        if name and not name.startswith(EXCLUDED) and (REPO / name).is_file()
    )


def _places(name: str, text: str, words: re.Pattern[str] | None) -> list[str]:
    """Dónde hay datos personales en un archivo, sin repetir ninguno."""
    shown = name
    if any(findings(name, words)):
        folder = Path(name).parent
        while any(findings(str(folder), words)):
            folder = folder.parent
        shown = f"{folder}/ (el nombre del archivo trae un dato)"
    # La línea 0 es el nombre del archivo.
    return [
        f"{shown}:{number}: {kind}"
        for number, line in enumerate([name, *text.splitlines()])
        for kind in sorted(set(findings(line, words)))
    ]


def _shared_text(path: Path) -> str:
    """El texto de un archivo; vacío si es binario (un byte NUL al principio)."""
    raw = path.read_bytes()
    return "" if b"\0" in raw[:BINARY_BLOCK] else raw.decode("utf-8", "replace")


def test_shared_files_carry_no_personal_data() -> None:
    words = _personal_words(REPO / WORDS_FILE)
    found: dict[str, list[str]] = {}
    for name in _shared_files():
        if places := _places(name, _shared_text(REPO / name), words):
            found[name] = places

    stale = sorted(TEMPORARY.keys() - found.keys())
    assert not stale, f"ya no necesitan excepción: {stale}"
    real = [place for name in found.keys() - TEMPORARY for place in found[name]]
    assert not real, "datos personales en:\n" + "\n".join(sorted(real))


def test_the_scan_reaches_code_prompts_config_docs_and_tests() -> None:
    names = set(_shared_files())
    assert {
        "README.md",
        "config/rubric.yaml",
        "docs/architecture.md",
        "ronin/cli.py",
        "ronin/prompts/score.md",
        "tests/test_personal_data.py",
    } <= names
    assert not any(name.startswith(EXCLUDED) for name in names)


def test_the_local_list_is_ignored_by_git() -> None:
    assert _git("check-ignore", WORDS_FILE).strip() == WORDS_FILE
    assert not _git("ls-files", WORDS_FILE)


# Las muestras van partidas para que este archivo pase su propia revisión.
@pytest.mark.parametrize(
    ("line", "kind"),
    [
        ("escribe a ana.perez" + "@correo.cl", "correo"),
        ("Ana <ANA" + "@Empresa.COM>", "correo"),
        ("a@b.com y ana" + "@example.com.co", "correo"),
        ("cd /Users" + "/aperez/repo", "ruta personal"),
        ("HOME=/home" + "/aperez", "ruta personal"),
        ("C:" + r"\Users" + r"\aperez\repo", "ruta personal"),
        ("ssh root@8.26" + ".56.26", "IP"),
        ("host: 192.168" + ".7.21", "IP"),
        ("HOST=8.26" + ".56.26", "IP"),
        ("<8.26" + ".56.26>", "IP"),
        ("ssh/8.26" + ".56.26", "IP"),
        ("listen [2800:3f0" + ":4003::200e]", "IP"),
        ("llama al +56 9 81" + "47 2093", "teléfono"),
        ("+5698" + "1472093", "teléfono"),
        ("(02) 28" + "47 2093", "teléfono"),
        ("415-867" + "-2093", "teléfono"),
        ("415.867" + ".2093", "teléfono"),
        ("55 81" + "47 2093", "teléfono"),
        ("https://wa.me" + "/56981472093", "teléfono"),
        ("tel:" + "981472093", "teléfono"),
        ("bot 123456789" + ":" + "Ab1" * 12, "token"),
        ("ghp_" + "a1" * 18, "token"),
        ("-----BEGIN " + "PRIVATE KEY-----", "token"),
        ("llama al 9 81" + "47 2093", "teléfono"),
        ("1-415-867" + "-2093", "teléfono"),
        ("+56 9 81" + "47\u20132093", "teléfono"),
        ("UPWORK_CLIENT_SECRET=" + "4f9a1c7be2" * 2, "token"),
        ('{"client_secret": "' + "4f9a1c7be2" * 2 + '"}', "token"),
        ("  api_key: '" + "Zk8vQ2mT9xLw'", "token"),
        ("SMTP_PASSWORD=" + "qkzvwmhd" + "trnbplcx", "token"),
        ('SMTP_PASSWORD="' + "qkzv wmhd " + 'trnb plcx"', "token"),
        ("SMTP_PASSWORD=" + "qkzv wmhd " + "trnb plcx", "token"),
        ("token: str = '" + "4f9a1c7be2" * 2 + "'", "token"),
        ("oauth2v2_" + "4f9a1c7be2" * 3, "token"),
        ("xai-" + "Zk8vQ2mT9x" * 3, "token"),
        ("Zk8vQ2mT9x" * 4 + "abc" + "=", "token"),
        ("Authorization: Bearer " + "Zk8vQ2mT9x" * 2, "token"),
        ("https://ana:gato7" + "@db.acme.com/x", "token"),
        ("postgres://ana" + ":ga:to@7@localhost:5432", "token"),
        ("redis://" + ":gato7@127.0.0.1", "token"),
        ("https://${USER}" + ":gato7@{host}", "token"),
        ("eyJ" + "hbGciOiJIUzI1" + ".eyJzdWIiOiIxMjM0" + ".x", "token"),
    ],
)
def test_personal_data_is_recognised(line: str, kind: str) -> None:
    assert list(findings(line)) == [kind]


@pytest.mark.parametrize(
    "line",
    [
        "jobs@acme.test, me@example.com, @mention, git@{host}",
        "/home/ronin, /home/usuario/.config, /Users/<user>/repo",
        "http://127.0.0.1:8000, 0.0.0.0, 192.0.2.7, ::1, [::-1], 12:30:45",
        "+56 9 1234 5678, (02) 2345 6789, +1-202-555-0143",
        "2026-12-24, 2026-12-24T10:20:30, 12 500 000 filas, 1797506500",
        "sha256:" + "0f" * 32,
        "ana@yourdomain.com, ana@mail.yourdomain.com",
        "dns 8.8.8.8, 8.8.4.4 y 1.1.1.1",
        "https://user:pass@host, https://u:p@example.com, https://user:password@db.acme.com/x",
        "https://ana:<clave>@db.acme.com, https://ana:${CLAVE}@{host}",
        "https://ana:xxxx@db.acme.com, https://ana:****@db.acme.com",
        "https://ana:changeme@db.acme.com, https://x:your-token@db.acme.com",
        "http://localhost:8000/@ana, https://acme.test:8443/x?a=b@c",
        "task-management-for-people",
        "git@github.com:owner/repo.git, noreply@github.com, icon@2x.png",
        "paquete==1.22.33.44, version: 4.3.2.1, Chrome/120.0.6099.109",
        "/home/runner/work, /home/ubuntu, /Users/you/repo",
        "sk-xxxxxxxxxxxxxxxxxxxxxxxx, xai-xxxxxxxxxxxxxxxxxxxxxxxx",
        "123456789:" + "x" * 35,
        "API_KEY=" + "x" * 32,
        "API_KEY=<pega-aquí-tu-clave-de-32-caracteres>",
        "API_KEY=changeme1a2b3c4d5e6f, TOKEN=example-1a2b3c4d5e6f",
        "TOKEN=$UPWORK_ACCESS_TOKEN, TOKEN=${UPWORK_ACCESS_TOKEN}",
        "FREELANCER_TOKEN=tu-token-personal",
        "Authorization: Bearer <token>, f'Bearer {token}'",
        "token = settings.telegram_bot_token, key=lambda lead: lead.id",
        'key = hashlib.sha256(b"freelancer:40872001").hexdigest()',
        'JOB_KEY = "marketplaceJobPosting", LIMIT_KEY = "rate_limit_notified"',
    ],
)
def test_samples_and_plain_numbers_pass(line: str) -> None:
    assert list(findings(line)) == []


def test_the_local_list_finds_its_words_and_never_prints_them(tmp_path) -> None:
    path = tmp_path / "words.txt"
    assert _personal_words(path) is None
    path.write_text("# solo comentarios\n\n", encoding="utf-8")
    assert _personal_words(path) is None
    path.write_text("# cliente\nPalabra Rara\nc++\n", encoding="utf-8")
    words = _personal_words(path)
    assert list(findings("una PALABRA RARA y C++", words)) == [
        "palabra de la lista local"
    ]
    assert list(findings("una palabra corriente", words)) == []


def test_binary_content_is_skipped_but_not_text_nor_the_name(tmp_path) -> None:
    address = "ana.perez" + "@correo.cl"
    path = tmp_path / "a.bin"
    path.write_bytes(b"\x89PNG\0" + address.encode())
    assert _places("a.bin", _shared_text(path), None) == []
    assert _places(f"docs/{address}.png", _shared_text(path), None) == [
        "docs/ (el nombre del archivo trae un dato):0: correo"
    ]
    # Sin NUL al principio se lee entero, aunque no sea UTF-8 o traiga un NUL después.
    for raw in (b"\xff\xfe ", b"a" * BINARY_BLOCK + b"\0 "):
        path.write_bytes(raw + address.encode())
        assert _places("a.txt", _shared_text(path), None) == ["a.txt:1: correo"]


def test_a_file_named_after_the_data_is_not_named() -> None:
    address = "ana.perez" + "@correo.cl"
    hidden = " (el nombre del archivo trae un dato)"
    assert _places(f"docs/{address}.txt", f"\n{address}", None) == [
        f"docs/{hidden}:0: correo",
        f"docs/{hidden}:2: correo",
    ]
    assert _places(f"docs/{address}/a.txt", "", None) == [f"docs/{hidden}:0: correo"]
    assert _places(f"{address}.txt", "", None) == [f"./{hidden}:0: correo"]
    assert _places("docs/a.txt", address, None) == ["docs/a.txt:1: correo"]


def test_without_git_the_scan_is_skipped_except_in_ci(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setattr(f"{__name__}.REPO", tmp_path)
    with pytest.raises(pytest.skip.Exception, match="no es un checkout de git"):
        _shared_files()

    (tmp_path / ".git").touch()
    assert _why_no_git(tmp_path) is None
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(pytest.skip.Exception, match="git no está instalado"):
        _shared_files()

    monkeypatch.setenv("CI", "true")
    with pytest.raises(subprocess.CalledProcessError):
        _shared_files()
