"""Enlaces y dominios permitidos en un borrador."""

from __future__ import annotations

import re
from collections.abc import Collection, Iterator
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote

from ..config import CONTACT_CHANNEL_DOMAINS, contact_channel

URL_RE = re.compile(r"(?:https?://|www\.)[^\s<>()]+", re.IGNORECASE)
# Que el punto esté cerca se mira antes: sin eso, «a-a-a…» se relee en cada guion.
_LABELS = r"(?:(?=[a-z0-9-]{1,63}+\.)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
_DOMAIN = rf"(?<![\w@.])({_LABELS}[a-z]{{2,}})(?:/[^\s<>()]*)?"
DOMAIN_RE = re.compile(_DOMAIN, re.IGNORECASE)
# O una fila de partes que no llega a dominio, para no buscar otra vez desde cada una.
_DOMAIN_OR_LABELS_RE = re.compile(rf"{_DOMAIN}|(?<![\w@.]){_LABELS}", re.IGNORECASE)
MAILTO_RE = re.compile(r"(?<![\w])mailto:[^\s<>()]+", re.IGNORECASE)
# Lo segundo es un corchete que no llega a enlace, para no releerlo desde el siguiente.
_MARKDOWN_LINK_RE = re.compile(
    r"\[([^\]]*)\]\(([^)\s]+)(?:\s+[^)]*)?\)|\[[^\]]*",
)
ALLOWED_DOMAINS = frozenset({"node.js", "next.js", "vue.js", "asp.net", "socket.io"})
KNOWN_TOOL_DOMAINS = frozenset(
    {
        "frame.io",
        "make.com",
        "monday.com",
        "fly.io",
        "n8n.io",
        "fal.ai",
        "draw.io",
        "customer.io",
        "close.com",
        "copy.ai",
        "jasper.ai",
        "character.ai",
        "x.ai",
        "otter.ai",
        "clay.com",
        "apollo.io",
        "instantly.ai",
        "retool.com",
        "bubble.io",
        "render.com",
        "amazon.com",
        "booking.com",
        "salesforce.com",
        "builder.io",
        "segment.io",
        "pinecone.io",
        "notion.so",
        "zapier.com",
        "airtable.com",
        "clickup.com",
        "asana.com",
        "trello.com",
        "linear.app",
        "figma.com",
        "loom.com",
        "descript.com",
        "supabase.co",
        "vercel.com",
        "netlify.com",
        "firebase.google.com",
        "openai.com",
        "anthropic.com",
        "huggingface.co",
        "stripe.com",
        "twilio.com",
        "shopify.com",
        "coda.io",
        "miro.com",
        "canva.com",
        "wise.com",
        "hey.com",
    }
)
ALLOWED_TLDS = frozenset(
    {
        "py",
        "js",
        "ts",
        "tsx",
        "jsx",
        "json",
        "yaml",
        "yml",
        "md",
        "txt",
        "sh",
        "sql",
        "html",
        "css",
        "go",
        "rs",
        "rb",
        "java",
        "c",
        "cpp",
        "h",
        "php",
        "cs",
        "swift",
        "kt",
        "xml",
        "toml",
        "ini",
        "env",
        "lock",
    }
)
CONTACT_TLDS = frozenset(
    {
        "com",
        "net",
        "org",
        "io",
        "dev",
        "me",
        "co",
        "app",
        "ai",
        "xyz",
        "info",
        "biz",
        "us",
        "cl",
        "es",
        "uk",
        "de",
        "fr",
        "br",
        "mx",
        "ar",
        "pe",
        "tv",
        "gg",
        "ly",
        "sh",
        "site",
        "online",
        "tech",
        "store",
        "shop",
        "club",
        "pro",
        "name",
    }
)


def _domains(text: str) -> Iterator[re.Match[str]]:
    """Lo mismo que `DOMAIN_RE.finditer`, en tiempo lineal."""
    return (match for match in _DOMAIN_OR_LABELS_RE.finditer(text) if match[1])


