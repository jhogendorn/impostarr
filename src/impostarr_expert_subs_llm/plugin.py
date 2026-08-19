"""`subs-llm` identifier plugin.

Adapter strategy decision (spec approach 2: adapt tvidentify
https://github.com/ram-nat/tvidentify): a time-boxed `uv add` trial installed
tvidentify cleanly under this project's `requires-python = ">=3.12"` pin
(unlike Task 11's mkv-episode-matcher, which was uninstallable). Its
internals *were* importable — `tvidentify.episode_identifier.identify_episode`
exists as a plain function. Inspection of that function and its
`_identify_episode_openai` helper showed it does not meet this task's
requirements, though:
  - The OpenAI call is hardwired to the `openai` SDK's `OpenAI()` client with
    no `base_url` parameter exposed, so an OpenAI-compatible endpoint (e.g.
    Ollama) cannot be targeted — only the `openai`/`google`/`perplexity`
    providers `identify_episode` hardcodes are reachable.
  - The API key is read only from the `OPENAI_API_KEY`/`GOOGLE_API_KEY`/
    `PERPLEXITY_API_KEY` env vars, not passed as a parameter, so it cannot be
    sourced from this project's per-plugin config.
  - The response schema is `{"season": ..., "episode": ...}` (singular,
    0-100 confidence, no multi-episode support), not this task's
    `{season, episodes, confidence 0..1, reasoning}` contract.
  - Malformed JSON is recovered via a best-effort markdown-fence regex with
    no retry, not the "one retry with a reminder message" behavior required
    here.
  - Its OCR path (`subtitle_handlers.py`) additionally pulls in
    `opencv-python-headless` (46MB) and `pytesseract` for PGS/VobSub frame
    OCR — more than this PoC needs, since image subs are out of scope here
    (see below).

None of the above is reachable without forking the library, which is out of
scope for a PoC adapter. Per the spec's documented fallback, this module
talks to the OpenAI-compatible chat-completions endpoint directly via
`httpx` instead; `tvidentify` is not a dependency, and no `openai` SDK
dependency is introduced either.

Image-sub OCR (PGS `.sup` / VobSub `.sub`) is NOT supported in this PoC:
only the first `.srt` path in `AssetBundle.sub_paths` is used; a bundle with
sub_paths but no `.srt` among them abstains with reason "PGS/VobSub OCR not
supported in PoC". This is a documented limitation, not an oversight.

SRT parsing uses `impostarr.plugins.subtitles.parse_srt` (the same minimal
cue parser shared by the `whisper-subs` bundled plugin; a third-party plugin
package cannot import from a sibling plugin package, so shared parsing logic
lives in `impostarr`'s plugin-facing API instead).

HTTP client lifecycle: mirrors `RefSubService`'s injection pattern — an
`httpx.AsyncClient` can be passed to the constructor (caller owns it, e.g.
Task 14's pipeline sharing one client across plugins); otherwise it's
lazily created and owned by the underlying `LlmClient`, closable via this
plugin's `aclose()`.

Provider failover: the actual HTTP/retry machinery lives in
`impostarr.llm.LlmClient` (shared with `impostarr_expert_transcript_llm`),
imported here rather than reimplemented — an intentional, documented
exception to "importing only from `impostarr.plugins.*`" above: `llm.py`
is shared plugin-facing infrastructure, same category as
`impostarr.plugins.subtitles.parse_srt`, just not nested under the
`plugins` package. `base_url`/`model`/`api_key` remain the single-provider
degenerate case for config back-compat; an explicit `providers` list takes
precedence when set (`SubsLlmConfig.resolved_providers()`). Malformed-JSON
retry (reminder message, appending the model's own invalid reply first so
small models can see what they just said) is `LlmClient`'s job; the
episode-JSON shape validator now lives inside `impostarr.llm.identify_episode`
itself (`_identification_json_valid`), so a syntactically-valid-but-wrong-
shape reply still triggers the retry instead of failing outright.

Identification itself is delegated to `impostarr.llm.identify_episode` (the
whole-series opaque-ref roster + strict schema + ref-authoritative
resolution engine shared with `transcript-llm`): this module's job is only
to build a `Roster` from `ctx.episodes`, feed it subtitle cue text, and map
the returned `IdentifiedCandidate`s onto this plugin's `Candidate` contract
— season/episode numbers for `CandidateIdent` are recovered from the same
`Roster` (`Roster.numbering`), never from the model's declared (and
untrusted) season/episode. A multi-ref candidate whose refs resolve to more
than one season is dropped rather than mapped (`_same_season`): `CandidateIdent`
can only carry one season, so naively taking the first ref's season would
silently misnormalize a genuine cross-season span into a real-but-wrong
episode. When none of the (season-filtered) returned candidates resolves to
the claimed episode, a derived dispute candidate is added at
`clamp01(1 - top_confidence)`, anchored on the highest confidence among
them rather than the first-listed one (rank order is unverified model
self-report) (see `docs/scoring.md` "Evidence integrity" — this is only
done after a successful response; provider failure or `identify_episode`
raising short-circuits before it's ever built). An empty candidate list
(with or without `none_of_these`, including one emptied entirely by the
cross-season drop) has no asserted alternative for a derived dispute to
anchor its confidence on — inventing one would itself be fabrication — so
it maps to `status="abstain"` instead, alongside this plugin's other
abstain reasons.

This package is a standalone, installable plugin — it depends on
`impostarr` (for the `IdentifierPlugin` contract, `parse_srt`, and the
shared `llm` module) but is not part of the `impostarr` package itself,
exemplifying how a third-party identifier plugin is structured: own
package, own `pyproject.toml` entry point, own config model.
"""

