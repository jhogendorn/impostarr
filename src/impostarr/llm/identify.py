"""Shared LLM identification engine used by both LLM expert packages.

Builds the whole-series opaque-ref roster (`Roster`/`build_episode_roster`),
the identification prompt/schema, and `identify_episode` -- the entry point
`subs-llm`/`transcript-llm` call to turn evidence text into `Candidate`s via
`LlmClient` (see `impostarr.llm.client` for the transport layer this sits on
top of).
"""

from __future__ import annotations

import logging
import re
from typing import Any

from pydantic import BaseModel, Field
from rapidfuzz import fuzz

from impostarr.llm.client import LlmAttempt, LlmClient, LlmProvider
from impostarr.plugins.base import Candidate, CandidateIdent, ClaimedIdent

logger = logging.getLogger(__name__)

# Line placed between sampled blocks so the model does not read two blocks as
# continuous dialogue.
GAP_MARKER = "[...]"


def sample_blocks[T](items: list[T], budget: int, blocks: int = 4) -> list[list[T]]:
    """Evidence selection shared by both LLM experts. At most `budget` items:
    everything (one block) when it fits, else `blocks` contiguous blocks of
    `budget // blocks` items, evenly spaced so the first starts at the head
    and the last ends at the tail. Never the head alone: the cold open and
    theme song every episode shares are what a head cut keeps."""
    if len(items) <= budget:
        return [items]
    size = budget // blocks
    starts = [round(i * (len(items) - size) / (blocks - 1)) for i in range(blocks)]
    return [items[s : s + size] for s in starts]


def render_blocks(blocks: list[list[str]]) -> str:
    return f"\n{GAP_MARKER}\n".join("\n".join(b) for b in blocks)


class RosterEntry(BaseModel):
    """One roster episode's identity: its maparr episode id, and nothing
    else. Contract v2 dropped the season/episode this used to carry for a
    ref-vs-declaration cross-check -- a maparr document has a number under
    every system it maps, so "the ref's real numbering" is not one pair to
    put here, and the model's own declaration is recorded as
    `"declared"`-source evidence regardless (see `identify_episode`)."""

    episode_id: int


class Roster(BaseModel):
    """Whole-series episode roster for LLM prompts.

    Each episode gets an opaque ref (`e<maparr episode id>`) so the model
    answers with our own token instead of season/episode numbers -- see
    `docs/llm-identification.md`: models reliably pick the right episode but
    emit the wrong number for it, so the ref (never the number) is the
    authoritative answer channel. `lines` render as title (+ synopsis when
    present) per episode, one per roster entry; `entries` holds the ref ->
    `RosterEntry` map for local resolution.
    """

    lines: list[str]
    entries: dict[str, RosterEntry]

    def render(self) -> str:
        return "\n".join(self.lines)

    @staticmethod
    def _strip_brackets(ref: str) -> str:
        ref = ref.strip()
        if ref.startswith("[") and ref.endswith("]"):
            ref = ref[1:-1]
        return ref

    def resolve(self, ref: str) -> int | None:
        """Maps a ref the model returned back to a maparr episode id, or
        `None` if it doesn't match any ref we issued -- never a guess.
        Tolerates the ref being wrapped in brackets (e.g. `"[e688]"`), as
        observed from real providers under `json_object` mode."""
        entry = self.entries.get(self._strip_brackets(ref))
        return entry.episode_id if entry is not None else None


def build_episode_roster(episodes: list[dict[str, Any]]) -> Roster:
    """Builds a `Roster` covering the whole series -- never scoped to the
    claimed season, since scoping hides cross-season misplacement (see
    `docs/llm-identification.md`). `episodes` is `SeriesContext.episodes`:
    maparr episode documents. `id` is required and direct-indexed -- a
    malformed document fails loudly (KeyError) rather than silently
    producing a bogus entry. `title` and `synopsis` are optional and may be
    present-but-`None` (an episode the show's lane system doesn't describe);
    both are defaulted by value, not by key, so a `None` never leaks into
    the rendered line. A missing synopsis renders a title-only line rather
    than dropping the episode.

    Ordering is the lane's own `(season, episode)`, with `None` sorting
    last within each position -- a document whose lane doesn't number it
    still gets a roster line, at the end, rather than crashing the sort."""
    lines = []
    entries: dict[str, RosterEntry] = {}
    ordered = sorted(
        episodes,
        key=lambda e: (
            e.get("season") is None, e.get("season") or 0,
            e.get("episode") is None, e.get("episode") or 0,
        ),
    )
    for ep in ordered:
        episode_id = ep["id"]
        ref = f"e{episode_id}"
        entries[ref] = RosterEntry(episode_id=episode_id)
        line = f"[{ref}] {ep.get('title') or ''}"
        synopsis = ep.get("synopsis")
        if synopsis:
            line += f" — {synopsis}"
        lines.append(line)
    return Roster(lines=lines, entries=entries)


