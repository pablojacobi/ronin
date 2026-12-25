"""Punto de entrada de Ronin."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from collections.abc import Callable
from contextlib import closing
from functools import partial
from pathlib import Path

from .config import (
    ConfigError,
    Rubric,
    Settings,
    known_language,
    load_profile,
    load_raw_sources,
    load_searches,
    load_sources,
    saved_language,
)
from .crypto import Crypto, MissingKeyError
from .db import Database
from .errors import english
from .http import Http
from .i18n import Language, both, command, localized, tr
from .llm import LlmClient
from .models import utcnow
from .notifier import Notifier
from .portals.base import Capability, PortalError
from .portals.registry import (
    builtin_registry,
    installed_names,
    load_registry,
    missing_requirements,
    portal_context,
    source_problems,
    switched_on,
)
from .portals.upwork.client import UpworkClient
from .preflight import (
    NOT_SET_UP,
    is_set_up,
    resolve_paths,
    run_check,
    unmounted_cli,
)
from .prompting import check_prompts, needs_profile_to_score
from .reading import require_open
from .redact import explain, known_secrets, redact
from .service import RoninService, ServiceError, log_failure

logger = logging.getLogger(__name__)

# La sesión de un portal se puede abrir en otra máquina, la que tiene navegador, y la
# lista de portales hace falta para escribir las respuestas del setup.
_WITHOUT_SETUP = ("init-key", "login", "portals", "upwork-login")


class NullNotifier(Notifier):
    async def send(self, text: str, buttons=None, url_buttons=None) -> int | None:
        print(text)
        return None


def build_service(settings: Settings, notifier: Notifier | None = None) -> RoninService:
    db = Database(settings.db_path)
    rubric = Rubric.load(settings.config_dir / "rubric.yaml")
    check_prompts(settings.owner, rubric.raw)
    if needs_profile_to_score(settings.owner):
        load_profile(settings.profile_path, required=True)
    upwork = UpworkClient(
        db=db,
        oauth_path=settings.oauth_path,
        org_uid=settings.upwork_org_uid,
    )
    searches_path = settings.config_dir / "searches.yaml"
    portals = load_registry(load_sources(searches_path))
    for problem in source_problems(load_raw_sources(searches_path), portals):
        # Una instalación que ya existe arranca igual; `ronin check` lo muestra.
        logger.warning("searches.yaml: %s", problem.es)
    return RoninService(
        settings=settings,
        db=db,
        rubric=rubric,
        upwork=upwork,
        llm=LlmClient(settings, blocked_hosts=portals.research_blocked_hosts()),
        notifier=notifier or NullNotifier(),
        crypto=Crypto(settings.data_key_path),
        portals=portals,
    )


def _parser(text: Callable[[str, str], str]) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=command("").strip())
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser(
        "init-key",
        help=text(
            "crear data.key una vez en el host",
            "create data.key once on the host",
        ),
    )
    login = sub.add_parser(
        "login", help=text("iniciar sesión en un portal", "sign in to a portal")
    )
    login.add_argument(
        "portal",
        help=text(
            f"su nombre, como sale en `{command('portals')}`",
            f"its name, as shown by `{command('portals')}`",
        ),
    )
    sub.add_parser(
        "upwork-login",
        help=text(
            f"lo mismo que `{command('login upwork')}`",
            f"same as `{command('login upwork')}`",
        ),
    )
    sub.add_parser(
        "run", help=text("ejecutar el bot de Telegram", "run the Telegram bot")
    )
    sub.add_parser(
        "status",
        help=text("mostrar modo y contadores", "show the mode and the counters"),
    )
    sub.add_parser(
        "maintenance",
        help=text(
            "purgar texto crudo y revisar stop-loss",
            "purge raw text and check the stop-loss",
        ),
    )
    setup = sub.add_parser(
        "setup",
        help=text(
            "configuración guiada: pregunta y escribe los archivos",
            "guided setup: asks and writes the files",
        ),
    )
    setup.add_argument(
        "--answers",
        type=Path,
        metavar="FILE",
        help=text(
            "YAML con las respuestas, sin secretos (ver config/answers.example.yaml)",
            "YAML with the answers, without secrets (see config/answers.example.yaml)",
        ),
    )
    check = sub.add_parser(
        "check",
        help=text(
            "verificar configuración y base de datos",
            "check the configuration and the database",
        ),
    )
    check.add_argument(
        "--json",
        action="store_true",
        help=text("imprimir el resultado como JSON", "print the result as JSON"),
    )
    sub.add_parser(
        "portals",
        help=text(
            "listar los portales y qué les falta, sin red",
            "list the portals and what they are missing, offline",
        ),
    )
    sub.add_parser(
        "notas",
        help=text(
            "imprimir las notas para el desarrollador",
            "print the notes for the developer",
        ),
    )
    reporte = sub.add_parser(
        "reporte",
        help=text("resumen de resultados por fuente", "summary of results by source"),
    )
    reporte.add_argument(
        "--days",
        type=int,
        default=28,
        help=text("ventana en días (por defecto 28)", "window in days (default 28)"),
    )
    borradores = sub.add_parser(
        "borradores",
        help=text(
            "imprimir borradores rechazados (descifrados)",
            "print rejected drafts (decrypted)",
        ),
    )
    borradores.add_argument(
        "--lead",
        type=int,
        help=text("filtrar por id de lead", "filter by lead id"),
    )
    borradores.add_argument(
        "--limit",
        type=int,
        help=text(
            "máximo de borradores, del más reciente",
            "maximum number of drafts, newest first",
        ),
    )
    backup = sub.add_parser(
        "backup",
        help=text(
            "copiar la configuración y los datos, sin detener el bot",
            "copy the configuration and the data, without stopping the bot",
        ),
    )
    backup.add_argument(
        "directory",
        nargs="?",
        type=Path,
        help=text(
            "dónde dejar la copia (por defecto, tu carpeta personal)",
            "where to leave the copy (default: your home directory)",
        ),
    )
    demo = sub.add_parser(
        "demo",
        help=text(
            "modo demo con datos sintéticos y clientes falsos",
            "demo mode with synthetic data and fake clients",
        ),
    )
    demo.add_argument(
        "--config-dir",
        type=Path,
        help=text(
            "configuración del demo (por defecto ~/.config/ronin-demo)",
            "demo configuration (default ~/.config/ronin-demo)",
        ),
    )
    demo.add_argument(
        "--data-dir",
        type=Path,
        help=text(
            "datos del demo (por defecto ~/.local/share/ronin-demo)",
            "demo data (default ~/.local/share/ronin-demo)",
        ),
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    given = sys.argv[1:] if argv is None else argv
    # Solo la ayuda necesita el idioma antes de cargar la configuración.
    wants_help = not {"-h", "--help"}.isdisjoint(given)
    args = _parser(_help_text() if wants_help else both).parse_args(argv)

    if args.command == "check":
        return run_check(as_json=True) if args.json else run_check()

    if args.command == "setup":
        from .setup import run_setup

        return run_setup(args.answers)

    if args.command == "demo":
        from .demo import run_demo

        run_demo(args.config_dir, args.data_dir)
        return 0

    if args.command not in _WITHOUT_SETUP and not is_set_up(*resolve_paths()):
        print(NOT_SET_UP, file=sys.stderr)
        return 1

    if args.command == "backup":
        from .backup import run_backup

        # Sin `Settings`: también se copia una configuración con errores.
        return run_backup(args.directory, *resolve_paths(), _help_text())

    try:
        return _dispatch(args, Settings.load())
    except (ConfigError, MissingKeyError) as exc:
        text = explain(_saved_settings(), exc, resolve_paths()[0])
        print(text, file=sys.stderr)
        return 1


def _help_text() -> Callable[[str, str], str]:
    """En el idioma de ronin.yaml; sin uno que se pueda leer, en los dos."""
    known = known_language(resolve_paths()[0])
    return both if known is None else partial(tr, Language(known))


def _saved_settings() -> Language:
    return Language(saved_language(resolve_paths()[0]))


def render_portals(
    settings: Settings, say: Callable[[str, str], str] | None = None
) -> str:
    """La lista de portales en el idioma del dueño, o en el que diga `say`."""
    say = say or partial(tr, settings)
    sources = load_sources(settings.config_dir / "searches.yaml")
    searches = load_searches(settings.config_dir / "searches.yaml")
    registry = load_registry(sources)

    def shown(value: object) -> str:
        es, en = str(value), english(value)
        return es if es == en else say(es, en)

    def state(name: str) -> str:
        if registry.info(name) is not None and name not in registry.failures:
            enabled = registry.in_use(name, sources, searches)
        else:
            enabled = switched_on(sources, name)
        if enabled:
            return say("habilitado", "enabled")
        return say("deshabilitado", "disabled")

    lines: list[str] = []
    listed = set(registry.failures)
    for portal in registry:
        info = portal.info
        if info.name in registry.failures:
            continue
        listed.add(info.name)
        missing = missing_requirements(
            portal, sources.get(info.name, {}), settings.config_dir
        )
        if Capability.LOGIN in info.capabilities:
            saved, _, _ = portal.session_status(
                settings.data_dir / f"{info.name}-oauth.json"
            )
            if not saved:
                missing.append(
                    say("sesión", "session") + f" ({command(f'login {info.name}')})"
                )
        lines.append(f"{info.name}: {info.label} · {state(info.name)}")
        lines.append(
            f"  {say('capacidades', 'capabilities')}: "
            + ", ".join(sorted(info.capabilities))
        )
        lines.append(
            f"  {say('falta', 'missing')}: "
            + (", ".join(shown(item) for item in missing) or say("nada", "nothing"))
        )
        if info.config_help:
            lines.append(f"  config: {shown(info.config_help)}")
    for name, failure in registry.failures.items():
        reason = shown(failure)
        lines.append(f"{name}: {say('no cargado', 'not loaded')}: {reason}")
    for name in installed_names():
        if name not in listed:
            listed.add(name)
            lines.append(
                f"{name}: {state(name)} · "
                + say(
                    "instalado; habilítalo en searches.yaml para cargarlo",
                    "installed; enable it in searches.yaml to load it",
                )
            )
    for name in sources:
        if name not in listed:
            lines.append(
                f"{name}: {state(name)} · "
                + say(
                    "no hay un portal con ese nombre",
                    "there is no portal with that name",
                )
            )
    return "\n".join(lines)


class _LazyKv:
    """Clave-valor que abre la base solo si un portal la usa al iniciar sesión."""

    def __init__(self, path: Path) -> None:
        self._path = path

    def get_kv(self, key: str) -> str | None:
        with closing(Database(self._path)) as db:
            return db.get_kv(key)

    def set_kv(self, key: str, value: str) -> None:
        with closing(Database(self._path)) as db:
            db.set_kv(key, value)


def portal_login(settings: Settings, name: str) -> int:
    try:
        sources = load_sources(settings.config_dir / "searches.yaml")
    except ConfigError:
        if builtin_registry().get(name) is None:
            raise
        sources = {}
    registry = load_registry(sources)
    names = registry.names_with(Capability.LOGIN)
    not_enabled = registry.get(name) is None and name not in registry.failures
    if not_enabled and name in installed_names():
        print(
            tr(
                settings,
                "{name} está instalado pero no habilitado; pon primero "
                "sources.{name}.enabled: true en searches.yaml",
                "{name} is installed but not enabled; first set "
                "sources.{name}.enabled: true in searches.yaml",
                name=name,
            ),
            file=sys.stderr,
        )
        return 1
    if name not in names:
        options = ", ".join(names)
        print(
            tr(
                settings,
                "{name} no es un portal con inicio de sesión; usa uno de: {options}",
                "{name} is not a portal with a login; use one of: {options}",
                name=name,
                options=options,
            ),
            file=sys.stderr,
        )
        return 1
    portal = registry.get(name)
    context = portal_context(
        portal.info,
        config=sources.get(name, {}),
        config_dir=settings.config_dir,
        http=Http(),
        clock=utcnow,
        db=_LazyKv(settings.db_path),
        session_dir=settings.data_dir,
        language=settings.ui_language,
    )
    try:
        asyncio.run(portal(context).login())
    except PortalError as exc:
        print(explain(settings, exc, settings.config_dir), file=sys.stderr)
        return 1
    return 0


def _dispatch(args: argparse.Namespace, settings: Settings) -> int:
    if args.command == "init-key":
        try:
            path = Crypto.create_key(settings.data_key_path)
        except FileExistsError as exc:
            text = tr(
                settings,
                str(exc),
                f"{settings.data_key_path} already exists; it will not be overwritten",
            )
            print(text, file=sys.stderr)
            return 1
        print(
            tr(
                settings,
                f"data.key creada en {path} (modo 600)",
                f"data.key created at {path} (mode 600)",
            )
        )
        return 0
    require_open(settings.data_dir)
    if args.command == "login":
        return portal_login(settings, args.portal)
    if args.command == "upwork-login":
        return portal_login(settings, "upwork")
    if args.command == "portals":
        # Antes del setup no se sabe el idioma: van los dos.
        say = None if is_set_up(*resolve_paths()) else both
        print(render_portals(settings, say))
        return 0
    if args.command == "notas":
        db = Database(settings.db_path)
        try:
            for note in db.list_notes():
                print(f"{note['ts']} {note['text']}")
        finally:
            db.close()
        return 0
    if args.command == "borradores":
        db = Database(settings.db_path)
        try:
            crypto = Crypto(settings.data_key_path)
            rows = db.list_rejected_drafts(lead_id=args.lead, limit=args.limit)
            if not rows:
                print(
                    tr(
                        settings,
                        "No hay borradores rechazados.",
                        "There are no rejected drafts.",
                    )
                )
            for row in rows:
                print(
                    f"#{row.id} lead={row.lead_id} "
                    f"{tr(settings, 'intento', 'attempt')}={row.attempt} "
                    f"{row.created_at.isoformat()}"
                )
                print(tr(settings, "tipo: ", "kind: ") + row.kind)
                if row.fragment:
                    print(tr(settings, "fragmento: ", "excerpt: ") + row.fragment)
                if row.reason:
                    print(tr(settings, "razón: ", "reason: ") + row.reason)
                print(tr(settings, "--- borrador ---", "--- draft ---"))
                try:
                    print(crypto.decrypt(row.draft_blob))
                except Exception as exc:  # noqa: BLE001
                    kind = type(exc).__name__
                    print(
                        tr(
                            settings,
                            f"(no se pudo descifrar: {kind})",
                            f"(it could not be decrypted: {kind})",
                        )
                    )
                print()
        finally:
            db.close()
        return 0
    if args.command == "status":
        service = build_service(settings)
        print(service.status_text())
        return 0
    if args.command == "reporte":
        from .service import render_report

        if args.days <= 0:
            text = tr(
                settings,
                "La ventana de días debe ser mayor que cero.",
                "The number of days must be greater than zero.",
            )
            print(text, file=sys.stderr)
            return 1
        db = Database(settings.db_path)
        try:
            print(render_report(db, days=args.days, language=settings.ui_language))
        finally:
            db.close()
        return 0
    if args.command == "maintenance":
        service = build_service(settings)
        asyncio.run(service.maintenance())
        return 0
    if args.command == "run":
        from .logging_setup import configure_logging
        from .telegram_bot import run

        secrets = known_secrets(settings.config_dir)
        configure_logging(settings.data_dir, settings.timezone, secrets=secrets)
        if (problem := unmounted_cli(settings)) is not None:
            print(tr(settings, str(problem), problem.en), file=sys.stderr)
            print(tr(settings, problem.fix_es, problem.fix_en), file=sys.stderr)
            return 1
        try:
            run(settings, build_service(settings))
        except (ConfigError, MissingKeyError):
            raise
        except ServiceError as exc:
            print(redact(localized(settings, exc), secrets), file=sys.stderr)
            return 1
        except Exception as exc:  # noqa: BLE001
            # Por el log, que tapa los secretos: el traceback del intérprete no.
            log_failure(
                logging.getLogger(__name__), "ronin run terminó por un error", exc
            )
            return 1
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
