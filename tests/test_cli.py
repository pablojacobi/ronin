from __future__ import annotations

import json
import shutil
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ronin.cli import main
from ronin.config import Settings
from ronin.crypto import Crypto
from ronin.db import Database
from ronin.models import Lead

REPO = Path(__file__).resolve().parents[1]


def _config(tmp_path, monkeypatch, *, with_rubric: bool = True) -> Path:
    config = tmp_path / "config"
    config.mkdir(parents=True, exist_ok=True)
    (config / "searches.yaml").write_text("searches: []\n", encoding="utf-8")
    if with_rubric:
        shutil.copy(REPO / "config" / "rubric.yaml", config / "rubric.yaml")
    monkeypatch.setenv("RONIN_CONFIG_DIR", str(config))
    monkeypatch.setenv("RONIN_DATA_DIR", str(tmp_path / "data"))
    return config


def test_init_key_creates_once_and_refuses_overwrite(tmp_path, monkeypatch, capsys):
    config = _config(tmp_path, monkeypatch)
    assert main(["init-key"]) == 0
    key = config / "data.key"
    assert key.exists()
    assert stat.S_IMODE(key.stat().st_mode) == 0o600
    content = key.read_bytes()
    capsys.readouterr()
    assert main(["init-key"]) == 1
    assert "no lo sobrescribo" in capsys.readouterr().err
    assert key.read_bytes() == content


def test_missing_key_stops_with_one_clear_line(tmp_path, monkeypatch, capsys):
    _config(tmp_path, monkeypatch)
    assert main(["status"]) == 1
    captured = capsys.readouterr()
    assert captured.err.strip().count("\n") == 0
    assert "init-key" in captured.err


def test_borradores_prints_decrypted_newest_first(tmp_path, monkeypatch, capsys):
    _config(tmp_path, monkeypatch)
    assert main(["init-key"]) == 0
    capsys.readouterr()
    settings = Settings.load()
    db = Database(settings.db_path)
    crypto = Crypto(settings.data_key_path)
    lead = Lead(id=None, source="upwork", job_id="594")
    db.add_lead(lead)
    other = Lead(id=None, source="upwork", job_id="other")
    db.add_lead(other)
    now = datetime.now(UTC)
    first = {"cover_letter": "Borrador viejo con +56 9 1234 5678"}
    second = {"cover_letter": "Borrador nuevo con persona@example.com"}
    db.store_rejected_draft(
        lead.id,
        1,
        "phone",
        "el borrador contiene un teléfono",
        "+56 9 1234 5678",
        crypto.encrypt(json.dumps(first)),
        now - timedelta(minutes=1),
    )
    db.store_rejected_draft(
        lead.id,
        2,
        "email",
        "el borrador contiene un correo",
        "persona@example.com",
        crypto.encrypt(json.dumps(second, ensure_ascii=False)),
        now,
    )
    db.store_rejected_draft(
        other.id,
        1,
        "phone",
        "otro lead",
        "+1",
        crypto.encrypt(json.dumps({"cover_letter": "Ajeno"})),
        now,
    )
    db.close()

    assert main(["borradores", "--lead", str(lead.id), "--limit", "1"]) == 0
    out = capsys.readouterr().out
    assert "intento=2" in out
    assert "Borrador nuevo con persona@example.com" in out
    assert "Borrador viejo" not in out
    assert "Ajeno" not in out

    assert main(["borradores", "--lead", str(lead.id)]) == 0
    both = capsys.readouterr().out
    assert both.index("intento=2") < both.index("intento=1")
    assert "+56 9 1234 5678" in both
    assert "phone" in both and "email" in both


def test_reporte_rejects_non_positive_days(tmp_path, monkeypatch, capsys) -> None:
    _config(tmp_path, monkeypatch)
    assert main(["init-key"]) == 0
    capsys.readouterr()

    assert main(["reporte", "--days", "0"]) == 1
    assert "mayor que cero" in capsys.readouterr().err
    assert main(["reporte", "--days", "-5"]) == 1
    assert "mayor que cero" in capsys.readouterr().err
