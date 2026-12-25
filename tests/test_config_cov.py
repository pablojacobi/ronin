from __future__ import annotations

from pathlib import Path

import pytest

from ronin.config import (
    ConfigError,
    FallbackProvider,
    Rubric,
    Settings,
    _load_yaml,
    _read_env_file,
    load_profile,
    load_search_defaults,
    load_searches,
    load_sources,
)
from ronin.portals.freelancer.portal import Freelancer
from ronin.portals.registry import load_secrets

REPO = Path(__file__).resolve().parents[1]


def _load(tmp_path, monkeypatch, yaml_text: str | None = None, **env) -> Settings:
    config = tmp_path / "config"
    config.mkdir(exist_ok=True)
    if yaml_text is not None:
        (config / "ronin.yaml").write_text(yaml_text, encoding="utf-8")
    monkeypatch.setenv("RONIN_CONFIG_DIR", str(config))
    monkeypatch.setenv("RONIN_DATA_DIR", str(tmp_path / "data"))
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return Settings.load(config)


def test_fallback_rejects_non_object_item(tmp_path, monkeypatch) -> None:
    with pytest.raises(ConfigError, match=r"llm_fallback\[0\] debe ser un objeto"):
        _load(tmp_path, monkeypatch, "llm_fallback:\n  - just-a-string\n")


def test_fallback_rejects_empty_required_field(tmp_path, monkeypatch) -> None:
    text = (
        "llm_fallback:\n"
        "  - name: '   '\n"
        "    base_url: https://x\n"
        "    model: m\n"
        "    api_key_env: K\n"
        "    sources: [hn]\n"
    )
    with pytest.raises(ConfigError, match="name debe ser un texto"):
        _load(tmp_path, monkeypatch, text)


def test_steps_must_be_mapping(tmp_path, monkeypatch) -> None:
    with pytest.raises(ConfigError, match="steps debe ser un objeto"):
        _load(tmp_path, monkeypatch, "steps: [a, b]\n")


def test_unknown_step_is_rejected(tmp_path, monkeypatch) -> None:
    with pytest.raises(ConfigError, match="pasos desconocidos"):
        _load(tmp_path, monkeypatch, "steps:\n  summarize:\n    model: x\n")


def test_step_entry_must_be_mapping(tmp_path, monkeypatch) -> None:
    with pytest.raises(ConfigError, match=r"steps\.score debe ser un objeto"):
        _load(tmp_path, monkeypatch, "steps:\n  score: low\n")


def test_step_model_must_be_non_empty_text(tmp_path, monkeypatch) -> None:
    with pytest.raises(ConfigError, match=r"steps\.score\.model"):
        _load(tmp_path, monkeypatch, "steps:\n  score:\n    model: '  '\n")


def test_read_env_file_skips_junk_and_strips_export(tmp_path) -> None:
    path = tmp_path / "vars.env"
    path.write_text(
        "# comment\n\nNO_EQUALS\n export KEY = 'value' \nQUOTED=\"x\"\n",
        encoding="utf-8",
    )
    assert _read_env_file(path) == {"KEY": "value", "QUOTED": "x"}
    assert _read_env_file(tmp_path / "missing.env") == {}