def _markdown_links(text: str) -> Iterator[re.Match[str]]:
    # Tras el último paréntesis no cierra ninguno.
    found = _MARKDOWN_LINK_RE.finditer(text, 0, text.rfind(")") + 1)
    return (match for match in found if match[2])


def _is_tool_name(match: re.Match[str]) -> bool:
    """Nombre de herramienta escrito tal cual, sin esquema ni subdominio."""
    domain = match.group(1).lower()
    if domain not in KNOWN_TOOL_DOMAINS:
        return False
    token = match.group(0).rstrip(".,;:!?)]}>\"'")
    if token.lower() == domain:
        tail = match.string[match.end() : match.end() + 2]
        if not tail:
            return True
        following = tail[0]
        if following in "/@":
            return False
        if following in "?#:":
            return len(tail) == 1 or tail[1].isspace()
        return True
    segment = token[len(domain) + 1 :]
    for possessive in ("'s", "’s"):
        if segment.endswith(possessive):
            segment = segment[: -len(possessive)]
            break
    if not segment or "/" in segment:
        return False
    if segment.lower() in KNOWN_TOOL_DOMAINS:
        return True
    return segment.isalnum() and (segment[0].isupper() or segment == "n8n")


def _fully_decode(value: str) -> str | None:
    current = value
    for _ in range(5):
        decoded = unquote(current)
        if decoded == current:
            return current
        current = decoded
    return None


def _contains_contact_channel(value: str) -> bool:
    decoded = _fully_decode(value)
    if decoded is None:
        return True
    lowered = decoded.lower()
    if not any(domain in lowered for domain in CONTACT_CHANNEL_DOMAINS):
        return False
    if contact_channel(decoded):
        return True
    for match in URL_RE.finditer(decoded):
        token = match.group(0)
        if contact_channel(token):
            return True
        for piece in re.split(r"[/=?&;#,\\]+", token):
            if contact_channel(piece):
                return True
    return any(contact_channel(match.group(1)) for match in _domains(decoded))


_PATH_SEGMENT_RE = re.compile(r"[A-Za-z0-9._~-]+")


def _path_segments_allowed(remainder: str) -> bool:
    for segment in remainder.removeprefix("/").split("/"):
        if not segment or not _PATH_SEGMENT_RE.fullmatch(segment):
            return False
        core = segment.strip(".")
        if not core:
            return False
        exempt = core.lower() in ALLOWED_DOMAINS or core.lower() in KNOWN_TOOL_DOMAINS
        if "." in core:
            extension = core.rsplit(".", 1)[-1].lower()
            if extension in CONTACT_TLDS and not exempt:
                return False
        # Por si se añade un canal cuyo TLD no está en CONTACT_TLDS.
        if contact_channel(segment) and not exempt:
            return False
    return True


def _posting_link_usable(link: str) -> bool:
    if _contains_contact_channel(link):
        return False
    host = _normalize_link(link).split("/", 1)[0]
    return not _domain_is_code(host)


def posting_permitted_links(job: dict) -> list[str]:
    """Enlaces y hosts que el anuncio permite usar en una propuesta."""
    texts = [str(job.get("title") or ""), str(job.get("description") or "")]
    questions = job.get("screening_questions") or []
    if isinstance(questions, list):
        texts.extend(str(item) for item in questions)
    links: list[str] = []
    seen: set[str] = set()
    for text in texts:
        for match in URL_RE.finditer(text):
            token = match.group(0)
            if token.lower() not in seen:
                seen.add(token.lower())
                links.append(token)
        for match in _domains(text):
            for token in (match.group(0), match.group(1)):
                if token.lower() not in seen:
                    seen.add(token.lower())
                    links.append(token)
    return [link for link in links if _posting_link_usable(link)]


@dataclass(frozen=True)
class Site:
    """El sitio donde el cliente lee la carta."""

    label: str = ""
    hosts: tuple[str, ...] = ()
    """Dominios que la carta puede nombrar."""

    @property
    def outside(self) -> str:
        return f"fuera de {self.label}" if self.label else "fuera del portal"

    def owns(self, domain: str) -> bool:
        return any(domain == own or domain.endswith(f".{own}") for own in self.hosts)