# There is deliberately no confidence penalty on declared-number
# "disagreement" any more. The model's declared season/episode is a
# self-reported number: its convention is whatever the model happened to
# use, so comparing it against any one system's numbering on the ref's
# maparr document is a cross-system comparison -- exactly the operation the
# numbering invariant forbids acting on. The ground-truth benchmark
# (`docs/american-dad-s05-ground-truth.md`) measured the old 0.8x penalty
# firing on *correct* identifications throughout (a numbering-confused
# show makes the model's declaration disagree with TVDB by design of the
# confusion), capping expert consensus below the quarantine threshold.
# Both values are still recorded in evidence, verbatim, for humans.

CONFIDENCE_RUBRIC = """Confidence rubric -- score each candidate independently against this scale:
- 0.9-1.0: A specific, distinctive plot event, character interaction, or named
  guest character/setting from that episode's synopsis appears verbatim or
  near-verbatim in the evidence text. Could not plausibly be any other episode.
- 0.6-0.8: Several matching plot elements, or one distinctive-but-not-unique
  match (e.g. a subplot that also appears in one or two other episodes).
- 0.3-0.5: Only thematic or tonal overlap (shared setting, character pairing,
  or genre beat) with no distinctive matched event.
- 0.0-0.2: The evidence is generic, formulaic, or filler dialogue (small talk,
  stock jokes, scene transitions) that could belong to almost any episode of
  the series. Score EVERY candidate low in this case -- do not force a high
  score onto one candidate just because it is the best of a bad set.
Scores between these bands are allowed -- interpolate rather than rounding to
the nearest anchor."""


class IdentifiedCandidate(BaseModel):
    """One resolved candidate from `identify_episode`. `episode_ids` is
    resolved from `refs` via `Roster.resolve` (one entry per ref, same
    order) -- maparr episode ids, and the declared season/episode is NEVER
    used to resolve them. A candidate is normally single-ref; more than one
    ref means the model judged the evidence to span multiple episodes (e.g.
    a combined multi-episode file) -- if ANY of its refs is unresolvable the
    whole candidate is dropped upstream rather than resolving a *different*
    span than what the model meant. The model's own declared numbers live in
    `evidence["declared"]` as a self-reported record -- never compared
    against anything, never an input to `confidence`."""

    episode_ids: list[int] = Field(min_length=1)
    refs: list[str] = Field(min_length=1)
    confidence: float
    evidence: dict[str, Any]


class IdentificationResult(BaseModel):
    """`identify_episode`'s return shape -- the engine Tasks 3/4 wire the
    `subs-llm`/`transcript-llm` experts onto. `candidates` may be empty;
    `none_of_these` is a first-class outcome, not inferred from an empty
    list (a model can return both, or an empty list without setting the
    flag). `model` is read from the response body of whichever provider
    answered (never inferred from `LlmProvider.model` config, which is
    wrong under failover); `attempts` accumulates the providers that fell
    through first. `provider` is the configured `LlmProvider.name` that
    ultimately served the request -- distinct from `model`, which can't
    disambiguate multiple configured providers that happen to serve the
    same model string; per-provider attribution is needed for telemetry
    (`docs/BACKLOG.md` item 5)."""

    candidates: list[IdentifiedCandidate]
    none_of_these: bool
    model: str
    provider: str | None = None
    attempts: list[LlmAttempt] = Field(default_factory=list)


