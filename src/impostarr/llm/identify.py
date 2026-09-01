"""Shared LLM identification engine used by both LLM expert packages.

Builds the whole-series opaque-ref roster (`Roster`/`build_episode_roster`),
the identification prompt/schema, and `identify_episode` -- the entry point
`subs-llm`/`transcript-llm` call to turn evidence text into `Candidate`s via
`LlmClient` (see `impostarr.llm.client` for the transport layer this sits on
top of).
"""

from __future__ import annotations

import logging
from typing import Any

from pydantic import BaseModel, Field

from impostarr.llm.client import LlmAttempt, LlmClient, LlmProvider
from impostarr.numbering import EpisodeNumbering
from impostarr.plugins.base import Candidate, CandidateIdent, ClaimedIdent

logger = logging.getLogger(__name__)


class RosterEntry(BaseModel):
    """One roster episode's identity: the Sonarr episode id plus its real
    (season, episode) numbering. The numbering is carried here -- not just
    the id -- because Task 2's ref-vs-number cross-check needs it: the
    model is also asked to declare a season/episode/numbering-convention
    alongside its ref pick, and disagreement between that declaration and
    the ref's *actual* numbering is a measurable confusion signal (see
    `docs/llm-identification.md` experiment 4 -- models pick the right
    episode and then emit the wrong number for it). The ref stays the
    authoritative answer; numbering here is only ever the cross-check."""

    episode_id: int
    season: int
    episode: int