from __future__ import annotations

import logging
from pathlib import Path

import httpx
from pydantic import BaseModel, Field

from impostarr.llm import (
    IdentifiedCandidate,
    LlmAttempt,
    LlmClient,
    LlmContentError,
    LlmProvider,
    LlmUnavailable,
    Roster,
    build_episode_roster,
    clamp01,
    identify_episode,
)
from impostarr.plugins.base import (
    AssetBundle,
    Candidate,
    CandidateIdent,
    ClaimedIdent,
    IdentifierPlugin,
    PluginResult,
    SeriesContext,
)
from impostarr.plugins.subtitles import parse_srt

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api.openai.com/v1"
_MAX_ATTEMPTS = 2


class SubsLlmConfig(BaseModel):
    base_url: str = DEFAULT_BASE_URL
    model: str = "gpt-4o-mini"
    api_key: str = ""
    max_cues: int = Field(default=80, ge=1)
    timeout_s: float = Field(default=60, gt=0)
    # Ordered provider failover list; takes precedence over base_url/model/
    # api_key above when set (those remain the single-provider degenerate
    # case for config back-compat).
    providers: list[LlmProvider] | None = None

    def resolved_providers(self) -> list[LlmProvider]:
        if self.providers:
            return self.providers
        return [LlmProvider(name="default", base_url=self.base_url, model=self.model, api_key=self.api_key)]


def _first_srt(sub_paths: list[str]) -> str | None:
    for p in sub_paths:
        if p.lower().endswith(".srt"):
            return p
    return None


def _same_season(identified: IdentifiedCandidate, roster: Roster) -> bool:
    """True unless a multi-ref candidate's refs resolve to more than one
    season. `CandidateIdent` can only represent a single season per
    candidate, so a genuinely cross-season span (reachable now that the
    roster covers the whole series, unlike the old season-scoped prompt)
    would silently misnormalize into a real-but-wrong episode — e.g.
    [S1E10, S2E01] naively collapsed to season=1, episodes=[10, 1] resolves
    to the real S1E01, not the model's intent. Dropped rather than
    fabricated, mirroring `identify_episode`'s own drop-don't-fabricate
    handling of unresolvable refs."""
    seasons = {roster.numbering(ref)[0] for ref in identified.refs}
    return len(seasons) == 1


