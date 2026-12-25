"""Registro de portales, entry points y comprobaciones del contrato."""

from __future__ import annotations

import re
from dataclasses import fields, replace
from pathlib import Path
from typing import Any

import pytest

from ronin import service
from ronin.config import ConfigError
from ronin.portals import registry as registry_module
from ronin.portals.base import (
    CAPABILITY_METHODS,
    Capability,
    Portal,
    PortalInfo,
    PortalStore,
    SubmitInfo,
)
from ronin.portals.registry import (
    PortalRegistry,
    PortalRegistryError,
    builtin_registry,
    check_search_portals,
    load_registry,
    load_secrets,
    missing_requirements,
    source_problems,
)
from ronin.portals.testing import contract_problems, make_context
from tests.conftest import FakeEntryPoint


def make_portal(name: str = "acme", **info: Any) -> type[Portal]:
    info.setdefault("capabilities", frozenset({Capability.SEARCH}))

    class Acme(Portal):
        async def fetch(self) -> list[dict[str, Any]]:
            return []

    Acme.info = PortalInfo(name=name, label="Acme", **info)
    return Acme


ON = {"enabled": True}


@pytest.mark.parametrize(
    "name", ["", "Acme", "acme-jobs", "acmé", "a" * 33, "acme\n", 7]
)
def test_invalid_command_name_is_rejected(name) -> None:
    with pytest.raises(PortalRegistryError, match="nombre de portal inválido"):
        PortalRegistry([make_portal(name)])


@pytest.mark.parametrize("name", ["estado", "demo", "start"])
def test_name_of_a_bot_command_is_rejected(name) -> None:
    with pytest.raises(PortalRegistryError, match=f"choca con el comando /{name}"):
        PortalRegistry([make_portal(name)])


@pytest.mark.parametrize("name", ["pasted", "telegram", "smtp"])
def test_reserved_name_is_rejected(name) -> None:
    with pytest.raises(PortalRegistryError, match="está reservado"):
        PortalRegistry([make_portal(name)])


def test_name_of_a_builtin_portal_is_a_duplicate() -> None:
    registry = builtin_registry()
    with pytest.raises(PortalRegistryError, match="más de un portal"):
        registry.register(make_portal("upwork"))


def test_search_portals_must_exist_unless_they_failed_to_load() -> None:
    registry = builtin_registry()
    check_search_portals([{"name": "a", "query": "a"}], registry, {})
    with pytest.raises(ConfigError, match="«a»: portal desconocido 'acme'; .*upwork"):
        check_search_portals([{"name": "a", "portal": "acme"}], registry, {})
    # Uno instalado que el dueño apagó no se carga, y sus búsquedas pueden quedar.
    off = {"acme": {"enabled": False}}
    check_search_portals([{"name": "a", "portal": "acme"}], registry, off)
    registry.failures["acme"] = PortalRegistryError("roto", "broken")
    check_search_portals([{"name": "a", "portal": "acme"}], registry, {})


def test_duplicate_name_is_an_error() -> None:
    registry = PortalRegistry([make_portal()])
    with pytest.raises(PortalRegistryError, match="más de un portal") as caught:
        registry.register(make_portal())
    assert caught.value.en == "more than one portal is named acme"


@pytest.mark.parametrize("value", [object(), Portal, "acme"])
def test_only_portal_classes_with_info_are_registered(value) -> None:
    with pytest.raises(PortalRegistryError, match="no es una clase Portal"):
        PortalRegistry([value])


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("label", None),
        ("homepage", 5),
        ("hosts", ["acme.example"]),
        ("hosts", (5,)),
        ("attribution", 5),
        ("capabilities", None),
        ("capabilities", frozenset({5})),
        ("config_help", None),
        ("secrets", "ACME_TOKEN"),
        ("secrets", (None,)),
        ("submit", None),
        ("card_only", None),
        ("config_keys", ["topic"]),
        ("config_keys", {"topic": "entero"}),
        ("max_words", "250"),
        ("letter_hosts", "acme.example"),
    ],
)
def test_info_field_with_a_wrong_type_is_rejected(field, value) -> None:
    portal = make_portal()
    portal.info = replace(portal.info, **{field: value})
    with pytest.raises(PortalRegistryError, match=rf"info\.{field}[ \[]"):
        PortalRegistry([portal])


@pytest.mark.parametrize(
    ("field", "value"),
    [("name", None), ("masculine", 1), ("per_day", "2"), ("per_month", True)],
)
def test_submit_field_with_a_wrong_type_is_rejected(field, value) -> None:
    portal = make_portal(submit=SubmitInfo(**{field: value}))
    with pytest.raises(PortalRegistryError, match=f"info.submit.{field} "):
        PortalRegistry([portal])