NO_SITE = Site()


def _offending_url_matches(
    text: str,
    allowed_links: list[str] | None = None,
    posting_links: list[str] | None = None,
    site: Site = NO_SITE,
) -> Iterator[re.Match[str]]:
    named = {_normalize_link(link) for link in posting_links or ()}
    for match in URL_RE.finditer(text):
        token = match.group(0)
        # Antes del permiso: un enlace de upwork.com puede redirigir a un canal.
        if _contains_contact_channel(token):
            yield match
            continue
        if _link_is_permitted(token, allowed_links, named):
            continue
        host = re.sub(r"^https?://", "", token, flags=re.IGNORECASE)
        host = re.sub(r"^www\.", "", host, flags=re.IGNORECASE)
        host = host.split("/")[0].lower()
        if not site.owns(host):
            yield match


def _offending_domain_matches(
    text: str,
    allowed_links: list[str] | None = None,
    posting_links: list[str] | None = None,
    site: Site = NO_SITE,
) -> Iterator[re.Match[str]]:
    named = {_normalize_link(link) for link in posting_links or ()}
    for match in _domains(text):
        domain = match.group(1).lower()
        if _is_tool_name(match):
            continue
        # Un canal se rechaza aunque las listas de abajo lo dejen pasar.
        if contact_channel(domain):
            yield match
            continue
        if domain in ALLOWED_DOMAINS:
            continue
        if site.owns(domain):
            continue
        tld = domain.rsplit(".", 1)[-1]
        if tld in ALLOWED_TLDS:
            continue
        if _link_is_permitted(match.group(0), allowed_links, named):
            continue
        if tld in CONTACT_TLDS:
            yield match


_LINK_PUNCT = ".,;:!?)]}>\"'"
_CONNECTOR_RE = re.compile(r"(?i)(?:^|(?<=[\s(\[]))(?:at|here|en|aquí)\s*+(?::\s*+)?$")


def _normalize_link(value: str) -> str:
    link = value.strip().lower()
    link = re.sub(r"^https?://", "", link)
    link = re.sub(r"^www\.", "", link)
    link = link.rstrip(_LINK_PUNCT)
    return link.rstrip("/")


def _link_allowed(value: str, allowed_links: list[str]) -> bool:
    candidate = _normalize_link(value)
    if not candidate:
        return False
    for entry in allowed_links:
        base = _normalize_link(entry)
        if not base:
            continue
        if candidate == base:
            return True
        if candidate.startswith(base) and candidate[len(base) :].startswith("/"):
            return True
    return False


def _posting_link_allowed(value: str, named: Collection[str]) -> bool:
    """`named` trae los enlaces del anuncio ya normalizados."""
    candidate = _normalize_link(value)
    if not candidate:
        return False
    if _contains_contact_channel(value):
        return False
    return candidate in named


def _configured_link_allowed(value: str, allowed_links: list[str]) -> bool:
    probe = value.strip()
    probe = re.sub(r"^[a-z][a-z0-9+.-]*://", "", probe, flags=re.IGNORECASE)
    probe = re.sub(r"^www\.", "", probe, flags=re.IGNORECASE)
    probe = probe.rstrip("/").rstrip("\"'”’)]}>!?,;:")
    if probe.endswith("/.."):
        return False
    candidate = _normalize_link(value)
    if not candidate:
        return False
    for entry in allowed_links:
        base = _normalize_link(entry)
        if not base:
            continue
        if candidate == base:
            return True
        if not (candidate.startswith(base) and candidate[len(base) :].startswith("/")):
            continue
        remainder = candidate[len(base) :]
        if not _path_segments_allowed(remainder):
            continue
        return True
    return False


def _link_is_permitted(
    value: str,
    allowed_links: list[str] | None,
    named: Collection[str],
) -> bool:
    if _contains_contact_channel(value):
        return False
    if _posting_link_allowed(value, named):
        return True
    return _configured_link_allowed(value, list(allowed_links or []))


