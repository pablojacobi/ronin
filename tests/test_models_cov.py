from __future__ import annotations

from ronin.models import Lead, check_transition, utcnow


def test_lead_key_is_source_and_job_id() -> None:
    lead = Lead(id=None, source="hn", job_id="42")
    assert lead.key == ("hn", "42")
    assert utcnow().tzinfo is not None


def test_preview_ready_can_fail_before_sending_and_retry() -> None:
    check_transition("preview_ready", "failed")
    check_transition("failed", "carded")
