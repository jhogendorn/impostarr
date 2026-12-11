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

Evidence selection: the whole subtitle file is sent when it has at most
`max_cues` cues (default 600, so a normal episode goes whole); over that,
`impostarr.llm.sample_blocks` takes 4 evenly spaced contiguous blocks with
a gap marker between them. The earlier head-only cut (first 80 cues) was
measured to keep just the cold open and theme song every episode shares,
not the episode-identifying content. `cue_count` is the number of cues
actually sent, `cue_total` the number available.

Identification itself is delegated to `impostarr.llm.identify_episode` (the
whole-series opaque-ref roster + strict schema + ref-authoritative
resolution engine shared with `transcript-llm`): this module's job is only
to build a `Roster` from `ctx.episodes` (maparr episode documents) and feed
it subtitle cue text. Candidate assembly — the usable/abstain-reason
decision (`impostarr.llm.filter_usable_candidates`) and mapping the
returned `IdentifiedCandidate`s onto this plugin's `Candidate` contract
including the derived claimed-dispute candidate
(`impostarr.llm.build_identified_candidates`) — is also shared with
`transcript-llm` rather than duplicated here; see those functions'
docstrings for the derived-dispute rationale in full. An empty
usable-candidate list (with or without `none_of_these`) has no asserted
alternative for a derived dispute to anchor its confidence on — inventing
one would itself be fabrication — so it maps to `status="abstain"`
instead, alongside this plugin's other abstain reasons.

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
    LlmClient,
    LlmContentError,
    LlmProvider,
    LlmUnavailable,
    build_episode_roster,
    build_identified_candidates,
    filter_usable_candidates,
    identify_episode,
    render_blocks,
    sample_blocks,
    verify_quotes,
)
from impostarr.plugins.base import (
    AssetBundle,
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
    # Budget: most cues sent. Over it, 4 evenly spaced blocks (never the head).
    max_cues: int = Field(default=600, ge=4)
    timeout_s: float = Field(default=60, gt=0)
    # Confidence multiplier for a candidate whose evidence quotes mostly do not
    # occur in the text sent. Off (1.0) by default: measured, it halved right
    # and wrong answers alike. The failed quotes are recorded either way.
    unverified_quote_discount: float = Field(default=1.0, ge=0, le=1)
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


class SubsLlmPlugin(IdentifierPlugin):
    name = "subs-llm"
    version = "3.2.0"
    contract_version = 2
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
        all_cues = parse_srt(srt_text)
        blocks = sample_blocks(all_cues, self.config.max_cues)
        cue_text = render_blocks(blocks)
        cue_count = sum(len(b) for b in blocks)
        series_title = ctx.series.get("title", "the series")

        try:
            # `build_episode_roster` fails loudly (KeyError) on a malformed
            # maparr episode document -- kept inside this try so identify()'s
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

        usable, abstain_reason = filter_usable_candidates(result)
        if abstain_reason is not None:
            # No decision was rendered when the response is completely
            # empty (or every candidate was unusable): a derived dispute
            # needs a real asserted alternative to anchor its confidence on
            # (docs/scoring.md "Evidence integrity"), and there isn't one
            # here -- an arbitrary constant would itself be fabrication, so
            # this abstains instead of guessing at a confidence.
            return PluginResult(status="abstain", reason=abstain_reason)

        usable = verify_quotes(usable, cue_text, self.config.unverified_quote_discount)
        try:
            candidates = build_identified_candidates(
                result, usable, claimed, {"cue_count": cue_count, "cue_total": len(all_cues)}
            )
        except Exception as exc:
            logger.exception("subs-llm returned an unusable response")
            return PluginResult(status="error", reason=f"malformed LLM response: {exc}")

        return PluginResult(status="ok", candidates=candidates)