@pytest.mark.parametrize("value", [0, -1, float("nan"), float("inf"), True, "60"])
@pytest.mark.parametrize("field", ["prepare_seconds", "confirm_seconds"])
def test_time_limit_has_to_be_a_positive_number(field, value) -> None:
    portal = make_portal(submit=SubmitInfo(**{field: value}))
    with pytest.raises(PortalRegistryError, match=f"info.submit.{field} "):
        PortalRegistry([portal])


def test_time_limit_can_be_an_integer() -> None:
    assert PortalRegistry([make_portal(submit=SubmitInfo(confirm_seconds=300))])


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("enabled_key", "enabled"),
        ("per_day_key", "max_new_per_run"),
        ("per_month_key", "max_age_hours"),
        ("per_day_key", "send_enabled"),
        ("per_month_key", "send_per_day"),
        ("enabled_key", ""),
        ("receipt_key", "job"),
        ("receipt_key", "contact_removed"),
        ("receipt_key", "period_days"),
        ("receipt_key", ""),
    ],
)
def test_submit_key_of_the_core_is_rejected(field, value) -> None:
    portal = make_portal(submit=SubmitInfo(**{field: value}))
    with pytest.raises(PortalRegistryError, match=f"info.submit.{field} .*{value}"):
        PortalRegistry([portal])
    assert f"info.submit.{field} " in contract_problems(portal)[0]


@pytest.mark.parametrize("name", ["dry_run", "amount", "url", "email", "pasted"])
def test_name_of_a_core_preview_key_is_rejected(name) -> None:
    assert contract_problems(make_portal(name)) == [
        f"el nombre de portal {name} está reservado"
    ]


def test_every_preview_key_the_core_reads_is_reserved() -> None:
    read = {
        key
        for path in Path(service.__file__).parent.glob("*.py")
        for key in re.findall(
            r"""preview(?:\.get\(|\[)["'](\w+)["']""", path.read_text(encoding="utf-8")
        )
    }
    assert {"amount", "dry_run", "period_days"} <= read
    assert read - registry_module.CORE_PREVIEW_KEYS == set()


def test_every_info_field_is_checked() -> None:
    declared = {item.name for item in fields(PortalInfo)}
    assert set(registry_module._INFO_TYPES) == declared - {"name"}


def test_lookups_and_sending_route() -> None:
    registry = PortalRegistry(
        [
            make_portal("acme"),
            make_portal(
                "sender",
                capabilities=frozenset({Capability.SEARCH, Capability.SUBMIT}),
            ),
            make_portal("quiet", capabilities=frozenset()),
        ]
    )
    assert registry.search_names() == ["acme", "sender"]
    assert registry.label("acme") == "Acme"
    assert registry.label("otro") == "otro"
    assert registry.submitter("sender") is registry.get("sender")
    assert registry.submitter("acme") is None
    assert registry.submitter("desinstalado") is None
    assert registry.applies_outside("acme") is True
    assert registry.applies_outside("sender") is False
    assert builtin_registry().applies_outside("freelancer") is False
    assert registry.applies_outside("upwork") is False
    assert registry.applies_outside("pasted") is False
    # Un portal que ya no está cargado nunca cae en el envío de Upwork.
    assert registry.applies_outside("desinstalado") is True


def test_enabled_entry_point_is_loaded(install_portals) -> None:
    portal = make_portal()
    install_portals(FakeEntryPoint("acme", portal))
    registry = load_registry({"acme": ON})
    assert registry.get("acme") is portal
    assert registry.failures == {}


@pytest.mark.parametrize("sources", [{}, {"acme": {}}, {"acme": {"enabled": False}}])
def test_disabled_entry_point_is_not_imported(install_portals, sources) -> None:
    point = FakeEntryPoint("acme", make_portal())
    install_portals(point)
    registry = load_registry(sources)
    assert point.loads == 0
    assert registry.get("acme") is None
    assert registry.failures == {}


def test_import_failure_is_reported_without_its_text(install_portals, caplog) -> None:
    good = make_portal("good")
    install_portals(
        FakeEntryPoint("acme", ImportError("token=SECRETO")),
        FakeEntryPoint("good", good),
    )
    registry = load_registry({"acme": ON, "good": ON})
    assert registry.get("good") is good
    assert registry.get("acme") is None
    assert str(registry.failures["acme"]) == "no se pudo importar (ImportError)"
    assert "portal acme no cargado" in caplog.text
    assert "SECRETO" not in caplog.text


def test_import_that_exits_does_not_stop_the_rest(install_portals) -> None:
    good = make_portal("good")
    install_portals(FakeEntryPoint("acme", SystemExit(3)), FakeEntryPoint("good", good))
    registry = load_registry({"acme": ON, "good": ON})
    assert registry.get("good") is good
    assert str(registry.failures["acme"]) == "no se pudo importar (SystemExit)"


