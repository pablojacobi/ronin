from __future__ import annotations

import pytest

from ronin.config import ConfigError, Settings


def _load(tmp_path, monkeypatch, yaml_text: str) -> Settings:
    config = tmp_path / "config"
    config.mkdir(exist_ok=True)
    (config / "ronin.yaml").write_text(yaml_text, encoding="utf-8")
    monkeypatch.setenv("RONIN_CONFIG_DIR", str(config))
    monkeypatch.setenv("RONIN_DATA_DIR", str(tmp_path / "data"))
    return Settings.load(config)


def test_proposal_allowed_links_default_to_empty(tmp_path, monkeypatch) -> None:
    settings = _load(tmp_path, monkeypatch, "mode: dry_run\n")
    assert settings.proposal_allowed_links == []


def test_proposal_allowed_links_are_loaded(tmp_path, monkeypatch) -> None:
    settings = _load(
        tmp_path,
        monkeypatch,
        "proposal:\n"
        "  allowed_links:\n"
        "    - https://github.com/example\n"
        "    - https://example.com/portfolio\n",
    )
    assert settings.proposal_allowed_links == [
        "https://github.com/example",
        "https://example.com/portfolio",
    ]


@pytest.mark.parametrize(
    "yaml_text",
    [
        "proposal: [a]\n",
        "proposal:\n  allowed_links: 'https://github.com/x'\n",
        "proposal:\n  allowed_links:\n    - github.com/x\n",
        "proposal:\n  allowed_links:\n    - 3\n",
    ],
)
def test_proposal_allowed_links_validation(tmp_path, monkeypatch, yaml_text) -> None:
    with pytest.raises(ConfigError):
        _load(tmp_path, monkeypatch, yaml_text)


@pytest.mark.parametrize(
    "value",
    [
        "https://linkedin.com/in/me",
        "https://calendly.com/me",
        "https://wa.me/56912345678",
        "https://x.com/me",
    ],
)
def test_proposal_allowed_links_rejects_contact_channels(
    tmp_path, monkeypatch, value
) -> None:
    with pytest.raises(ConfigError):
        _load(
            tmp_path,
            monkeypatch,
            "proposal:\n  allowed_links:\n    - " + value + "\n",
        )


def test_email_allowed_links_accept_contact_channels(tmp_path, monkeypatch) -> None:
    settings = _load(
        tmp_path,
        monkeypatch,
        "email:\n  allowed_links:\n    - https://linkedin.com/in/me\n",
    )
    assert settings.email_allowed_links == ["https://linkedin.com/in/me"]