class Roster(BaseModel):
    """Whole-series episode roster for LLM prompts.

    Each episode gets an opaque ref (`e<episode_id>`) so the model answers
    with our own token instead of season/episode numbers -- see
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
        """Maps a ref the model returned back to a Sonarr episode id, or
        `None` if it doesn't match any ref we issued -- never a guess.
        Tolerates the ref being wrapped in brackets (e.g. `"[e688]"`), as
        observed from real providers under `json_object` mode."""
        entry = self.entries.get(self._strip_brackets(ref))
        return entry.episode_id if entry is not None else None

    def numbering(self, ref: str) -> EpisodeNumbering | None:
        """Maps a ref to its real numbering under the roster's source
        (Sonarr/TVDB) -- or `None` if the ref is unknown. Bracket-tolerant
        like `resolve`."""
        entry = self.entries.get(self._strip_brackets(ref))
        if entry is None:
            return None
        return EpisodeNumbering(season=entry.season, episode=entry.episode, source="tvdb")


def build_episode_roster(episodes: list[dict[str, Any]]) -> Roster:
    """Builds a `Roster` covering the whole series -- never scoped to the
    claimed season, since scoping hides cross-season misplacement (see
    `docs/llm-identification.md`). `episodes` is `SeriesContext.episodes`:
    Sonarr-shaped dicts. `id`, `season_number`, and `episode_number` are
    required and direct-indexed -- a malformed dict fails loudly (KeyError)
    rather than silently producing a bogus entry. `title` and `overview`
    (the synopsis) are optional and may be present-but-`None` (Sonarr sends
    `null` for unaired/untitled episodes and missing synopses); both are
    defaulted by value, not by key, so a `None` never leaks into the
    rendered line. A missing synopsis renders a title-only line rather than
    dropping the episode."""
    lines = []
    entries: dict[str, RosterEntry] = {}
    for ep in sorted(episodes, key=lambda e: (e["season_number"], e["episode_number"])):
        episode_id = ep["id"]
        ref = f"e{episode_id}"
        entries[ref] = RosterEntry(
            episode_id=episode_id, season=ep["season_number"], episode=ep["episode_number"]
        )
        line = f"[{ref}] {ep.get('title') or ''}"
        overview = ep.get("overview")
        if overview:
            line += f" — {overview}"
        lines.append(line)
    return Roster(lines=lines, entries=entries)


# There is deliberately no confidence penalty on declared-number
# "disagreement" any more. The model's declared season/episode is a
# `"declared"`-source number (`impostarr.numbering`): its convention is
# whatever the model happened to use, so comparing it against the ref's
# tvdb numbering is a cross-source comparison -- exactly the operation the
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
    order) -- the declared season/episode is NEVER used to resolve it, only
    to cross-check it (see `evidence["numbering_disagreement"]`). A
    candidate is normally single-ref; more than one ref means the model
    judged the evidence to span multiple episodes (e.g. a combined
    multi-episode file) -- if ANY of its refs is unresolvable the whole
    candidate is dropped upstream rather than resolving a *different* span
    than what the model meant. `numbering` is the ref's real
    `(season, episode)` from `Roster.numbering`, populated only for
    single-ref candidates: one season/episode pair cannot describe a
    multi-episode span, so `numbering` stays `None` for multi-ref
    candidates. The model's own declared numbers live in
    `evidence["declared"]` as a `"declared"`-source record -- never
    compared against `numbering`, never an input to `confidence`."""

    episode_ids: list[int] = Field(min_length=1)
    refs: list[str] = Field(min_length=1)
    confidence: float
    numbering: EpisodeNumbering | None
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
    episode ids via `roster.resolve` (never via the declared season/episode
    -- see `Roster.numbering`'s docstring and
    `docs/llm-identification.md`), records the model's declared numbers as
    `"declared"`-source evidence (never compared, never a confidence
    input), and returns an `IdentificationResult` for `subs-llm`/`transcript-llm`
    (Tasks 3/4) to map onto their `Candidate` contract.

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

        # `numbering` is OUR roster's fact about the ref (tvdb-sourced),
        # populated for single-ref candidates only -- one season/episode
        # pair can't describe a multi-episode span. The model's declared
        # numbers are recorded beside it as a `"declared"`-source value:
        # data for a human reading the evidence, never an input to
        # confidence (see the module comment above on why the old
        # disagreement penalty is gone).
        numbering: EpisodeNumbering | None = None
        if len(refs) == 1:
            numbering = roster.numbering(refs[0])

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
                numbering=numbering,
                evidence={
                    "evidence_quotes": list(raw.get("evidence_quotes") or []),
                    "declared": declared,
                    "ref_numbering": numbering.model_dump() if numbering is not None else None,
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


def same_season(identified: IdentifiedCandidate, roster: Roster) -> bool:
    """True unless a multi-ref candidate's refs resolve to more than one
    season. `CandidateIdent` can only represent a single season per
    candidate, so a genuinely cross-season span (reachable now that the
    roster covers the whole series) would silently misnormalize into a
    real-but-wrong episode -- e.g. [S1E10, S2E01] naively collapsed to
    season=1, episodes=[10, 1] resolves to the real S1E01, not the model's
    intent. Dropped rather than fabricated, mirroring `identify_episode`'s
    own drop-don't-fabricate handling of unresolvable refs. Shared by
    subs-llm and transcript-llm via `filter_usable_candidates`."""
    seasons = {roster.numbering(ref).season for ref in identified.refs}
    return len(seasons) == 1


def filter_usable_candidates(
    result: IdentificationResult, roster: Roster
) -> tuple[list[IdentifiedCandidate], str | None]:
    """Filters `result.candidates` down to same-season-only candidates (see
    `same_season`) and computes the shared abstain reason when none remain
    usable, so subs-llm and transcript-llm emit identical abstain reasons
    for identical LLM outcomes. Returns `(usable, abstain_reason)`:
    `abstain_reason` is `None` when `usable` is non-empty -- the caller
    should proceed to `build_identified_candidates` -- and otherwise one of
    `"LLM: none of these episodes"` (the model set `none_of_these`) or
    `"LLM returned no candidates"`, chosen from `result.none_of_these`
    regardless of whether the emptiness came from a genuinely empty
    response or the cross-season drop emptying an otherwise non-empty one.
    No decision was rendered either way: a derived dispute needs a real
    asserted alternative to anchor its confidence on (`docs/scoring.md`
    "Evidence integrity"), and there isn't one here."""
    usable = [c for c in result.candidates if same_season(c, roster)]
    if len(usable) != len(result.candidates):
        logger.debug(
            "identify_episode: dropped %d cross-season multi-ref candidate(s)",
            len(result.candidates) - len(usable),
        )
    if not usable:
        reason = "LLM: none of these episodes" if result.none_of_these else "LLM returned no candidates"
        return usable, reason
    return usable, None


def build_identified_candidates(
    result: IdentificationResult,
    usable: list[IdentifiedCandidate],
    roster: Roster,
    claimed: ClaimedIdent,
    extra_evidence: dict[str, Any],
) -> list[Candidate]:
    """Maps a non-empty, already season-filtered list of `IdentifiedCandidate`
    (`usable`, from `filter_usable_candidates`) onto the expert `Candidate`
    contract, then appends the derived claimed-dispute candidate if none of
    them resolved to the claimed episode. Season/episode numbers come from
    `roster.numbering` -- the same roster `identify_episode` resolved refs
    against -- never from the model's declared (untrusted) season/episode.
    The derived dispute anchors on the actual highest confidence among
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
        numbering = [roster.numbering(ref) for ref in identified.refs]
        season = numbering[0].season
        episodes = [n.episode for n in numbering]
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
                    series="claimed", season=season, episodes=episodes, source="tvdb"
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
                    series="claimed",
                    season=claimed.season,
                    episodes=list(claimed.episodes),
                    source="tvdb",
                ),
                evidence={
                    "derived": True,
                    "reason": "top LLM candidate did not include the claimed episode",
                    "top_confidence": top_confidence,
                },
            )
        )

    return candidates