def _is_owner_email(value: str, owner_email: str | None) -> bool:
    if not owner_email:
        return False
    return value.strip().rstrip(_LINK_PUNCT).lower() == owner_email.strip().lower()


def _keep_tail(token: str) -> str:
    core = token.rstrip(_LINK_PUNCT)
    return token[len(core) :]


def _drop_connector(chunks: list[str]) -> None:
    # Lo vacío se saca, para no recorrerlo otra vez con cada enlace.
    while chunks and not chunks[-1]:
        chunks.pop()
    if chunks:
        chunks[-1] = _CONNECTOR_RE.sub("", chunks[-1])


def _rewrite(
    text: str, matches: Iterator[re.Match[str]], action: Any
) -> tuple[str, bool]:
    chunks: list[str] = []
    last = 0
    removed = False
    for match in matches:
        chunks.append(text[last : match.start()])
        replacement = action(match)
        if replacement is None:
            chunks.append(match.group(0))
        else:
            removed = True
            _drop_connector(chunks)
            chunks.append(replacement)
        last = match.end()
    chunks.append(text[last:])
    return "".join(chunks), removed


def _tidy_text(text: str) -> str:
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"(?<!\s)\s+([.,;:!?)])", r"\1", text)
    return text.strip()


def _domain_is_code(domain: str) -> bool:
    if domain in ALLOWED_DOMAINS:
        return True
    return domain.rsplit(".", 1)[-1] in ALLOWED_TLDS


def strip_unlisted_links(
    text: str, allowed_links: list[str], owner_email: str | None = None
) -> tuple[str, bool]:
    """Quita los enlaces que no están en la lista permitida y avisa si quitó algo."""
    allowed = list(allowed_links)
    removed = False

    def markdown_action(match: re.Match[str]) -> str | None:
        return None if _link_allowed(match.group(2), allowed) else match.group(1)

    text, changed = _rewrite(text, _markdown_links(text), markdown_action)
    removed = removed or changed

    def mailto_action(match: re.Match[str]) -> str | None:
        address = match.group(0)[len("mailto:") :]
        return None if _is_owner_email(address, owner_email) else ""

    text, changed = _rewrite(text, MAILTO_RE.finditer(text), mailto_action)
    removed = removed or changed

    def url_action(match: re.Match[str]) -> str | None:
        token = match.group(0)
        return None if _link_allowed(token, allowed) else _keep_tail(token)

    text, changed = _rewrite(text, URL_RE.finditer(text), url_action)
    removed = removed or changed

    def bare_action(match: re.Match[str]) -> str | None:
        token = match.group(0)
        domain = match.group(1).lower()
        if _is_tool_name(match) or _domain_is_code(domain):
            return None
        return None if _link_allowed(token, allowed) else _keep_tail(token)

    text, changed = _rewrite(text, _domains(text), bare_action)
    removed = removed or changed
    return _tidy_text(text), removed


def _mask_allowed_links(
    text: str, allowed_links: list[str], owner_email: str | None = None
) -> str:
    """Reemplaza enlaces permitidos para que el chequeo de contacto los ignore."""
    allowed = list(allowed_links)

    def markdown_action(match: re.Match[str]) -> str | None:
        return "LINK" if _link_allowed(match.group(2), allowed) else None

    masked, _ = _rewrite(text, _markdown_links(text), markdown_action)

    def mailto_action(match: re.Match[str]) -> str | None:
        address = match.group(0)[len("mailto:") :]
        return "LINK" if _is_owner_email(address, owner_email) else None

    masked, _ = _rewrite(masked, MAILTO_RE.finditer(masked), mailto_action)

    def url_action(match: re.Match[str]) -> str | None:
        return "LINK" if _link_allowed(match.group(0), allowed) else None

    masked, _ = _rewrite(masked, URL_RE.finditer(masked), url_action)

    def bare_action(match: re.Match[str]) -> str | None:
        domain = match.group(1).lower()
        if _is_tool_name(match) or _domain_is_code(domain):
            return None
        return "LINK" if _link_allowed(match.group(0), allowed) else None

    masked, _ = _rewrite(masked, _domains(masked), bare_action)
    return masked
