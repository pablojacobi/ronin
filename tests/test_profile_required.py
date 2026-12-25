"""Sin `core_stack` el puntaje depende de profile.md: el error sale al iniciar."""

from __future__ import annotations

import pytest

from ronin.cli import build_service, main
from ronin.config import BUNDLED_RUBRIC_PATH, ConfigError, Rubric, Settings
from ronin.crypto import Crypto
from ronin.llm import LlmClient, ProfileError
from ronin.owner import Owner
from ronin.preflight import run_check
from tests.test_deploy import _valid_config

NEEDS = "owner: {role: Dev}\n"
STACK = "owner: {role: Dev, core_stack: [Python]}\n"
OLD = ""
BROKEN = [
    (None, "falta "),
    (b" \n", "está vacío"),
    ("Años de experiencia".encode("latin-1"), "no está en UTF-8"),
]


@pytest.fixture
def setup(tmp_path, monkeypatch):
    config, _ = _valid_config(tmp_path, monkeypatch)
    (config / "data.key").unlink()
    Crypto.create_key(config / "data.key")

    def write(owner: str, profile: bytes | None) -> Settings:
        (config / "ronin.yaml").write_text(f"mode: dry_run\n{owner}", encoding="utf-8")
        path = config / "profile.md"
        path.unlink(missing_ok=True)
        if profile is not None:
            path.write_bytes(profile)
        return Settings.load()

    return write


@pytest.mark.parametrize(("profile", "message"), BROKEN)
def test_needed_profile_stops_the_service_and_check(setup, capsys, profile, message):
    settings = setup(NEEDS, profile)
    with pytest.raises(ConfigError, match=message):
        build_service(settings)
    assert main(["status"]) == 1
    assert message in capsys.readouterr().err
    assert run_check() == 1
    errors = capsys.readouterr().err
    assert message in errors
    assert "profile.md" in errors


@pytest.mark.parametrize("owner", [STACK, OLD])
@pytest.mark.parametrize(("profile", "message"), BROKEN)
def test_optional_profile_only_stops_when_it_is_not_utf8(
    setup, capsys, owner, profile, message
):
    settings = setup(owner, profile)
    if "UTF-8" in message:
        with pytest.raises(ConfigError, match=message):
            build_service(settings)
        assert main(["status"]) == 1
    else:
        assert build_service(settings).profile == ""
        assert main(["status"]) == 0
    capsys.readouterr()
    assert run_check() == 1
    assert message in capsys.readouterr().err


@pytest.mark.parametrize("owner", [NEEDS, STACK, OLD])
def test_good_profile_starts(setup, owner):
    assert build_service(setup(owner, b"Hechos")).profile == "Hechos"


@pytest.mark.parametrize(
    ("profile", "message"), [*BROKEN, ("directorio", "no se puede leer")]
)
def test_profile_lost_while_running_is_a_profile_error(tmp_path, profile, message):
    path = tmp_path / "profile.md"
    if profile == "directorio":
        path.mkdir()
    elif profile is not None:
        path.write_bytes(profile)
    client = LlmClient(
        Settings(config_dir=tmp_path, data_dir=tmp_path / "data", owner=Owner())
    )
    with pytest.raises(ProfileError, match=message):
        client.score(Rubric.load(BUNDLED_RUBRIC_PATH).raw, {})
