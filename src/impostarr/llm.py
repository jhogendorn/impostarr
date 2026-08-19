"""Shared LLM chat-completions client with ordered-provider failover.

Extracted from `impostarr_expert_subs_llm`'s original HTTP machinery so it
can be reused by any identifier plugin that talks to an OpenAI-compatible
`/chat/completions` endpoint (subs-llm today, transcript-llm next).

Failover contract: `chat_json` tries `providers` in order, falling through
to the next one ONLY when a provider looks unavailable/exhausted:
  - HTTP 401/402/403/429
  - a response body carrying an `insufficient_quota` error code (some
    OpenAI-compatible servers report quota exhaustion via other statuses,
    e.g. 400, so the body is sniffed regardless of status)
  - a persistent HTTP 5xx -- one retry is given first; only a 5xx on the
    retry too counts as "the provider is down"
  - a transport error (connection refused, timeout, ...)
Everything else -- any other HTTP error, or malformed/invalid-shape JSON
content even after the existing retry-with-reminder -- is a content
failure, not a provider failure: it does NOT fall through to the next
provider, it raises immediately so the caller can surface it as an error.
This distinction matters because a content failure is about what the
*chosen* provider replied, not whether it was reachable; silently retrying
a different provider on a "the model won't emit valid JSON" failure would
paper over a prompt/response-contract bug instead of surfacing it.

HTTP client lifecycle mirrors `RefSubService`/`SubsLlmPlugin`'s existing
pattern: an `httpx.AsyncClient` can be injected (caller owns it); otherwise
one is lazily created and owned here, closable via `aclose()`.

This module also hosts the shared LLM identification engine (`Roster`/
`build_episode_roster`, `identify_episode` and its response schema/prompt
construction) used by both LLM expert packages -- not just the HTTP client.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any

import httpx
from pydantic import BaseModel, Field

from impostarr.plugins.base import Candidate, CandidateIdent, ClaimedIdent

logger = logging.getLogger(__name__)

_JSON_REMINDER = "Your previous reply was not valid JSON. Reply with valid JSON only."
_UNAVAILABLE_STATUSES = frozenset({401, 402, 403, 429})


class LlmProvider(BaseModel):
    name: str
    base_url: str
    model: str
    api_key: str = ""


class LlmUnavailable(RuntimeError):
    """The provider looks unavailable/exhausted (auth/quota/429, a
    persistent 5xx, or a transport error) -- `chat_json` falls through to
    the next configured provider on this."""


class LlmContentError(RuntimeError):
    """The chosen provider replied, but its content couldn't be turned
    into usable JSON (any other HTTP error, or invalid JSON/shape even
    after the retry-with-reminder) -- `chat_json` does NOT fall through
    on this; it's a failure of that response, not of provider reachability."""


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

    def numbering(self, ref: str) -> tuple[int, int] | None:
        """Maps a ref to its real `(season, episode)` numbering, for the
        ref-vs-number cross-check -- or `None` if the ref is unknown.
        Bracket-tolerant like `resolve`."""
        entry = self.entries.get(self._strip_brackets(ref))
        return (entry.season, entry.episode) if entry is not None else None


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


NUMBERING_DISAGREEMENT_PENALTY = 0.8
"""Multiplicative confidence penalty applied when a candidate's declared
season/episode/numbering_convention disagrees with the ref's actual
numbering (`Roster.numbering`) -- see `docs/llm-identification.md`
experiment 4: models reliably pick the right episode via the ref and then
emit the wrong number for it, so disagreement is a confusion signal worth
recording and discounting, never a reason to override the ref (the ref
always wins the identity question). This is a placeholder value pending
calibration against real verdict data (`docs/BACKLOG.md` item 1) -- it is
intentionally NOT exposed as operator config; a single module-level
constant keeps it visible to change in one place once calibration data
exists."""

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


