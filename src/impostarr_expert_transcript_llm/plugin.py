"""`transcript-llm` identifier plugin.

Sibling of `impostarr_expert_subs_llm`: same shared LLM identification
engine (`impostarr.llm.identify_episode` -- whole-series opaque-ref roster,
strict schema, ref-authoritative resolution -- plus the hoisted candidate-
assembly helpers `filter_usable_candidates`/`build_identified_candidates`)
-- but the evidence fed to the model is the job's *whisper transcript*
(`AssetBundle.transcript`) instead of embedded subtitles, so it also works
for files with no burned-in/embedded subs, as long as whisper
transcription ran.

ASR-tuned evidence text: a whisper transcript is machine-generated and
noisier than an authored subtitle track (misheard words, run-on segments,
no speaker labels), so the evidence text handed to `identify_episode` opens
with an explicit disclaimer ("this is an automatic speech recognition
transcript; expect errors") ahead of the transcript itself, so the model
doesn't over-trust exact wording the way it reasonably would for real
subtitles.

Evidence selection: the whole transcript is sent when it has at most
`max_segments` segments (default 400, so a normal episode goes whole); over
that, `impostarr.llm.sample_blocks` takes 4 evenly spaced contiguous blocks
with a gap marker between them. The earlier head-only cut (first 100
segments) was measured to keep just the cold open and theme song every
episode shares, not the episode-identifying content. `segment_count` is the
number of segments actually sent (this plugin's `extra_evidence` for
`build_identified_candidates`; subs-llm's equivalent is `cue_count`),
`segment_total` the number available.

Abstains when there's no transcript, or fewer than `min_segments` (default
20) segments -- mirrors whisper-subs' own `min_lines` guard and subs-llm's
"no embedded subtitles" guard, since a very short transcript is weak
identification evidence regardless of technique. These two abstain paths
are transcript-specific and have no subs-llm equivalent.

This package is a standalone, installable plugin -- it depends on
`impostarr` (for the `IdentifierPlugin` contract and the shared `llm`
module) but is not part of the `impostarr` package itself, and does not
import from `impostarr_expert_subs_llm` (or any other plugin package):
shared logic lives in `impostarr.llm`, not by reaching across plugins.
"""

from __future__ import annotations

import logging
from typing import Any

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

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api.openai.com/v1"
_MAX_ATTEMPTS = 2
_ASR_DISCLAIMER = (
    "This is an automatic speech recognition transcript; expect errors -- misheard "
    "words, run-on or truncated sentences, and no speaker labels. Weigh the overall "
    "content and events described over exact wording."
)


class TranscriptLlmConfig(BaseModel):
    base_url: str = DEFAULT_BASE_URL
    model: str = "gpt-4o-mini"
    api_key: str = ""
    # Budget: most segments sent. Over it, 4 evenly spaced blocks (never the head).
    max_segments: int = Field(default=400, ge=4)
    min_segments: int = Field(default=20, ge=1)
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


class TranscriptLlmPlugin(IdentifierPlugin):
    name = "transcript-llm"
    version = "3.2.0"
    contract_version = 2
    config_model = TranscriptLlmConfig

    def __init__(
        self, config: TranscriptLlmConfig | None = None, http: httpx.AsyncClient | None = None
    ) -> None:
        config = config or TranscriptLlmConfig()
        super().__init__(config)
        self._llm = LlmClient(config.resolved_providers(), http=http, timeout_s=config.timeout_s)

    async def aclose(self) -> None:
        """Closes the lazily-created owned client, if any. No-op when an
        `httpx.AsyncClient` was injected -- the injector owns that
        lifecycle."""
        await self._llm.aclose()

    async def identify(
        self, claimed: ClaimedIdent, assets: AssetBundle, ctx: SeriesContext
    ) -> PluginResult:
        transcript = assets.transcript
        if not transcript:
            return PluginResult(status="abstain", reason="no transcript")

        segments: list[dict[str, Any]] = transcript.get("segments") or []
        if len(segments) < self.config.min_segments:
            return PluginResult(status="abstain", reason="transcript too short")

        if not self.config.providers and not self.config.api_key and self.config.base_url == DEFAULT_BASE_URL:
            return PluginResult(status="abstain", reason="no LLM configured")

        texts = [seg.get("text", "").strip() for seg in segments]
        blocks = sample_blocks(texts, self.config.max_segments)
        transcript_text = render_blocks(blocks)
        evidence_text = f"{_ASR_DISCLAIMER}\n\n{transcript_text}"
        series_title = ctx.series.get("title", "the series")

        try:
            # `build_episode_roster` fails loudly (KeyError) on a malformed
            # maparr episode document -- kept inside this try so identify()'s
            # never-raises contract holds even then.
            roster = build_episode_roster(ctx.episodes)
            result = await identify_episode(
                self._llm, roster, series_title, evidence_text, max_attempts=_MAX_ATTEMPTS
            )
        except (LlmUnavailable, LlmContentError) as exc:
            logger.warning("transcript-llm call failed: %s", exc)
            return PluginResult(status="error", reason=str(exc))
        except Exception as exc:
            # Belt-and-braces, matching subs-llm/whisper-subs: an identifier
            # plugin must never raise out of identify().
            logger.exception("transcript-llm identify failed")
            return PluginResult(status="error", reason=f"transcript-llm failed: {exc}")

        usable, abstain_reason = filter_usable_candidates(result)
        if abstain_reason is not None:
            # No decision was rendered when the response is completely
            # empty (or every candidate was unusable): a derived dispute
            # needs a real asserted alternative to anchor its confidence on
            # (docs/scoring.md "Evidence integrity"), and there isn't one
            # here -- an arbitrary constant would itself be fabrication, so
            # this abstains instead of guessing at a confidence.
            return PluginResult(status="abstain", reason=abstain_reason)

        usable = verify_quotes(usable, transcript_text, self.config.unverified_quote_discount)
        try:
            candidates = build_identified_candidates(
                result, usable, claimed, {"segment_count": sum(len(b) for b in blocks), "segment_total": len(segments)}
            )
        except Exception as exc:
            logger.exception("transcript-llm returned an unusable response")
            return PluginResult(status="error", reason=f"malformed LLM response: {exc}")

        return PluginResult(status="ok", candidates=candidates)
