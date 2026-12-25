"""Filtros duros, normalización de jobs y validación de la rúbrica."""

from __future__ import annotations

from .jobs import normalize_job
from .rules.contact import _is_phone_match as _is_phone_match
from .rules.contact import _looks_like_date as _looks_like_date
from .rules.contact import _short_fragment as _short_fragment
from .rules.contact import find_contact
from .rules.drafts import validate_draft, validate_email_draft
from .rules.errors import (
    DraftContactError,
    DraftLengthError,
    DraftUnusableError,
    RubricError,
)
from .rules.filters import fixed_rate_reason, hard_filter_hits, hard_filters
from .rules.letter_language import (
    EMPTY_ANSWER_FALLBACK,
    EMPTY_ANSWER_FALLBACK_NO_SITE,
)
from .rules.links import Site as Site
from .rules.links import posting_permitted_links
from .rules.links import strip_unlisted_links as strip_unlisted_links
from .rules.reputation import REPUTATION_LANE as REPUTATION_LANE
from .rules.reputation import reputation_eligibility
from .rules.scoring import _client_criterion as _client_criterion
from .rules.scoring import has_client_history as has_client_history
from .rules.scoring import parse_score
from .rules.sentences import remove_blocked_sentences, split_sentences

__all__ = [
    "EMPTY_ANSWER_FALLBACK",
    "EMPTY_ANSWER_FALLBACK_NO_SITE",
    "DraftContactError",
    "DraftLengthError",
    "DraftUnusableError",
    "RubricError",
    "remove_blocked_sentences",
    "split_sentences",
    "find_contact",
    "fixed_rate_reason",
    "posting_permitted_links",
    "hard_filter_hits",
    "hard_filters",
    "normalize_job",
    "parse_score",
    "reputation_eligibility",
    "validate_draft",
    "validate_email_draft",
]