class LlmAttempt(BaseModel):
    """One provider that was tried and fell through before `identify_episode`
    got a usable answer -- `provider` is the configured name, `error` the
    stringified `LlmUnavailable` that caused the fallthrough. The provider
    that ultimately answered is NOT included here; it's named by
    `IdentificationResult.model`/the caller's own bookkeeping."""

    provider: str
    error: str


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
    single-ref candidates: a single declared season/episode pair cannot
    describe a multi-episode span, so the cross-check (and its penalty)
    does not apply to multi-ref candidates and `numbering` stays `None` for
    them. `confidence` is post-penalty."""

    episode_ids: list[int] = Field(min_length=1)
    refs: list[str] = Field(min_length=1)
    confidence: float
    numbering: tuple[int, int] | None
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
        "(a single season/episode number cannot describe a multi-ref candidate, so for multi-ref "
        "candidates set season and episode to null). Quote the exact text from the evidence that supports "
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
    `docs/llm-identification.md`), applies `NUMBERING_DISAGREEMENT_PENALTY`
    on ref-vs-declared-number disagreement for single-ref candidates, and
    returns an `IdentificationResult` for `subs-llm`/`transcript-llm`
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

        # The declared-number cross-check only makes sense for single-ref
        # candidates -- a candidate spanning multiple episodes can't be
        # described by one season/episode pair, so multi-ref candidates
        # skip it entirely: no `numbering`, no disagreement flag, no
        # penalty, regardless of what the model declared.
        numbering: tuple[int, int] | None = None
        disagreement = False
        if len(refs) == 1:
            actual_numbering = roster.numbering(refs[0])
            if actual_numbering is not None and declared_season is not None and declared_episode is not None:
                numbering = actual_numbering
                disagreement = (declared_season, declared_episode) != actual_numbering
                if disagreement:
                    confidence *= NUMBERING_DISAGREEMENT_PENALTY

        candidates.append(
            IdentifiedCandidate(
                episode_ids=episode_ids,
                refs=refs,
                confidence=confidence,
                numbering=numbering,
                evidence={
                    "evidence_quotes": list(raw.get("evidence_quotes") or []),
                    "numbering_disagreement": disagreement,
                    "declared_season": declared_season,
                    "declared_episode": declared_episode,
                    "numbering_convention": raw.get("numbering_convention"),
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
    seasons = {roster.numbering(ref)[0] for ref in identified.refs}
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
        season = numbering[0][0]
        episodes = [n[1] for n in numbering]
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
                ident=CandidateIdent(series="claimed", season=season, episodes=episodes),
                numbering="tvdb",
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
                    series="claimed", season=claimed.season, episodes=list(claimed.episodes)
                ),
                numbering="tvdb",
                evidence={
                    "derived": True,
                    "reason": "top LLM candidate did not include the claimed episode",
                    "top_confidence": top_confidence,
                },
            )
        )

    return candidates


def build_episode_candidates(
    llm_season: int,
    llm_episodes: list[int],
    llm_confidence: float,
    claimed_season: int,
    claimed_episodes: list[int],
    llm_evidence: dict[str, Any],
) -> list[Candidate]:
    """Shared claimed/derived candidate-building logic for LLM episode-
    identification plugins (subs-llm, transcript-llm): if the LLM's answer
    already IS the claimed episode, that's the only candidate returned;
    otherwise the LLM's answer becomes one candidate and a second, derived
    candidate represents "the claimed episode, at low confidence"
    (1 - llm_confidence) -- so the claimed ident is always represented."""
    llm_candidate = Candidate(
        confidence=llm_confidence,
        ident=CandidateIdent(series="claimed", season=llm_season, episodes=llm_episodes),
        numbering="tvdb",
        evidence=llm_evidence,
    )
    identified_claimed = llm_season == claimed_season and set(llm_episodes) == set(claimed_episodes)
    if identified_claimed:
        return [llm_candidate]
    claimed_candidate = Candidate(
        confidence=max(0.0, 1.0 - llm_confidence),
        ident=CandidateIdent(series="claimed", season=claimed_season, episodes=list(claimed_episodes)),
        numbering="tvdb",
        evidence={"source": "derived"},
    )
    return [llm_candidate, claimed_candidate]


def episode_json_valid(data: dict[str, Any]) -> bool:
    """Shape validator for the shared `{season, episodes, confidence,
    reasoning}` episode-identification JSON contract, used by both
    subs-llm and transcript-llm as `chat_json`'s `validate` callback --
    lives here (rather than in either plugin package) so both can use it
    without a disallowed cross-plugin import. A syntactically-valid reply
    missing the required keys (or with `episodes` not a list) triggers the
    retry-with-reminder rather than failing outright."""
    return "season" in data and "episodes" in data and isinstance(data["episodes"], list)


def _is_insufficient_quota_body(text: str) -> bool:
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return False
    error = data.get("error") if isinstance(data, dict) else None
    if not isinstance(error, dict):
        return False
    code = str(error.get("code") or error.get("type") or "")
    return "insufficient_quota" in code


class LlmClient:
    def __init__(
        self,
        providers: list[LlmProvider],
        http: httpx.AsyncClient | None = None,
        timeout_s: float = 60,
    ) -> None:
        self.providers = providers
        self.timeout_s = timeout_s
        self._http = http
        self._owns_http = http is None

    async def aclose(self) -> None:
        """Closes the lazily-created owned client, if any. No-op when an
        `httpx.AsyncClient` was injected -- the injector owns that
        lifecycle."""
        if self._owns_http and self._http is not None:
            await self._http.aclose()
            self._http = None

    async def _get_http(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=self.timeout_s)
        return self._http

    async def chat_json(
        self,
        messages: list[dict[str, str]],
        *,
        validate: Callable[[dict[str, Any]], bool] | None = None,
        max_attempts: int = 2,
        response_format: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], str]:
        """Tries each provider in order; returns `(parsed_content, provider_name)`
        from the first one that answers with usable JSON. Raises
        `LlmUnavailable` (all providers exhausted) or `LlmContentError`
        (the chosen provider replied but its content was unusable, even
        after retry) -- see the module docstring for the fallthrough
        contract. Back-compat wrapper over `chat_json_with_provenance` --
        callers that don't need model/attempts provenance keep this
        2-tuple shape."""
        data, _model, provider_name, _attempts = await self.chat_json_with_provenance(
            messages, validate=validate, max_attempts=max_attempts, response_format=response_format
        )
        return data, provider_name

    async def chat_json_with_provenance(
        self,
        messages: list[dict[str, str]],
        *,
        validate: Callable[[dict[str, Any]], bool] | None = None,
        max_attempts: int = 2,
        response_format: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], str, str, list[LlmAttempt]]:
        """Same failover contract as `chat_json`, but returns
        `(parsed_content, model, provider_name, attempts)`: `model` is read
        from the answering provider's response body (never inferred from
        `LlmProvider.model` config -- wrong under failover), and `attempts`
        records every provider that fell through (`LlmUnavailable`) before
        the one that answered."""
        if not self.providers:
            raise LlmUnavailable("no LLM providers configured")

        attempts: list[LlmAttempt] = []
        last_exc: LlmUnavailable | None = None
        for provider in self.providers:
            try:
                data, model = await self._call_provider(
                    provider, messages, validate, max_attempts, response_format
                )
            except LlmUnavailable as exc:
                logger.warning("llm provider %r unavailable, trying next: %s", provider.name, exc)
                attempts.append(LlmAttempt(provider=provider.name, error=str(exc)))
                last_exc = exc
                continue
            return data, model, provider.name, attempts
        assert last_exc is not None
        raise last_exc

    async def _post(
        self,
        client: httpx.AsyncClient,
        url: str,
        headers: dict[str, str],
        provider: LlmProvider,
        convo: list[dict[str, str]],
        response_format: dict[str, Any],
    ) -> httpx.Response:
        try:
            return await client.post(
                url,
                headers=headers,
                json={
                    "model": provider.model,
                    "messages": convo,
                    "response_format": response_format,
                    "temperature": 0,
                },
            )
        except httpx.HTTPError as exc:
            raise LlmUnavailable(f"{provider.name}: transport error: {exc}") from exc

    async def _post_with_5xx_retry(
        self,
        client: httpx.AsyncClient,
        url: str,
        headers: dict[str, str],
        provider: LlmProvider,
        convo: list[dict[str, str]],
        response_format: dict[str, Any],
    ) -> httpx.Response:
        response = await self._post(client, url, headers, provider, convo, response_format)
        if response.status_code >= 500:
            response = await self._post(client, url, headers, provider, convo, response_format)
            if response.status_code >= 500:
                raise LlmUnavailable(f"{provider.name}: persistent HTTP {response.status_code}")
        return response

    async def _call_provider(
        self,
        provider: LlmProvider,
        messages: list[dict[str, str]],
        validate: Callable[[dict[str, Any]], bool] | None,
        max_attempts: int,
        response_format: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], str]:
        client = await self._get_http()
        headers = {"Authorization": f"Bearer {provider.api_key}"} if provider.api_key else {}
        url = f"{provider.base_url.rstrip('/')}/chat/completions"
        convo = list(messages)
        resolved_response_format = response_format or {"type": "json_object"}

        for _attempt in range(max_attempts):
            response = await self._post_with_5xx_retry(
                client, url, headers, provider, convo, resolved_response_format
            )

            if response.status_code in _UNAVAILABLE_STATUSES:
                raise LlmUnavailable(f"{provider.name}: HTTP {response.status_code}")
            if _is_insufficient_quota_body(response.text):
                raise LlmUnavailable(f"{provider.name}: insufficient quota")
            if response.status_code != 200:
                raise LlmContentError(f"{provider.name}: LLM request failed: HTTP {response.status_code}")

            try:
                body = response.json()
                content = body["choices"][0]["message"]["content"]
            except (json.JSONDecodeError, KeyError, IndexError, TypeError) as exc:
                raise LlmContentError(f"{provider.name}: LLM response malformed: {exc}") from exc

            try:
                data = json.loads(content)
            except (json.JSONDecodeError, TypeError):
                data = None

            if isinstance(data, dict) and (validate is None or validate(data)):
                return data, str(body.get("model") or "")

            # Include the model's own invalid reply before the reminder --
            # small models self-correct better when they can see what they
            # just said.
            convo = [
                *convo,
                {"role": "assistant", "content": content},
                {"role": "user", "content": _JSON_REMINDER},
            ]

        raise LlmContentError(f"{provider.name}: LLM did not return valid JSON after retry")
