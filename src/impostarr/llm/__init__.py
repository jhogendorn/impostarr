"""Shared LLM chat-completions client plus the identification engine built
on top of it, split across two modules:

- `impostarr.llm.client` -- the transport layer (`LlmClient`, providers,
  failover). Zero knowledge of episodes/candidates.
- `impostarr.llm.identify` -- the identification engine (`Roster`,
  `identify_episode`, prompt/schema construction). Depends on `client`,
  never the reverse.

This package re-exports the full public surface of both so existing
importers keep using `from impostarr.llm import ...` unchanged.
"""

from __future__ import annotations

from impostarr.llm.client import (
    _JSON_REMINDER,
    LlmAttempt,
    LlmClient,
    LlmContentError,
    LlmProvider,
    LlmUnavailable,
)
from impostarr.llm.identify import (
    CONFIDENCE_RUBRIC,
    GAP_MARKER,
    IdentificationResult,
    IdentifiedCandidate,
    Roster,
    RosterEntry,
    build_episode_roster,
    build_identification_system_prompt,
    build_identified_candidates,
    build_response_format,
    clamp01,
    filter_usable_candidates,
    identify_episode,
    render_blocks,
    sample_blocks,
    verify_quotes,
)

__all__ = [
    "CONFIDENCE_RUBRIC",
    "GAP_MARKER",
    "_JSON_REMINDER",
    "IdentificationResult",
    "IdentifiedCandidate",
    "LlmAttempt",
    "LlmClient",
    "LlmContentError",
    "LlmProvider",
    "LlmUnavailable",
    "Roster",
    "RosterEntry",
    "build_episode_roster",
    "build_identification_system_prompt",
    "build_identified_candidates",
    "build_response_format",
    "clamp01",
    "filter_usable_candidates",
    "identify_episode",
    "render_blocks",
    "sample_blocks",
    "verify_quotes",
]
