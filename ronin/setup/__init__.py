"""`ronin setup`: de unas preguntas, o de un YAML, a una configuración completa."""

from __future__ import annotations

import getpass
import os
import re
import sys
import warnings
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import yaml

from ..config import (
    ConfigError,
    Settings,
    _check_tree,
    saved_language,
)
from ..i18n import command, tr
from ..preflight import broken_link, is_broken_link, resolve_paths, run_check
from ..reading import ReadError, looped_link
from ..redact import redact
from .plan import (
    PLAN_FILES,
    Language,
    append_lines,
    build_files,
    config_lock,
    missing_files,
    private_dir,
    write_new,
)
from .questions import (
    QUESTIONS,
    REQUIRED,
    SEARCHES,
    THOUSANDS_RE,
    AnswerError,
    Answers,
    Question,
    only_python_board,
)
from .secrets import (
    CHAT_ID,
    TELEGRAM_ENV,
    TOKEN,
    SecretFile,
    env_text,
    pending_file,
    secret_files,
    secret_paths,
)
from .telegram import Sender, TelegramError, fetch_senders, verify_token

_TOKEN_RE = re.compile(r"\d{6,}:[A-Za-z0-9_-]{30,}")
_YES = {"s", "si", "sí", "y", "yes"}


class NoTerminal(EOFError):
    """La terminal no permite ocultar lo que se escribe."""