def build_response_format() -> dict[str, Any]:
    """The `response_format` payload `identify_episode` sends: `json_schema`
    with `strict: true` (OpenAI Chat Completions structured-outputs shape).
    Per `docs/BACKLOG.md` item 1, providers that reject this format
    altogether are a `json_object` fallback case -- live behaviour per
    provider is recorded by Task 5, not detected here.

    Strict-mode legality: `refs` has no `minItems`/`maxItems` -- OpenAI's
    documented strict-mode constraints list array-bounds keywords as
    UNSUPPORTED, so a schema carrying one would 400 on every real strict
    request; the runtime empty-refs guard in `identify_episode` enforces
    "at least one ref" instead. `season`/`episode` are nullable
    (`["integer", "null"]`) via the documented strict-mode null-union
    idiom -- the model declares them `null` for a multi-ref candidate,
    since one season/episode pair can't describe a span -- while staying
    in `required`, because strict mode requires every property to be
    listed there regardless of nullability."""
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "episode_identification",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": {
                    "candidates": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "refs": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                },
                                "confidence": {"type": "number"},
                                "season": {"type": ["integer", "null"]},
                                "episode": {"type": ["integer", "null"]},
                                "numbering_convention": {"type": "string"},
                                "evidence_quotes": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                },
                            },
                            "required": [
                                "refs",
                                "confidence",
                                "season",
                                "episode",
                                "numbering_convention",
                                "evidence_quotes",
                            ],
                            "additionalProperties": False,
                        },
                    },
                    "none_of_these": {"type": "boolean"},
                },
                "required": ["candidates", "none_of_these"],
                "additionalProperties": False,
            },
        },
    }


def build_identification_system_prompt(series_title: str, roster: Roster) -> str:
    """System prompt for `identify_episode`: whole-series roster of opaque
    refs with synopses (never season-scoped -- see `build_episode_roster`),
    the confidence rubric, and instructions covering the multi-ref/declared-
    number cross-check, verbatim quotes, and the generic-evidence rule. The
    ref is stated as authoritative so the model doesn't try to reason its
    way to a season/episode number instead of picking from the roster."""
    return (
        f'You are identifying which episode(s) of the TV series "{series_title}" a piece of '
        "evidence text (subtitle or transcript excerpt) comes from.\n\n"
        f"Episode list (ref, title, synopsis):\n{roster.render()}\n\n"
        f"{CONFIDENCE_RUBRIC}\n\n"
        "Each candidate's refs is a list of one or more refs from the list above. Most "
        "candidates are a single ref; use more than one only when the evidence genuinely spans "
        "multiple episodes (e.g. a combined multi-episode file). For each candidate, also "
        "declare the season/episode number and numbering convention (aired order, production "
        "order, absolute, etc) you believe applies -- this is a cross-check only, never the "
        "answer; your refs choice is the answer regardless of what number you declare for it "
        "(always declare actual integers for a single-ref candidate -- null there wastes the "
        "cross-check; a single season/episode number cannot describe a multi-ref candidate, so ONLY "
        "for multi-ref candidates set season and episode to null). Quote the exact text from the evidence that supports "
        "each candidate verbatim in evidence_quotes -- do not paraphrase.\n\n"
        "If the evidence is generic or formulaic (the rubric's bottom band), still return your "
        "best-guess candidates, ranked, scored low per the rubric -- do not withhold them. "
        "Reserve an empty candidates list with none_of_these set to true for evidence that "
        "plausibly isn't from this series at all."
    )


def _identification_json_valid(data: dict[str, Any]) -> bool:
    """Shape validator for `identify_episode`'s response contract, used as
    `LlmClient`'s `validate` callback."""
    return isinstance(data.get("candidates"), list) and isinstance(data.get("none_of_these"), bool)


def clamp01(value: float) -> float:
    """Clamps `value` into `[0.0, 1.0]`. Public so `subs-llm`/`transcript-
    llm` (Tasks 3/4) can drop their own private copies."""
    return max(0.0, min(1.0, value))