def _build_candidates(
    identified_candidates: list[IdentifiedCandidate],
    model: str,
    provider: str | None,
    attempts: list[LlmAttempt],
    roster: Roster,
    claimed: ClaimedIdent,
    cue_count: int,
) -> list[Candidate]:
    """Maps a non-empty, already season-filtered list of `IdentifiedCandidate`
    onto this plugin's `Candidate` contract, then appends the derived
    claimed-dispute candidate (see module docstring) if none of them
    resolved to the claimed episode. Season/episode numbers come from
    `roster.numbering` — the same roster `identify_episode` resolved refs
    against — never from the model's declared (untrusted) season/episode.
    The derived dispute anchors on the actual highest confidence among
    `identified_candidates`, not whichever one is listed first — the
    model's ranking is unverified self-report, same reasoning as trusting
    refs over declared numbers."""
    candidates: list[Candidate] = []
    claimed_ids = set(claimed.episode_ids)
    found_claimed = False

    for identified in identified_candidates:
        numbering = [roster.numbering(ref) for ref in identified.refs]
        season = numbering[0][0]
        episodes = [n[1] for n in numbering]
        evidence = {
            **identified.evidence,
            "source": "llm",
            "model": model,
            "provider": provider,
            "attempts": [a.model_dump() for a in attempts],
            "cue_count": cue_count,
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
        top_confidence = max(c.confidence for c in identified_candidates)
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


class SubsLlmPlugin(IdentifierPlugin):
    name = "subs-llm"
    version = "1.0.0"
    config_model = SubsLlmConfig

    def __init__(
        self, config: SubsLlmConfig | None = None, http: httpx.AsyncClient | None = None
    ) -> None:
        config = config or SubsLlmConfig()
        super().__init__(config)
        self._llm = LlmClient(config.resolved_providers(), http=http, timeout_s=config.timeout_s)

    async def aclose(self) -> None:
        """Closes the lazily-created owned client, if any. No-op when an
        `httpx.AsyncClient` was injected — the injector owns that
        lifecycle."""
        await self._llm.aclose()

    async def identify(
        self, claimed: ClaimedIdent, assets: AssetBundle, ctx: SeriesContext
    ) -> PluginResult:
        if not assets.sub_paths:
            return PluginResult(status="abstain", reason="no embedded subtitles")

        srt_path = _first_srt(assets.sub_paths)
        if srt_path is None:
            return PluginResult(status="abstain", reason="PGS/VobSub OCR not supported in PoC")

        if not self.config.providers and not self.config.api_key and self.config.base_url == DEFAULT_BASE_URL:
            return PluginResult(status="abstain", reason="no LLM configured")

        srt_text = Path(srt_path).read_text(encoding="utf-8", errors="replace")
        cues = parse_srt(srt_text)[: self.config.max_cues]
        cue_text = "\n".join(cues)
        series_title = ctx.series.get("title", "the series")

        try:
            # `build_episode_roster` fails loudly (KeyError) on a malformed
            # Sonarr episode dict -- kept inside this try so identify()'s
            # never-raises contract holds even then.
            roster = build_episode_roster(ctx.episodes)
            result = await identify_episode(
                self._llm, roster, series_title, cue_text, max_attempts=_MAX_ATTEMPTS
            )
        except (LlmUnavailable, LlmContentError) as exc:
            logger.warning("subs-llm call failed: %s", exc)
            return PluginResult(status="error", reason=str(exc))
        except Exception as exc:
            # Belt-and-braces, matching whisper-subs: an identifier plugin
            # must never raise out of identify(), so any exception missed by
            # the specific handler above still maps to status="error".
            logger.exception("subs-llm identify failed")
            return PluginResult(status="error", reason=f"subs-llm failed: {exc}")

        usable = [c for c in result.candidates if _same_season(c, roster)]
        if len(usable) != len(result.candidates):
            logger.debug(
                "subs-llm: dropped %d cross-season multi-ref candidate(s)",
                len(result.candidates) - len(usable),
            )

        if not usable:
            # No decision was rendered when the response is completely
            # empty (or every candidate was unusable): a derived dispute
            # needs a real asserted alternative to anchor its confidence on
            # (docs/scoring.md "Evidence integrity"), and there isn't one
            # here -- an arbitrary constant would itself be fabrication, so
            # this abstains instead of guessing at a confidence.
            reason = (
                "LLM: none of these episodes" if result.none_of_these else "LLM returned no candidates"
            )
            return PluginResult(status="abstain", reason=reason)

        try:
            candidates = _build_candidates(
                usable, result.model, result.provider, result.attempts, roster, claimed, len(cues)
            )
        except Exception as exc:
            logger.exception("subs-llm returned an unusable response")
            return PluginResult(status="error", reason=f"malformed LLM response: {exc}")

        return PluginResult(status="ok", candidates=candidates)