def test_load_yaml_rejects_non_object(tmp_path) -> None:
    path = tmp_path / "list.yaml"
    path.write_text("- a\n- b\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="objeto YAML"):
        _load_yaml(path)
    assert _load_yaml(tmp_path / "missing.yaml") == {}
    bad = tmp_path / "bad.yaml"
    bad.write_text("a: [1,\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="YAML inválido"):
        _load_yaml(bad)


def test_env_files_and_environment_overrides(tmp_path, monkeypatch) -> None:
    config = tmp_path / "config"
    config.mkdir()
    (config / "telegram.env").write_text(
        "TELEGRAM_BOT_TOKEN=file-token\nTELEGRAM_CHAT_ID=111\n",
        encoding="utf-8",
    )
    (config / "claude.env").write_text(
        "CLAUDE_CODE_OAUTH_TOKEN=file-oauth\n", encoding="utf-8"
    )
    monkeypatch.setenv("RONIN_CONFIG_DIR", str(config))
    monkeypatch.setenv("RONIN_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "env-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "222")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "env-oauth")
    settings = Settings.load(config)
    assert settings.telegram_bot_token == "env-token"
    assert settings.telegram_chat_id == 222
    assert settings.claude_oauth_token == "env-oauth"


@pytest.mark.parametrize(
    ("yaml_text", "message"),
    [
        ("mode: prod\n", "mode debe ser"),
        ("schedule: '09:00'\n", "schedule debe ser"),
        ("schedule: [9, 10]\n", "schedule debe ser"),
    ],
)
def test_invalid_mode_and_schedule(tmp_path, monkeypatch, yaml_text, message) -> None:
    with pytest.raises(ConfigError, match=message):
        _load(tmp_path, monkeypatch, yaml_text)


def test_invalid_telegram_chat_id_is_rejected(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "not-a-number")
    with pytest.raises(ConfigError, match="TELEGRAM_CHAT_ID debe ser numérico"):
        _load(tmp_path, monkeypatch)


def test_configured_values_and_paths(tmp_path, monkeypatch) -> None:
    config = tmp_path / "config"
    config.mkdir()
    (config / "smtp.env").write_text(
        "SMTP_HOST=mail.example\nSMTP_FROM=me@example.com\nSMTP_PORT=nope\n",
        encoding="utf-8",
    )
    (config / "freelancer.env").write_text("FREELANCER_TOKEN=tok\n", encoding="utf-8")
    settings = _load(
        tmp_path,
        monkeypatch,
        """\
mode: live
timezone: UTC
schedule: [08:00]
model: m1
fallback_model: m2
claude_binary: /bin/claude
llm_timeout_seconds: 9
research_timeout_seconds: 12
proposal:
  ai_line: custom line
  prepare_priority: true
upwork:
  org_uid: org-1
""",
    )
    assert settings.is_live
    assert settings.timezone == "UTC"
    assert settings.schedule == ["08:00"]
    assert settings.ai_line == "custom line"
    assert settings.prepare_priority is True
    assert settings.auto_send is True
    assert settings.upwork_org_uid == "org-1"
    assert settings.claude_binary == "/bin/claude"
    assert settings.llm_timeout_seconds == 9
    assert settings.research_timeout_seconds == 12
    assert settings.db_path == tmp_path / "data" / "ronin.sqlite3"
    assert settings.data_key_path == config / "data.key"
    assert settings.oauth_path == tmp_path / "data" / "upwork-oauth.json"
    assert settings.profile_path == config / "profile.md"
    assert settings.smtp_env_path == config / "smtp.env"
    assert settings.email_configured is True
    assert load_secrets(Freelancer.info, config) == {"FREELANCER_TOKEN": "tok"}

    smtp = settings.load_smtp()
    assert smtp is not None
    assert smtp.port == 587
    assert smtp.host == "mail.example"
    assert smtp.sender == "me@example.com"


def test_smtp_and_freelancer_defaults_when_absent(tmp_path, monkeypatch) -> None:
    settings = _load(tmp_path, monkeypatch)
    assert settings.email_configured is False
    assert settings.load_smtp() is None
    assert load_secrets(Freelancer.info, settings.config_dir) == {}
    assert settings.auto_send is True
    (tmp_path / "config" / "smtp.env").write_text(
        "SMTP_HOST=h\nSMTP_FROM=f\nSMTP_USER=u\nSMTP_PASSWORD=p\n",
        encoding="utf-8",
    )
    smtp = settings.load_smtp()
    assert smtp is not None
    assert smtp.port == 587
    assert smtp.user == "u"
    assert smtp.password == "p"


def test_rubric_load_requires_block_and_valid_pricing(tmp_path) -> None:
    empty = tmp_path / "rubric.yaml"
    empty.write_text("{}", encoding="utf-8")
    with pytest.raises(ConfigError, match="falta la rúbrica"):
        Rubric.load(empty)
    no_pricing = tmp_path / "no_pricing.yaml"
    no_pricing.write_text("filters: {}\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="falta el bloque 'pricing'"):
        Rubric.load(no_pricing)
    bad = tmp_path / "bad.yaml"
    bad.write_text(
        "pricing:\n  floor_hourly: 0\n  small_job_hours_max: 10\n"
        "  small_fixed_budget_max: 100\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="pricing.floor_hourly"):
        Rubric.load(bad)


def test_rubric_properties_default_to_empty(tmp_path) -> None:
    path = tmp_path / "r.yaml"
    path.write_text(
        "pricing:\n  floor_hourly: 20\n  small_job_hours_max: 5\n"
        "  small_fixed_budget_max: 100\n",
        encoding="utf-8",
    )
    rubric = Rubric.load(path)
    assert rubric.filters == {}
    assert rubric.criteria == {}
    assert rubric.bonus == {}
    assert rubric.decisions == {}
    assert rubric.limits == {}
    assert rubric.pricing["floor_hourly"] == 20


def test_searches_and_sources_validation(tmp_path) -> None:
    defaults = tmp_path / "defaults.yaml"
    defaults.write_text("defaults: [1]\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="'defaults' debe ser un objeto"):
        load_search_defaults(defaults)

    searches = tmp_path / "searches.yaml"
    searches.write_text("searches: nope\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="lista 'searches'"):
        load_searches(searches)

    sources = tmp_path / "sources.yaml"
    sources.write_text("sources: nope\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="'sources' debe ser un objeto"):
        load_sources(sources)


def test_load_searches_accepts_search_and_smart_search(tmp_path) -> None:
    path = tmp_path / "searches.yaml"
    path.write_text(
        (
            "searches:\n"
            "  - name: python\n"
            "    title: Python\n"
            "    limit: 10\n"
            "  - name: best\n"
            "    action: smart_search\n"
            "    mode: most_recent\n"
            "    days_posted: 3\n"
            "    pages: 2\n"
        ),
        encoding="utf-8",
    )
    assert load_searches(path) == [
        {"name": "python", "title": "Python", "limit": 10},
        {
            "name": "best",
            "action": "smart_search",
            "mode": "most_recent",
            "days_posted": 3,
            "pages": 2,
        },
    ]


@pytest.mark.parametrize(
    ("spec", "message"),
    (
        ({"name": "x", "action": "bogus"}, "action desconocida"),
        ({"name": "x", "title": "Python", "query": "python"}, "title con query"),
        (
            {"name": "x", "title": "Python", "sort": "relevance"},
            "title con sort: relevance",
        ),
        (
            {"name": "x", "skills": ["python"], "sort": "relevance"},
            "skills con sort: relevance",
        ),
        (
            {"name": "x", "category": "web", "sort": "relevance"},
            "category con sort: relevance",
        ),
        (
            {"name": "x", "subcategory": "api", "sort": "relevance"},
            "subcategory con sort: relevance",
        ),
        (
            {"name": "x", "days_posted": 3, "from_date": "2026-01-01"},
            "days_posted con from_date",
        ),
        (
            {"name": "x", "days_posted": 3, "to_date": "2026-01-02"},
            "days_posted con to_date",
        ),
        (
            {"name": "x", "action": "smart_search", "query": "python"},
            "smart_search no admite query",
        ),
        (
            {"name": "x", "action": "smart_search", "title": "Python"},
            "smart_search no admite title",
        ),
        (
            {"name": "x", "action": "smart_search", "skills": ["python"]},
            "smart_search no admite skills",
        ),
        ({"name": "x", "skills": ["a", "b", "c", "d", "e", "f"]}, "máximo 5"),
        (
            {"name": "x", "action": "smart_search", "mode": "bogus"},
            "mode desconocido",
        ),
        (
            {"name": "x", "action": "smart_search", "days_posted": 0},
            "days_posted",
        ),
        ({"name": "x", "pages": 4}, "pages"),
        ({"name": "x", "pages": True}, "pages"),
    ),
)
def test_load_searches_rejects_invalid_entries(tmp_path, spec, message) -> None:
    import yaml

    path = tmp_path / "searches.yaml"
    path.write_text(yaml.safe_dump({"searches": [spec]}), encoding="utf-8")
    with pytest.raises(ConfigError, match=message) as error:
        load_searches(path)
    assert "«x»" in str(error.value)


def test_smart_search_ignores_defaults_it_never_sends(tmp_path) -> None:
    import yaml

    path = tmp_path / "searches.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "defaults": {
                    "sort": "relevance",
                    "category": "web",
                    "proposals_max": 30,
                },
                "searches": [
                    {
                        "name": "best",
                        "action": "smart_search",
                        "days_posted": 3,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    assert load_searches(path) == [
        {"name": "best", "action": "smart_search", "days_posted": 3}
    ]


def test_load_searches_validates_against_merged_defaults(tmp_path) -> None:
    import yaml

    path = tmp_path / "searches.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "defaults": {"sort": "relevance"},
                "searches": [{"name": "x", "title": "Python"}],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="title con sort: relevance"):
        load_searches(path)


def test_software_searches_example_loads() -> None:
    path = REPO / "examples" / "searches" / "software.yaml"
    searches = load_searches(path)
    sources = load_sources(path)

    assert len(searches) == 11
    assert sources["hn"]["enabled"] is True
    assert sources["hn"]["threads"] == ["hiring", "freelancer"]


def test_load_sources_filters_non_mappings(tmp_path) -> None:
    path = tmp_path / "sources.yaml"
    path.write_text(
        "sources:\n  hn:\n    enabled: true\n  broken: nope\n",
        encoding="utf-8",
    )
    assert load_sources(path) == {"hn": {"enabled": True}}


def test_load_profile_requires_file(tmp_path) -> None:
    with pytest.raises(ConfigError, match="falta"):
        load_profile(tmp_path / "profile.md")
    profile = tmp_path / "profile.md"
    profile.write_text("  perfil  \n", encoding="utf-8")
    assert load_profile(profile) == "perfil"


def test_manual_settings_defaults(tmp_path) -> None:
    settings = Settings(config_dir=tmp_path, data_dir=tmp_path / "data")
    assert settings.is_live is False
    assert settings.ai_line
    assert settings.llm_fallback == []
    assert settings.steps["score"].model
    provider = FallbackProvider(
        name="p",
        base_url="https://x",
        model="m",
        api_key_env="K",
        sources=["hn"],
    )
    assert provider.timeout_seconds is None


def test_search_interval_defaults_to_45_when_absent(tmp_path, monkeypatch) -> None:
    settings = _load(tmp_path, monkeypatch, "schedule: ['10:00']\n")
    assert settings.search_interval_minutes == 45
    assert settings.schedule == ["10:00"]
    assert settings.active_hours == ["07:00", "23:30"]
    assert settings.invitations_max_new_per_tick == 5


def test_explicit_null_search_interval_uses_legacy_schedule(
    tmp_path, monkeypatch
) -> None:
    settings = _load(
        tmp_path, monkeypatch, "search_interval_minutes: null\nschedule: ['10:00']\n"
    )
    assert settings.search_interval_minutes is None
    assert settings.schedule == ["10:00"]


def test_invitations_max_new_per_tick_validation(tmp_path, monkeypatch) -> None:
    settings = _load(tmp_path, monkeypatch, "invitations_max_new_per_tick: 2\n")
    assert settings.invitations_max_new_per_tick == 2
    for value in ("0", "-1", "'3'", "true"):
        with pytest.raises(ConfigError):
            _load(
                tmp_path,
                monkeypatch,
                f"invitations_max_new_per_tick: {value}\n",
            )


def test_search_interval_accepts_valid_minutes(tmp_path, monkeypatch) -> None:
    settings = _load(
        tmp_path,
        monkeypatch,
        "search_interval_minutes: 30\nactive_hours: ['08:00', '22:00']\n",
    )
    assert settings.search_interval_minutes == 30
    assert settings.active_hours == ["08:00", "22:00"]


@pytest.mark.parametrize(
    "yaml_text",
    [
        "search_interval_minutes: 10\n",
        "search_interval_minutes: 0\n",
        "search_interval_minutes: '20'\n",
        "search_interval_minutes: true\n",
        "active_hours: ['7:00', '22:00']\n",
        "active_hours: ['08:00']\n",
        "active_hours: '08:00-22:00'\n",
    ],
)
def test_search_interval_and_active_hours_validation(
    tmp_path, monkeypatch, yaml_text
) -> None:
    with pytest.raises(ConfigError):
        _load(tmp_path, monkeypatch, yaml_text)


def test_email_defaults(tmp_path, monkeypatch) -> None:
    settings = _load(tmp_path, monkeypatch, "mode: dry_run\n")
    assert settings.email_allowed_links == []
    assert settings.email_follow_up_days == 4
    assert settings.email_follow_up_window_days == 3


def test_email_block_is_loaded(tmp_path, monkeypatch) -> None:
    settings = _load(
        tmp_path,
        monkeypatch,
        "email:\n"
        "  allowed_links:\n"
        "    - https://github.com/example\n"
        "  follow_up_days: 6\n"
        "  follow_up_window_days: 2\n",
    )
    assert settings.email_allowed_links == ["https://github.com/example"]
    assert settings.email_follow_up_days == 6
    assert settings.email_follow_up_window_days == 2


@pytest.mark.parametrize(
    "yaml_text",
    [
        "email: [a]\n",
        "email:\n  allowed_links: 'https://github.com/x'\n",
        "email:\n  allowed_links:\n    - github.com/x\n",
        "email:\n  follow_up_days: 0\n",
        "email:\n  follow_up_days: true\n",
        "email:\n  follow_up_days: '4'\n",
        "email:\n  follow_up_window_days: -1\n",
        "email:\n  follow_up_window_days: true\n",
    ],
)
def test_email_block_validation(tmp_path, monkeypatch, yaml_text) -> None:
    with pytest.raises(ConfigError):
        _load(tmp_path, monkeypatch, yaml_text)