async def identify_episode(
    client: LlmClient | list[LlmProvider],
    roster: Roster,
    series_title: str,
    evidence_text: str,
    *,
    max_attempts: int = 2,
) -> IdentificationResult:
    """Shared LLM identification engine: builds the refs-based prompt +
    strict schema, calls `client`, resolves each candidate's `refs` to
    maparr episode ids via `roster.resolve` (never via the declared
    season/episode -- see `docs/llm-identification.md`), records the model's
    declared numbers as self-reported evidence (never compared, never a
    confidence input), and returns an `IdentificationResult` for
    `subs-llm`/`transcript-llm` to map onto their `Candidate` contract.

    A single malformed candidate entry never aborts the whole response: a
    non-dict entry, a candidate with no/empty refs, one where ANY ref is
    unresolvable (partial resolution would fabricate a different episode
    span than the model meant), or one whose confidence/season/episode
    isn't coercible to number/int is logged and skipped -- the rest of the
    response is still returned. The only raises out of this function are
    `LlmUnavailable`/`LlmContentError` from a total request failure;
    callers keep their existing try/except mapping to
    `PluginResult(status="error")`.
    """
    if isinstance(client, list):
        client = LlmClient(client)

    messages = [
        {"role": "system", "content": build_identification_system_prompt(series_title, roster)},
        {"role": "user", "content": evidence_text},
    ]
    data, model, provider_name, attempts = await client.chat_json_with_provenance(
        messages,
        validate=_identification_json_valid,
        max_attempts=max_attempts,
        response_format=build_response_format(),
    )

    candidates: list[IdentifiedCandidate] = []
    for raw in data.get("candidates") or []:
        if not isinstance(raw, dict):
            logger.warning("identify_episode: dropping non-dict candidate entry: %r", raw)
            continue

        raw_refs = raw.get("refs")
        if not isinstance(raw_refs, list) or not raw_refs:
            logger.warning("identify_episode: dropping candidate with no refs: %r", raw)
            continue
        refs = [str(r) for r in raw_refs]

        episode_ids: list[int] = []
        for ref in refs:
            episode_id = roster.resolve(ref)
            if episode_id is None:
                episode_ids = []
                break
            episode_ids.append(episode_id)
        if not episode_ids:
            # Either no refs resolved, or (for a multi-ref candidate) at
            # least one didn't -- dropped whole rather than resolving a
            # different span than the model meant.
            logger.warning("identify_episode: dropping candidate with unresolvable ref among %r", refs)
            continue

        try:
            confidence = clamp01(float(raw.get("confidence", 0.0)))
        except (TypeError, ValueError):
            logger.warning(
                "identify_episode: dropping candidate with non-numeric confidence: %r",
                raw.get("confidence"),
            )
            continue

        try:
            declared_season = raw.get("season")
            declared_season = int(declared_season) if declared_season is not None else None
            declared_episode = raw.get("episode")
            declared_episode = int(declared_episode) if declared_episode is not None else None
        except (TypeError, ValueError):
            logger.warning(
                "identify_episode: dropping candidate with non-numeric season/episode: %r", raw
            )
            continue

        # The model's declared numbers are recorded as a self-reported
        # value: data for a human reading the evidence, never an input to
        # confidence (see the module comment above on why the old
        # disagreement penalty is gone).
        declared: dict[str, Any] | None = None
        if declared_season is not None and declared_episode is not None:
            declared = {
                "season": declared_season,
                "episode": declared_episode,
                "source": "declared",
                "convention_per_model": raw.get("numbering_convention"),
            }

        candidates.append(
            IdentifiedCandidate(
                episode_ids=episode_ids,
                refs=refs,
                confidence=confidence,
                evidence={
                    "evidence_quotes": list(raw.get("evidence_quotes") or []),
                    "declared": declared,
                },
            )
        )

    return IdentificationResult(
        candidates=candidates,
        none_of_these=bool(data.get("none_of_these", False)),
        model=model,
        provider=provider_name,
        attempts=attempts,
    )


_MIN_QUOTE_CHARS = 12  # below this a fuzzy match proves nothing: exact substring or unverified
# rapidfuzz partial_ratio (best same-length window). Measured: a one-word ASR
# variant scores 98 and a reworded line 94; synopsis-style sentences score 47-51.
_QUOTE_MATCH_SCORE = 90


def _normalise(text: str) -> str:
    return " ".join(re.sub(r"[^\w\s]", " ", text.lower()).split())


def _quote_verified(quote: str, norm_text: str) -> bool:
    q = _normalise(str(quote))
    if not q:
        return False
    if q in norm_text:
        return True
    return len(q) >= _MIN_QUOTE_CHARS and fuzz.partial_ratio(q, norm_text) >= _QUOTE_MATCH_SCORE


