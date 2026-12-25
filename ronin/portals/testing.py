"""Comprobaciones del contrato para las pruebas de un portal.

from ronin.portals.testing import contract_problems, make_context

def test_contract():
    assert contract_problems(MyPortal) == []

async def test_fetch():
    ctx = make_context(MyPortal, transport=httpx.MockTransport(answer))
    jobs = await MyPortal(ctx).fetch()
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from ..errors import BilingualText
from ..http import Http
from ..i18n import Language, localized
from ..models import utcnow
from .base import (
    CAPABILITY_METHODS,
    Capability,
    Portal,
    PortalContext,
    PortalStore,
)
from .registry import PortalRegistry, PortalRegistryError

_CLASS_METHODS = (
    "validate_config",
    "amount",
    "draft_meta",
    "other_job_ids",
    "preview_lines",
    "starter_searches",
    "session_status",
)
"""El núcleo los llama en la clase, sin crear una instancia."""
_OPTIONAL_METHODS = (*_CLASS_METHODS, "prefilter", "key_parts", "before_confirm")


def _kind_problem(portal: type[Portal], method: str) -> str | None:
    expected = inspect.iscoroutinefunction(getattr(Portal, method))
    if inspect.iscoroutinefunction(getattr(portal, method)) == expected:
        return None
    return BilingualText(
        f"{method}() debe ser {'async' if expected else 'síncrono'}",
        f"{method}() must be {'async' if expected else 'sync'}",
    )


def contract_problems(portal: type[Portal], *, language: str = "es") -> list[str]:
    """Lo que el portal no cumple del contrato. Vacío si cumple todo.

    No llama a los métodos del portal, salvo `validate_config({})`: las claves que
    devuelve `draft_meta()` las revisa el núcleo al guardar el borrador. Con
    `language="en"` los textos salen en inglés.
    """
    found = _problems(portal)
    return [localized(Language(language), problem) for problem in found]


def _problems(portal: type[Portal]) -> list[str]:
    try:
        PortalRegistry([portal])
    except PortalRegistryError as exc:
        return [BilingualText(str(exc), exc.en)]
    info = portal.info
    problems: list[str] = []
    if not info.label.strip():
        problems.append(BilingualText("info.label está vacío", "info.label is empty"))
    if not info.capabilities:
        problems.append(
            BilingualText("info.capabilities está vacío", "info.capabilities is empty")
        )
    for capability in info.capabilities:
        if capability not in CAPABILITY_METHODS:
            problems.append(
                BilingualText(
                    f"capacidad desconocida: {capability!r}",
                    f"unknown capability: {capability!r}",
                )
            )
    for capability, methods in CAPABILITY_METHODS.items():
        declared = capability in info.capabilities
        for method in methods:
            current = getattr(portal, method)
            base = getattr(Portal, method)
            implemented = current is not base
            if declared and not implemented:
                problems.append(
                    BilingualText(
                        f"declara {capability} y le falta {method}()",
                        f"it declares {capability} and {method}() is missing",
                    )
                )
            elif implemented and not declared:
                problems.append(
                    BilingualText(
                        f"implementa {method}() sin declarar {capability}",
                        f"it implements {method}() without declaring {capability}",
                    )
                )
            elif implemented and (problem := _kind_problem(portal, method)):
                problems.append(problem)
    for method in _OPTIONAL_METHODS:
        if problem := _kind_problem(portal, method):
            problems.append(problem)
    for method in _CLASS_METHODS:
        if not isinstance(
            inspect.getattr_static(portal, method), (classmethod, staticmethod)
        ):
            problems.append(
                BilingualText(
                    f"{method}() debe ser classmethod o static",
                    f"{method}() must be a classmethod or static",
                )
            )
    if Capability.FETCH_JOB in info.capabilities and not info.hosts:
        problems.append(
            BilingualText(
                "declara fetch_job y le falta info.hosts",
                "it declares fetch_job and info.hosts is missing",
            )
        )
    if Capability.SUBMIT in info.capabilities and info.card_only:
        problems.append(
            BilingualText(
                "declara submit con info.card_only=True",
                "it declares submit with info.card_only=True",
            )
        )
    if any(problem.startswith("validate_config()") for problem in problems):
        return problems
    if not isinstance(portal.validate_config({}), list):
        problems.append(
            BilingualText(
                "validate_config() debe devolver una lista",
                "validate_config() must return a list",
            )
        )
    return problems


def _no_network(request: httpx.Request) -> httpx.Response:
    raise AssertionError(
        "la prueba intentó usar la red; pasa un transport falso / "
        "the test tried to use the network; pass a fake transport"
    )


def make_context(
    portal: type[Portal],
    *,
    config: Mapping[str, Any] | None = None,
    secrets: Mapping[str, str] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    clock: Callable[[], datetime] = utcnow,
    session_path: Path | None = None,
    client: Any = None,
) -> PortalContext:
    """Contexto en memoria. Sin `transport`, cualquier petición falla la prueba."""
    values: dict[str, str] = {}
    return PortalContext(
        config=config or {},
        secrets=secrets or {},
        http=Http(transport=transport or httpx.MockTransport(_no_network)),
        clock=clock,
        store=PortalStore(portal.info.name, get=values.get, set=values.__setitem__),
        session_path=session_path,
        client=client,
    )
