"""Punto de entrada de Ronin."""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from .config import Rubric, Settings
from .crypto import Crypto, MissingKeyError
from .db import Database
from .llm import LlmClient
from .notifier import Notifier
from .preflight import run_check
from .service import RoninService
from .upwork.client import UpworkClient
from .upwork.oauth import login


class NullNotifier(Notifier):
    async def send(self, text: str, buttons=None, url_buttons=None) -> int | None:
        print(text)
        return None


def build_service(settings: Settings, notifier: Notifier | None = None) -> RoninService:
    db = Database(settings.db_path)
    rubric = Rubric.load(settings.config_dir / "rubric.yaml")
    upwork = UpworkClient(
        db=db,
        oauth_path=settings.oauth_path,
        org_uid=settings.upwork_org_uid,
    )
    return RoninService(
        settings=settings,
        db=db,
        rubric=rubric,
        upwork=upwork,
        llm=LlmClient(settings),
        notifier=notifier or NullNotifier(),
        crypto=Crypto(settings.data_key_path),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ronin")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init-key", help="crear data.key una vez en el host")
    sub.add_parser("upwork-login", help="iniciar sesión OAuth en Upwork")
    sub.add_parser("run", help="ejecutar el bot de Telegram")
    sub.add_parser("status", help="mostrar modo y contadores")
    sub.add_parser("maintenance", help="purgar texto crudo y revisar stop-loss")
    sub.add_parser("check", help="verificar configuración y base de datos")
    sub.add_parser("notas", help="imprimir las notas para el desarrollador")
    reporte = sub.add_parser("reporte", help="resumen de resultados por fuente")
    reporte.add_argument(
        "--days", type=int, default=28, help="ventana en días (por defecto 28)"
    )
    borradores = sub.add_parser(
        "borradores", help="imprimir borradores rechazados (descifrados)"
    )
    borradores.add_argument("--lead", type=int, help="filtrar por id de lead")
    borradores.add_argument(
        "--limit", type=int, help="máximo de borradores, del más reciente"
    )
    demo = sub.add_parser(
        "demo",
        help="modo demo con datos sintéticos y clientes falsos",
    )
    demo.add_argument(
        "--config-dir",
        type=Path,
        help="configuración del demo (por defecto ~/.config/ronin-demo)",
    )
    demo.add_argument(
        "--data-dir",
        type=Path,
        help="datos del demo (por defecto ~/.local/share/ronin-demo)",
    )
    args = parser.parse_args(argv)

    if args.command == "check":
        return run_check()

    if args.command == "demo":
        from .demo import run_demo

        run_demo(args.config_dir, args.data_dir)
        return 0

    settings = Settings.load()
    try:
        return _dispatch(args, settings)
    except MissingKeyError as exc:
        print(str(exc), file=sys.stderr)
        return 1


def _dispatch(args: argparse.Namespace, settings: Settings) -> int:
    if args.command == "init-key":
        try:
            path = Crypto.create_key(settings.data_key_path)
        except FileExistsError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"data.key creada en {path} (modo 600)")
        return 0
    if args.command == "upwork-login":
        asyncio.run(login(settings.oauth_path))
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
                print("No hay borradores rechazados.")
            for row in rows:
                print(
                    f"#{row.id} lead={row.lead_id} intento={row.attempt} "
                    f"{row.created_at.isoformat()}"
                )
                print(f"tipo: {row.kind}")
                if row.fragment:
                    print(f"fragmento: {row.fragment}")
                if row.reason:
                    print(f"razón: {row.reason}")
                print("--- borrador ---")
                try:
                    print(crypto.decrypt(row.draft_blob))
                except Exception as exc:  # noqa: BLE001
                    print(f"(no se pudo descifrar: {type(exc).__name__})")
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
            print("La ventana de días debe ser mayor que cero.", file=sys.stderr)
            return 1
        db = Database(settings.db_path)
        try:
            print(render_report(db, days=args.days))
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

        configure_logging(settings.data_dir, settings.timezone)
        service = build_service(settings)
        run(settings, service)
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