def test_import_does_not_hide_a_keyboard_interrupt(install_portals) -> None:
    install_portals(FakeEntryPoint("acme", KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        load_registry({"acme": ON})


def test_two_packages_with_one_name_disable_both(install_portals) -> None:
    install_portals(
        FakeEntryPoint("acme", make_portal()), FakeEntryPoint("acme", make_portal())
    )
    registry = load_registry({"acme": ON})
    assert registry.get("acme") is None
    assert "más de un portal" in str(registry.failures["acme"])


def test_entry_point_cannot_replace_a_builtin(install_portals, monkeypatch) -> None:
    builtin = make_portal()
    monkeypatch.setattr(registry_module, "BUILTIN_PORTALS", (builtin,))
    point = FakeEntryPoint("acme", make_portal())
    install_portals(point)
    registry = load_registry({"acme": ON})
    assert point.loads == 0
    assert registry.get("acme") is None
    assert "más de un portal" in str(registry.failures["acme"])
    assert registry.label("acme") == "Acme"


def test_entry_point_with_another_or_invalid_name_fails(install_portals) -> None:
    install_portals(
        FakeEntryPoint("acme", make_portal("other")),
        FakeEntryPoint("Bad-Name", make_portal()),
        FakeEntryPoint("thing", object()),
    )
    registry = load_registry({"acme": ON, "Bad-Name": ON, "thing": ON})
    assert "trae un portal llamado 'other'" in str(registry.failures["acme"])
    assert "nombre de portal inválido" in str(registry.failures["Bad-Name"])
    assert "no es una clase Portal" in str(registry.failures["thing"])


def test_secrets_are_limited_to_the_declared_ones(tmp_path) -> None:
    portal = make_portal(secrets=("ACME_TOKEN", "ACME_KEY"))
    (tmp_path / "acme.env").write_text("ACME_TOKEN=abc\nOTRO=x\nACME_KEY=\n")
    assert load_secrets(portal.info, tmp_path) == {"ACME_TOKEN": "abc"}
    assert missing_requirements(portal, {}, tmp_path) == ["ACME_KEY (acme.env)"]


def test_secrets_are_trimmed_like_the_freelancer_token(tmp_path) -> None:
    portal = make_portal(secrets=("ACME_TOKEN", "ACME_KEY"))
    (tmp_path / "acme.env").write_text("ACME_TOKEN=' abc '\nACME_KEY='  '\n")
    assert load_secrets(portal.info, tmp_path) == {"ACME_TOKEN": "abc"}
    assert missing_requirements(portal, {}, tmp_path) == ["ACME_KEY (acme.env)"]


def test_context_hides_secrets_and_scopes_the_store() -> None:
    ctx = make_context(make_portal(), secrets={"ACME_TOKEN": "SECRETO"})
    assert "SECRETO" not in repr(ctx)
    values: dict[str, str] = {}
    one = PortalStore("one", get=values.get, set=values.__setitem__)
    two = PortalStore("two", get=values.get, set=values.__setitem__)
    one.set("cursor", "5")
    assert one.get("cursor") == "5"
    assert two.get("cursor") is None
    assert two.get("cursor", "0") == "0"


def test_legacy_key_is_only_a_read_fallback() -> None:
    values = {"viejo": "1"}
    store = PortalStore(
        "one", get=values.get, set=values.__setitem__, legacy={"cursor": "viejo"}
    )
    assert store.get("cursor") == "1"
    assert store.get("otro") is None
    store.set("cursor", "2")
    assert store.get("cursor") == "2"
    assert values == {"viejo": "1", "portal:one:cursor": "2"}


async def test_context_for_tests_has_no_network() -> None:
    ctx = make_context(make_portal())
    with pytest.raises(AssertionError, match="usar la red"):
        await ctx.http.get_text("https://acme.example/jobs")


def test_contract_accepts_a_minimal_portal() -> None:
    assert contract_problems(make_portal()) == []


def test_contract_finds_each_problem() -> None:
    class Wrong(Portal):
        info = PortalInfo(
            name="wrong",
            label=" ",
            capabilities=frozenset(
                {Capability.SEARCH, Capability.FETCH_JOB, Capability.SUBMIT, "volar"}
            ),
            card_only=True,
        )

        def fetch(self):
            return []

        async def login(self) -> None:
            return None

        @classmethod
        def validate_config(cls, raw):
            return None

    problems = "\n".join(contract_problems(Wrong))
    for expected in (
        "info.label está vacío",
        "capacidad desconocida: 'volar'",
        "fetch() debe ser async",
        "declara fetch_job y le falta get_job()",
        "implementa login() sin declarar login",
        "declara fetch_job y le falta info.hosts",
        "declara submit con info.card_only=True",
        "validate_config() debe devolver una lista",
    ):
        assert expected in problems


@pytest.mark.parametrize(
    "method", ["validate_config", "amount", "draft_meta", "preview_lines"]
)
def test_contract_reports_a_class_method_made_for_instances(method) -> None:
    def wrong(self, *args, **kwargs):
        return []

    portal = make_portal()
    setattr(portal, method, wrong)
    assert contract_problems(portal) == [f"{method}() debe ser classmethod o static"]
    setattr(portal, method, staticmethod(lambda *args, **kwargs: []))
    assert contract_problems(portal) == []


@pytest.mark.parametrize(
    "method", ["amount", "draft_meta", "prefilter", "preview_lines", "key_parts"]
)
def test_contract_reports_an_async_method_the_core_does_not_await(method) -> None:
    async def wrong(*args, **kwargs):
        return ()

    portal = make_portal()
    setattr(portal, method, staticmethod(wrong))
    assert contract_problems(portal) == [f"{method}() debe ser síncrono"]


def test_contract_reports_a_before_confirm_that_is_not_async() -> None:
    portal = make_portal()
    portal.before_confirm = lambda self, lead, preview: None
    assert contract_problems(portal) == ["before_confirm() debe ser async"]


def test_contract_needs_capabilities_and_a_valid_name() -> None:
    empty = make_portal(capabilities=frozenset())
    problems = contract_problems(empty)
    assert "info.capabilities está vacío" in problems
    assert "nombre de portal inválido" in contract_problems(make_portal("No"))[0]


def test_every_capability_has_methods_in_the_base_class() -> None:
    assert set(CAPABILITY_METHODS) == set(Capability)
    for methods in CAPABILITY_METHODS.values():
        for method in methods:
            assert callable(getattr(Portal, method))


ON_TEXTS = [True, "true", "yes", "on", "True", "YES", " On ", "y", "Y", 1, "1"]
OFF_TEXTS = [False, "false", "no", "off", "False", "NO", " Off ", "n", "N", 0, "0"]
BAD_ENABLED = ["", "x-privado", "si", "2", "1.0", 2, -1, 1.5, 1.0, 0.0, [], {"a": 1}]


@pytest.mark.parametrize("value", ON_TEXTS)
def test_enabled_accepts_the_texts_that_mean_yes(install_portals, value) -> None:
    portal = make_portal()
    install_portals(FakeEntryPoint("acme", portal))
    sources = {"acme": {"enabled": value}, "hn": {"enabled": value}}
    registry = load_registry(sources)
    assert registry.get("acme") is portal
    assert registry.in_use("hn", sources, []) is True
    assert source_problems(sources, registry) == []


@pytest.mark.parametrize("value", OFF_TEXTS)
def test_enabled_accepts_the_texts_that_mean_no(install_portals, value) -> None:
    point = FakeEntryPoint("acme", make_portal())
    install_portals(point)
    sources = {name: {"enabled": value} for name in ("acme", "hn", "upwork")}
    registry = load_registry(sources)
    assert point.loads == 0
    assert registry.in_use("hn", sources, []) is False
    assert registry.in_use("upwork", sources, [{"name": "a"}]) is False
    assert source_problems(sources, registry) == []


@pytest.mark.parametrize("value", BAD_ENABLED)
def test_another_enabled_is_an_error_and_stays_off(install_portals, value) -> None:
    point = FakeEntryPoint("acme", make_portal())
    install_portals(point)
    sources = {name: {"enabled": value} for name in ("acme", "hn", "upwork")}
    registry = load_registry(sources)
    assert point.loads == 0
    assert registry.in_use("hn", sources, []) is False
    assert registry.in_use("upwork", sources, [{"name": "a"}]) is False
    problems = source_problems(sources, registry)
    assert [item.name for item in problems] == ["acme", "hn", "upwork"]
    for item in problems:
        accepted = "true/false, yes/no, y/n, on/off"
        assert f"sources.{item.name}.enabled debe ser {accepted} o 1/0" == item.es
        assert f"sources.{item.name}.enabled must be {accepted} or 1/0" == item.en
        assert not item.warning and "x-privado" not in item.es + item.en


def test_without_enabled_the_searches_of_a_portal_decide() -> None:
    registry = builtin_registry()
    for sources in ({}, {"upwork": {}}, {"upwork": {"enabled": None}}):
        assert registry.in_use("upwork", sources, [{"name": "a"}]) is True
        assert registry.in_use("upwork", sources, []) is False
        assert source_problems(sources, registry) == []
