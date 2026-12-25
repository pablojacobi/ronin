"""Los portales incluidos cumplen el contrato y conservan sus datos."""

from __future__ import annotations

import pytest

from ronin.portals.registry import builtin_registry
from ronin.portals.testing import contract_problems


@pytest.mark.parametrize(
    "portal", list(builtin_registry()), ids=lambda portal: portal.info.name
)
def test_builtin_portal_follows_the_contract(portal) -> None:
    assert contract_problems(portal) == []


def test_builtin_data_is_the_one_stored_and_shown_today() -> None:
    registry = builtin_registry()
    assert {name: registry.label(name) for name in registry.search_names()} == {
        "hn": "Hacker News",
        "wwr": "We Work Remotely",
        "himalayas": "Himalayas",
        "jobicy": "Jobicy",
        "pythonorg": "python.org Jobs",
        "workingnomads": "Working Nomads",
        "freelancer": "Freelancer.com",
        "contractsfinder": "Contracts Finder",
    }
    assert {
        portal.info.name: portal.info.attribution
        for portal in registry
        if portal.info.attribution
    } == {
        "himalayas": "Fuente: Himalayas (himalayas.app)",
        "jobicy": "Fuente: Jobicy (jobicy.com)",
        "workingnomads": "Fuente: Working Nomads (workingnomads.com)",
        "contractsfinder": "Fuente: Contracts Finder (contractsfinder.service.gov.uk). "
        "Contiene información del sector público con licencia Open Government Licence "
        "v3.0",
    }
    assert {portal.info.name for portal in registry if portal.info.card_only} == {
        "himalayas",
        "jobicy",
        "workingnomads",
        "contractsfinder",
    }