def verify_quotes(
    candidates: list[IdentifiedCandidate], evidence_text: str, discount: float
) -> list[IdentifiedCandidate]:
    """Checks each candidate's `evidence_quotes` against the text actually
    sent to the model. A candidate with quotes of which fewer than half
    verify has its confidence multiplied by `discount` (1.0 disables); any
    candidate with a failed quote carries them in `evidence["unverified_quotes"]`.
    No quotes: untouched. Run on the asserted candidates *before*
    `build_identified_candidates`, so the derived claimed-key entry
    (`1 - top confidence`) is computed from the discounted value: an
    unsupported assertion refutes the claim only as strongly as it is supported."""
    norm_text = _normalise(evidence_text)
    out = []
    for c in candidates:
        quotes = c.evidence.get("evidence_quotes") or []
        failed = [q for q in quotes if not _quote_verified(q, norm_text)]
        if not failed:
            out.append(c)
            continue
        confidence = c.confidence
        if (len(quotes) - len(failed)) * 2 < len(quotes):
            confidence = clamp01(confidence * discount)
        out.append(
            c.model_copy(
                update={
                    "confidence": confidence,
                    "evidence": {**c.evidence, "unverified_quotes": failed},
                }
            )
        )
    return out


def filter_usable_candidates(
    result: IdentificationResult,
) -> tuple[list[IdentifiedCandidate], str | None]:
    """Computes the shared abstain reason when no candidate is usable, so
    subs-llm and transcript-llm emit identical abstain reasons for
    identical LLM outcomes. Returns `(usable, abstain_reason)`:
    `abstain_reason` is `None` when `usable` is non-empty -- the caller
    should proceed to `build_identified_candidates` -- and otherwise one of
    `"LLM: none of these episodes"` (the model set `none_of_these`) or
    `"LLM returned no candidates"`. No decision was rendered either way: a
    derived dispute needs a real asserted alternative to anchor its
    confidence on (`docs/scoring.md` "Evidence integrity"), and there isn't
    one here.

    The only drop left is `identify_episode`'s own: a candidate with an
    unresolvable ref never reaches here. There used to be a second one --
    a multi-ref candidate spanning two seasons was dropped, because
    `CandidateIdent` could carry only one season and collapsing the span
    would have named a real-but-wrong episode. Contract v2's ids have no
    season to collapse, so a cross-season span now travels intact."""
    usable = list(result.candidates)
    if not usable:
        reason = "LLM: none of these episodes" if result.none_of_these else "LLM returned no candidates"
        return usable, reason
    return usable, None


def build_identified_candidates(
    result: IdentificationResult,
    usable: list[IdentifiedCandidate],
    claimed: ClaimedIdent,
    extra_evidence: dict[str, Any],
) -> list[Candidate]:
    """Maps a non-empty list of `IdentifiedCandidate` (`usable`, from
    `filter_usable_candidates`) onto the expert `Candidate` contract, then
    appends the derived claimed-dispute candidate if none of them resolved
    to the claimed episode. Episode ids come from `identify_episode`'s ref
    resolution against the roster -- never from the model's declared
    (untrusted) season/episode, which is recorded as evidence only. The
    derived dispute anchors on the actual highest confidence among
    `usable`, not whichever one is listed first -- the model's ranking is
    unverified self-report, same reasoning as trusting refs over declared
    numbers. `model`/`provider`/`attempts` provenance comes from `result`
    (not unpacked by the caller) so both experts populate it identically;
    `extra_evidence` carries the one field that genuinely differs per
    expert (`cue_count` for subs-llm, `segment_count` for transcript-llm).
    The derived dispute's evidence always uses `{"derived": True, ...}` --
    the sole convention for "this candidate wasn't asserted by the LLM,
    it's a bookkeeping stand-in for the claimed episode"."""
    candidates: list[Candidate] = []
    claimed_ids = set(claimed.episode_ids)
    found_claimed = False

    for identified in usable:
        evidence = {
            **identified.evidence,
            "source": "llm",
            "model": result.model,
            "provider": result.provider,
            "attempts": [a.model_dump() for a in result.attempts],
            **extra_evidence,
        }
        candidates.append(
            Candidate(
                confidence=identified.confidence,
                ident=CandidateIdent(
                    series="claimed", episode_ids=list(identified.episode_ids)
                ),
                evidence=evidence,
            )
        )
        if set(identified.episode_ids) == claimed_ids:
            found_claimed = True

    if not found_claimed:
        top_confidence = max(c.confidence for c in usable)
        candidates.append(
            Candidate(
                confidence=clamp01(1 - top_confidence),
                ident=CandidateIdent(
                    series="claimed", episode_ids=list(claimed.episode_ids)
                ),
                evidence={
                    "derived": True,
                    "reason": "top LLM candidate did not include the claimed episode",
                    "top_confidence": top_confidence,
                },
            )
        )

    return candidates