def ask_hidden(prompt: str) -> str:
    """getpass, pero sin su salida de emergencia: mostrar lo que se escribe."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return getpass.getpass(prompt)
        except getpass.GetPassWarning:
            raise NoTerminal from None


@dataclass(slots=True)
class Console:
    language: Language
    ask: Callable[[str], str] = input
    ask_secret: Callable[[str], str] = ask_hidden
    senders: Callable[[str], list[Sender]] = fetch_senders
    verify: Callable[[str], None] = verify_token
    wrote: bool = False
    """True desde que se empieza a escribir el primer archivo."""

    def tr(self, es: str, en: str) -> str:
        return tr(self.language, es, en)

    def say(self, es: str, en: str) -> None:
        print(self.tr(es, en))


def _shown(default: Any) -> str:
    if default is REQUIRED or default is None or default == []:
        return ""
    text = ", ".join(default) if isinstance(default, list) else str(default)
    return f" [{text}]"


def _read(question: Question, console: Console, default: Any) -> Any:
    text = console.tr(question.es, question.en) + _shown(default) + ": "
    if not question.lines:
        return console.ask(text).strip()
    print(text + console.tr("(línea vacía para terminar)", "(empty line to finish)"))
    items: list[str] = []
    while item := console.ask("- ").strip():
        items.append(item)
    return items


def _ask(question: Question, console: Console, answers: Answers) -> Any:
    default = question.default_for(answers)
    for es, en in question.options(answers) if question.options else ():
        console.say(f"  {es}", f"  {en}")
    while True:
        value = _read(question, console, default)
        if value in ("", []):
            if default is not REQUIRED:
                return default
            console.say("  hace falta una respuesta", "  an answer is needed")
            continue
        try:
            return question.parse(value)
        except AnswerError as exc:
            console.say(f"  {exc.es}", f"  {exc.en}")


def ask_answers(console: Console, missing: list[str]) -> Answers:
    """Pregunta solo lo que usan los archivos que faltan."""
    answers: Answers = {}
    for question in QUESTIONS:
        if not question.when(answers) or not set(question.files) & set(missing):
            continue
        answers[question.key] = _ask(question, console, answers)
        if question.key == "ui_language":
            console.language.ui_language = answers["ui_language"]
    return answers


def _flatten(value: dict, prefix: str = "") -> dict[str, Any]:
    flat: dict[str, Any] = {}
    for key, item in value.items():
        if isinstance(item, dict):
            flat.update(_flatten(item, f"{prefix}{key}."))
        elif item is not None:
            flat[f"{prefix}{key}"] = item
    return flat


class _AnswersLoader(yaml.SafeLoader):
    """Deja como texto un 1.000 sin comillas: YAML lo leería como 1."""

    def construct_yaml_float(self, node: yaml.ScalarNode) -> float | str:
        if THOUSANDS_RE.fullmatch(node.value):
            return node.value
        return super().construct_yaml_float(node)


_AnswersLoader.add_constructor(
    "tag:yaml.org,2002:float", _AnswersLoader.construct_yaml_float
)


def _load_answers_yaml(path: Path) -> object:
    """El contenido del archivo. Ningún error lo cita: podría traer un secreto."""
    try:
        text = path.read_text(encoding="utf-8")
        if any(isinstance(token, yaml.AliasToken) for token in yaml.scan(text)):
            raise AnswerError(
                f"{path} no admite alias de YAML (*nombre): repite el valor, o ponlo "
                "entre comillas si el texto empieza con *",
                f"{path} does not accept YAML aliases (*name): repeat the value, or "
                "put it in quotes if the text starts with *",
            )
        data = yaml.load(text, Loader=_AnswersLoader)  # noqa: S506
        _check_tree(data, path)
        return data
    except AnswerError:
        raise
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        kind = type(exc).__name__
        mark = getattr(exc, "problem_mark", None)
        es = f"{kind}, línea {mark.line + 1}" if mark else kind
        en = f"{kind}, line {mark.line + 1}" if mark else kind
        raise AnswerError(
            f"no se pudo leer {path} como YAML ({es})",
            f"{path} could not be read as YAML ({en})",
        ) from None
    except (ConfigError, RecursionError):
        raise AnswerError(
            f"{path} trae un número demasiado grande o demasiados niveles",
            f"{path} has a number that is too large or too many levels",
        ) from None
    except Exception:  # noqa: BLE001
        # PyYAML deja pasar los suyos: 2024-13-45 es un ValueError.
        raise AnswerError(
            f"{path} trae una fecha o un número que no existe; si es un texto, "
            "escríbelo entre comillas",
            f"{path} has a date or a number that does not exist; if it is a text, "
            "put it in quotes",
        ) from None


def _read_answers_file(path: Path) -> dict:
    data = _load_answers_yaml(path)
    if not isinstance(data, dict):
        raise AnswerError(
            f"{path} debe ser un objeto YAML", f"{path} must be a YAML object"
        )
    found = list(secret_paths(data))
    if found:
        names = ", ".join(found)
        raise AnswerError(
            f"el archivo de respuestas no admite secretos: quita {names}. Se piden "
            f"sin mostrarlos con `{command('setup')}`, o se escriben en su archivo "
            ".env",
            f"the answers file does not accept secrets: remove {names}. "
            f"`{command('setup')}` asks for them without showing them, or write "
            "them in their .env file",
        )
    return data


# Lo inventado de `config/answers.example.yaml` que ninguna persona comparte.
EXAMPLE_ANSWERS = {
    "profile.name": "Nombre Inventado",
    "profile.location": "Ciudad Ejemplo",
    "profile.facts": "Mantengo una API de reservas en Python con pruebas automáticas.",
}


def _is_example(key: str, value: object) -> bool:
    example = EXAMPLE_ANSWERS.get(key)
    if example is None:
        return False
    return example in value if isinstance(value, list) else value == example


def load_answers(path: Path, language: Language) -> Answers:
    """Las mismas preguntas, respondidas por un YAML. Junta todos los errores."""
    raw = _flatten(_read_answers_file(path))
    if raw.get("ui_language") in ("es", "en"):
        language.ui_language = raw["ui_language"]
    answers: Answers = {}
    problems: list[tuple[str, str]] = []
    unknown = [key for key in raw if key not in {item.key for item in QUESTIONS}]
    problems += [
        (f"{key}: clave desconocida", f"{key}: unknown key") for key in unknown
    ]
    for question in QUESTIONS:
        if not question.when(answers):
            continue
        key = question.key
        value = raw.get(key)
        try:
            if value is not None:
                answers[key] = question.parse(value)
            elif (default := question.default_for(answers)) is not REQUIRED:
                answers[key] = default
            else:
                raise AnswerError("falta", "it is missing")
        except AnswerError as exc:
            problems.append((f"{key}: {exc.es}", f"{key}: {exc.en}"))
    problems += [
        (
            f"{key}: sigue siendo la del ejemplo; escribe la tuya",
            f"{key}: it is still the example's; write your own",
        )
        for key, value in answers.items()
        if _is_example(key, value)
    ]
    if not problems:
        problems += [
            (
                f"{key}: no se usa con llm.provider {answers['llm.provider']}",
                f"{key}: not used with llm.provider {answers['llm.provider']}",
            )
            for key in raw
            if key not in answers
        ]
    if problems:
        raise AnswerError(
            "\n".join([f"respuestas inválidas en {path}:", *(p[0] for p in problems)]),
            "\n".join([f"invalid answers in {path}:", *(p[1] for p in problems)]),
        )
    return answers


def _ask_chat_id(console: Console, token: str) -> int | None:
    """El chat id, confirmado por el dueño; None si Telegram rechaza el token."""
    while True:
        console.say(
            "Abre tu bot en Telegram, mándale cualquier mensaje y presiona Enter "
            "aquí; o escribe tu chat id.",
            "Open your bot in Telegram, send it any message and press Enter here; "
            "or type your chat id.",
        )
        typed = console.ask("chat id: ").strip()
        if typed:
            if typed.isascii() and typed.isdigit() and int(typed) > 0:
                return int(typed)
            console.say(
                "  el chat id es un número positivo",
                "  the chat id is a positive number",
            )
            continue
        try:
            senders = console.senders(token)
        except TelegramError as exc:
            console.say(f"  {exc.es}", f"  {exc.en}")
            if exc.bad_token:
                return None
            continue
        if not senders:
            console.say("  todavía no hay mensajes", "  there are no messages yet")
        for sender in senders:
            question = console.tr("¿Eres tú", "Is this you")
            choices = console.tr("(s, n)", "(y, n)")
            reply = console.ask(
                f"{question}: {sender.name}, chat id {sender.chat_id}? {choices}: "
            )
            if reply.strip().lower() in _YES:
                return sender.chat_id


def _finish_telegram(console: Console, config_dir: Path) -> dict[str, str]:
    """Pide el chat id que falta con el token que ya estaba, que no se cambia."""
    token = Settings.load(config_dir).telegram_bot_token or ""
    chat_id = None
    if _TOKEN_RE.fullmatch(token):
        try:
            console.verify(token)
            chat_id = _ask_chat_id(console, token)
        except TelegramError as exc:
            console.say(f"  {exc.es}", f"  {exc.en}")
            if not exc.bad_token:
                chat_id = _ask_chat_id(console, token)
    if chat_id is not None:
        return {CHAT_ID: str(chat_id)}
    console.say(
        f"  {TOKEN} ya tiene un valor y no sirve: corrígelo en "
        f"{config_dir / TELEGRAM_ENV}",
        f"  {TOKEN} already has a value and it does not work: fix it in "
        f"{config_dir / TELEGRAM_ENV}",
    )
    return {}


def _ask_telegram(console: Console, names: tuple[str, ...]) -> dict[str, str]:
    while token := console.ask_secret(f"{TOKEN}: ").strip():
        if not _TOKEN_RE.fullmatch(token):
            console.say(
                "  no tiene la forma de un token de bot",
                "  it does not look like a bot token",
            )
            continue
        try:
            console.verify(token)
        except TelegramError as exc:
            console.say(f"  {exc.es}", f"  {exc.en}")
            if exc.bad_token:
                continue
            console.say(
                "  el token queda sin verificar", "  the token was not verified"
            )
        if CHAT_ID not in names:
            return {TOKEN: token}
        chat_id = _ask_chat_id(console, token)
        if chat_id is not None:
            return {TOKEN: token, CHAT_ID: str(chat_id)}
    return {}


def _print_page(console: Console, item: SecretFile) -> None:
    for page in item.pages:
        console.say(f"    se crea en {page}", f"    created at {page}")


def _ask_secret_file(
    console: Console, config_dir: Path, item: SecretFile
) -> dict[str, str]:
    """Los valores escritos; vacío si el dueño lo deja para después."""
    hint = console.tr(
        "opcional; vacío para omitirlo" if item.optional else "vacío para dejarlo",
        "optional; empty to skip it"
        if item.optional
        else "empty to leave it for later",
    )
    print(f"\n{item.name}, {console.tr(item.es, item.en)} ({hint})")
    _print_page(console, item)
    if item.name == TELEGRAM_ENV:
        if TOKEN not in item.variables:
            return _finish_telegram(console, config_dir)
        return _ask_telegram(console, item.variables)
    values: dict[str, str] = {}
    for name in item.variables:
        value = "".join(console.ask_secret(f"{name}: ").split())
        if value:
            values[name] = value
    return values


def _print_files(
    console: Console, config_dir: Path, names: list[str], es: str, en: str
) -> None:
    if names:
        print(f"\n{console.tr(es, en)}")
        for name in names:
            print(f"  {config_dir / name}")


def _print_pending(
    console: Console, config_dir: Path, pending: list[SecretFile]
) -> None:
    if not pending:
        return
    console.say(
        "\nFalta que completes tú estos archivos (modo 600, una línea NOMBRE=valor por "
        f"variable). `{command('setup')}` en una terminal te los pide sin "
        "mostrarlos:",
        "\nYou still have to fill in these files (mode 600, one NAME=value line per "
        f"variable). `{command('setup')}` in a terminal asks for them without "
        "showing them:",
    )
    for item in pending:
        note = console.tr(" (opcional)", " (optional)") if item.optional else ""
        print(f"  {config_dir / item.name}: {', '.join(item.variables)}{note}")
        _print_page(console, item)


def _write(
    interactive: bool,
    answers: Answers,
    missing: list[str],
    console: Console,
    config_dir: Path,
) -> list[SecretFile]:
    """Escribe lo que falta y dice qué hizo. Devuelve los secretos sin completar."""
    written: list[str] = []
    for name, text in build_files(answers, missing, console.language).items():
        console.wrote = True
        if write_new(config_dir / name, text):
            written.append(name)
    try:
        secrets = secret_files(config_dir)
        incomplete = [pending_file(config_dir, item) for item in secrets]
    except (ConfigError, OSError, ValueError):
        # Un archivo que ya estaba no se puede leer: el check de abajo dice cuál.
        secrets, incomplete = [], []
    pending: list[SecretFile] = []
    completed: list[str] = []
    for item in filter(None, incomplete):
        path = config_dir / item.name
        values = _ask_secret_file(console, config_dir, item) if interactive else {}
        console.wrote = console.wrote or bool(values)
        if values and os.path.lexists(path):
            append_lines(path, env_text(values))
            completed.append(item.name)
        elif values and write_new(path, env_text(values)):
            written.append(item.name)
        else:
            values = {}
        rest = tuple(name for name in item.variables if name not in values)
        if rest:
            pending.append(replace(item, variables=rest))
    done = written + completed
    kept = [name for name in PLAN_FILES if name not in done]
    kept += [
        item.name
        for item in secrets
        if item.name not in done and os.path.lexists(config_dir / item.name)
    ]

    _print_files(console, config_dir, written, "Archivos escritos:", "Files written:")
    _print_files(
        console,
        config_dir,
        completed,
        "Se agregó lo que faltaba en:",
        "Added what was missing in:",
    )
    _print_files(
        console,
        config_dir,
        kept,
        "Ya existían y no se tocaron:",
        "Already there, left untouched:",
    )
    _print_pending(console, config_dir, pending)
    return pending


def _stop_at_broken_links(config_dir: Path, data_dir: Path) -> None:
    """No hay forma de saber a dónde quería apuntar el dueño: lo resuelve él."""
    paths = [config_dir, data_dir]
    if config_dir.is_dir():
        paths += [config_dir / name for name in PLAN_FILES]
        paths += sorted(config_dir.glob("*.env"))
    for path in paths:
        if looped_link(path) is not None:
            loop = ReadError(path)
            raise AnswerError(str(loop), loop.en)
        if is_broken_link(path):
            text = broken_link(path)
            raise AnswerError(f"{text}; {text.fix_es}", f"{text.en}; {text.fix_en}")


def _setup(answers_file: Path | None, console: Console) -> int:
    config_dir, data_dir = resolve_paths()
    _stop_at_broken_links(config_dir, data_dir)
    created = not config_dir.exists()
    private_dir(config_dir)
    # Desde antes de preguntar: si otro setup lo tomara después, se perderían las
    # respuestas.
    with config_lock(config_dir):
        missing = missing_files(config_dir)
        try:
            if answers_file is not None:
                answers = load_answers(answers_file, console.language)
            else:
                answers = ask_answers(console, missing)
        except BaseException:
            if created:
                # Solo se borra si sigue vacío.
                with suppress(OSError):
                    config_dir.rmdir()
            raise
        if SEARCHES in missing and only_python_board(answers):
            console.say(
                "\npython.org solo publica trabajos de Python, y tus palabras no "
                "hablan de Python. Si no te sirve, quita `pythonorg` de "
                f"{config_dir / SEARCHES}",
                "\npython.org only has Python jobs, and your words are not about "
                "Python. If it is no use to you, remove `pythonorg` from "
                f"{config_dir / SEARCHES}",
            )
        private_dir(data_dir)
        pending = _write(answers_file is None, answers, missing, console, config_dir)

    print(f"\n{command('check')}")
    sys.stdout.flush()
    code = run_check()
    sys.stderr.flush()
    if code == 0:
        console.say(
            "\nListo. Atiende los avisos de arriba, si hay, y corre:",
            "\nReady. Take care of the warnings above, if any, and run:",
        )
        print(f"  {command('run')}")
    else:
        console.say(
            "\nResuelve lo que marcó el check y vuelve a correr:",
            "\nFix what the check found and run again:",
        )
        print(f"  {command('setup')}" if pending else f"  {command('check')}")
    return code


def _stopped(console: Console, es: str, en: str) -> None:
    """Por qué se detuvo y qué quedó en el disco."""
    if console.wrote:
        es += f". Lo escrito quedó completo: vuelve a correr `{command('setup')}`"
        en += f". What was written is complete: run `{command('setup')}` again"
    else:
        es += ". No se escribió nada"
        en += ". Nothing was written"
    print(f"\n{console.tr(es, en)}", file=sys.stderr)


def run_setup(
    answers_file: Path | None = None, *, console: Console | None = None
) -> int:
    """Código de salida del check final; 1 si no se pudo, 130 si se interrumpe."""
    if console is None:
        console = Console(Language(saved_language(resolve_paths()[0])))
    try:
        return _setup(answers_file, console)
    except AnswerError as exc:
        print(redact(console.tr(exc.es, exc.en)), file=sys.stderr)
        return 1
    except EOFError as exc:
        if sys.stdin.isatty() and not isinstance(exc, NoTerminal):
            _stopped(console, "Se cerró la entrada (Ctrl-D)", "Input closed (Ctrl-D)")
        else:
            _stopped(
                console,
                f"`{command('setup')}` necesita una terminal; sin ella usa "
                "`--answers FILE`",
                f"`{command('setup')}` needs a terminal; without one, use "
                "`--answers FILE`",
            )
        return 1
    except KeyboardInterrupt:
        _stopped(console, "Interrumpido", "Interrupted")
        return 130
    except OSError as exc:
        es = f"no se pudo escribir la configuración: {exc}"
        en = f"the configuration could not be written: {exc}"
        print(f"\n{console.tr(es, en)}", file=sys.stderr)
        return 1


__all__ = ["Console", "run_setup"]
