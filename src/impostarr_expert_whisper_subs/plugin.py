"""`whisper-subs` identifier plugin.

Compares the job's whisper transcript against reference subtitles for
episodes near the claimed episode, scoring how well the transcript's
content matches each candidate episode's reference SRT.

Candidate window: the `_MAX_CANDIDATES` episodes nearest the claimed ones
**by index in `ctx.episodes`** -- the show's own aired order, specials
included, as maparr returned it. Contract v2 removed season/episode numbers
from this plugin entirely (`impostarr.plugins.base`), and index distance is
the honest replacement: it needs no numbering system to be picked, it
crosses a season boundary naturally (the episodes either side of a season
premiere are its neighbours, which "same season, nearest episode number"
never admitted), and it degrades sensibly for a show whose lane numbers
nothing. Claimed episodes sort first, so they are never squeezed out of
the window.

Wide pass: when the claimed episode was measured but nothing in that first
window reaches `match_at` (a mislabel whose true episode is further away),
the plugin compares the rest of the `wide_window` nearest episodes too, so
the true episode can be found by measurement rather than left to the LLM
experts' opinions. It fetches with `spend_quota=False` (cache and keyless
providers only), so a mislabel never burns the OpenSubtitles daily quota
that claimed-episode lookups depend on. A correct claim matches in the
first window and never pays for it. 3.0.0 -> 3.1.0 invalidates cached
results computed without the wide pass.

Adapter strategy decision (spec approach 2 called for importing
`mkv-episode-matcher`'s subtitle-matching internals): the library could not
be trial-installed under this project's pinned `requires-python = ">=3.12"`.
`uv add mkv-episode-matcher --frozen` fails during resolution/build because
`mkv-episode-matcher` -> `librosa` -> `numba==0.53.1` -> `llvmlite==0.36.0`,
and llvmlite 0.36.0's setup.py hard-guards `RuntimeError: Cannot install on
Python version 3.12.13; only versions >=3.6,<3.10 are supported`. Its
internals were therefore never reachable to evaluate as an importable
library, let alone as functions usable outside its CLI. Per the spec's
documented fallback, this module implements the comparison natively with
`rapidfuzz` (pinned) instead; `mkv-episode-matcher` is not a dependency.

Comparison formula (`_match_ratio`): reference SRT lines and transcript
segment texts are each stripped of subtitle markup (HTML-style tags like
`<i>...</i>`, ASS override blocks like `{\an8}`), lowercased, and stripped
of punctuation/extra whitespace — markup removal runs first so tag
delimiters (`<`, `>`, `{`, `}`) never fuse with adjacent words once
punctuation is stripped (e.g. `<i>Hello</i>` must not become "ihelloi").
Two signals are blended 50/50:
  - `full_ratio` — `rapidfuzz.fuzz.token_set_ratio` over the two blobs of
    joined, normalized text (0..100, scaled to 0..1). Rewards overall
    content overlap even when transcript/subtitle line segmentation differs.
  - `hit_rate` — fraction of normalized reference lines that have at least
    one transcript segment scoring >=70 token_set_ratio against them.
    Rewards a high proportion of individually corroborated lines and
    dampens a false-positive driven by one long shared phrase.
  `ratio = 0.5 * full_ratio + 0.5 * hit_rate`.

Evidence schema (one candidate per compared episode, so every field below is
already "per-compared-episode"): `source` names the evidence family
(`"subtitle-similarity"`), parity with the rebuilt LLM experts' `evidence
["source"] == "llm"` -- a human (or a future correlation-discounting judge,
`docs/BACKLOG.md` item 3) can tell which technique produced a candidate
without inspecting the plugin name. `match_ratio` is the blended score used
as `confidence`'s input; `full_ratio` and `hit_rate` are its two components,
exposed separately (not just folded into the blend) so a low score's cause
is auditable -- "no overall content overlap" (`full_ratio` low) reads
differently from "one long shared phrase carried the blend but few
individual lines corroborated" (`hit_rate` low). `compared_lines` is the
reference-line count both signals were computed over. `refsub_path`/
`refsub_language` name the actual reference subtitle compared -- which
episode, language, and file -- not just its score. `thin_refsub_discount`
is the factor described next. None of these are `evidence_quotes`: whisper-
subs' evidence is a numeric comparison, not a text excerpt, and reusing that
LLM-plugin field name for a different concept would mislead the inspect
panel's reasoning tooltip (which specifically falls back to
`evidence_quotes` when no `evidence.reasoning` string is present).

Thin-reference discount: a reference SRT with very few compared lines can
spuriously score high (e.g. a 2-line SRT that happens to match well isn't
strong evidence). `WhisperSubsConfig.min_compared` (default 10) sets the
line count below which confidence is discounted proportionally:
`discount = min(1.0, compared_lines / min_compared)`,
`confidence = ratio * discount`. The discount factor is recorded in
evidence as `thin_refsub_discount`.

Reference subtitle fetches for the candidate window are issued concurrently
via `asyncio.gather` — `RefSubService` is designed for concurrent use (its
quota reservation guards concurrent `get()` calls with an internal lock).
Each fetch passes the candidate episode's title and the full series title
roster so `RefSubService` can title-verify search results (subtitle
providers bucket uploads by uploader-*claimed* numbering, which disagrees
with TVDB on numbering-confused shows — the American Dad S05 benchmark
found the entire cached season was wrong-episode subtitles; see
`impostarr.refsubs`' module docstring). An unverifiable reference now
yields no refsub at all rather than a wrong-episode comparison, which
lands in the abstain paths below. The 1.0.0 -> 1.1.0 version bump exists
to invalidate cached `status="ok"` results computed against that
unverified refsub generation (plugin version is part of the executor's
expert fingerprint); 2.0.0 -> 3.0.0 does the same for every result
computed under contract v1, whose stored candidates carry season/episode
numbers this plugin no longer emits.
Results are zipped back against the window list in its original,
distance-sorted order, so candidate ordering stays deterministic regardless
of fetch completion order.

Evidence integrity — claimed episode's reference subtitle unavailable:
production data (job 14, American Dad S05E07) showed this plugin comparing
several *other* episodes in the window successfully while the claimed
episode's own reference subtitle fetch failed/was uncached, and previously
still emitting a `confidence=0.0` candidate for the claimed episode with
`evidence={"note": "no reference subs for claimed"}`. That candidate reads
downstream as "certain non-match" when what actually happened is "not
measured" — the plugin never compared the claimed episode's content to
anything, so it has no basis for scoring it low. This poisoned aggregate
scoring (a fabricated 0.0 dragging `s_claimed` toward quarantine) even when
every other identifier plugin agreed on a high-confidence match. Manufacturing
a number for a condition that was never measured is worse than abstaining:
a 0.0 is indistinguishable, to the scorer, from a real comparison that found
no similarity at all. This plugin therefore treats "claimed episode refsub
unavailable" as `status="abstain"` (reason: "no reference subtitles for the
claimed episode") rather than emitting any candidates — even when other
episodes in the window *were* successfully compared — because without a
claimed-episode comparison, those other episodes' scores are unanchored:
they can't be read as "better" or "worse" than a claim that was never
evaluated, so the whole result is uninterpretable for routing. This is
distinct from the claimed episode's refsub being available but scoring
genuinely low (e.g. empty/garbage reference content, or the "formulaic
dialogue" baseline where several episodes cluster in a narrow band) — that
IS a real measurement and is reported as-is, not suppressed.

Plugin config wiring: at court-execution time, the court executor
(`impostarr.dag.executor`) builds a fresh instance per node, validating that
node's effective config (its court-document `config:`, overlaid by
`Settings.experts["whisper-subs"]` -- see `dag.loader.load_court`'s "Config
merge rule") into `WhisperSubsConfig` and passing it to the constructor as
`config`, per the `IdentifierPlugin` base class's `__init__(self,
config=None)` convention (stored on `self.config`). This plugin overrides
`__init__` only to default `self.config` to `WhisperSubsConfig()` when no
config is supplied (e.g. direct instantiation in tests), rather than
leaving it `None`.

This package is a standalone, installable plugin — it depends on
`impostarr` (for the `IdentifierPlugin` contract and `parse_srt`) but is not
part of the `impostarr` package itself, exemplifying how a third-party
identifier plugin is structured: own package, own `pyproject.toml` entry
point, own config model, importing only from `impostarr.plugins.*`.
"""

from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field
from rapidfuzz import fuzz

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

_MAX_CANDIDATES = 10
_LINE_HIT_THRESHOLD = 70.0
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_ASS_OVERRIDE_RE = re.compile(r"\{[^}]*\}")
_PUNCT_RE = re.compile(r"[^\w\s]")
_WS_RE = re.compile(r"\s+")
# Reference subtitle filenames are language-scoped (RefSubService,
# `SxxEyy.<lang>.srt`); the legacy unsuffixed manual-dir name has no
# language tag and yields no match here.
_REFSUB_LANGUAGE_RE = re.compile(r"S\d+E\d+\.([A-Za-z]{2,3})\.srt$")


def _refsub_language(path: str) -> str | None:
    """Best-effort language extraction from a reference-subtitle path's
    filename, for recording which language was actually compared
    (evidence["refsub_language"]) -- the language actually served may
    differ from the one requested (fallback chain, or a legacy unsuffixed
    manual-dir file)."""
    match = _REFSUB_LANGUAGE_RE.search(Path(path).name)
    return match.group(1) if match else None


class WhisperSubsConfig(BaseModel):
    min_lines: int = Field(default=20, ge=1)
    min_compared: int = Field(default=10, ge=1)
    match_at: float = Field(
        default=0.8,
        description=(
            "A comparison at or above this is a match. When nothing in the first "
            "window reaches it, the wide pass compares up to wide_window episodes."
        ),
    )
    wide_window: int = Field(
        default=60,
        ge=0,
        description=(
            "Episodes nearest the claim (by aired order) compared when the first "
            "window has no match; 0 disables. 60 covers the claim's whole season "
            "and its neighbours for seasons up to 30 episodes."
        ),
    )


def _normalize(text: str) -> str:
    # Markup stripped first: removing punctuation before markup would fuse
    # tag delimiters into adjacent words (e.g. "<i>Hello</i>" -> "ihelloi").
    text = _HTML_TAG_RE.sub("", text)
    text = _ASS_OVERRIDE_RE.sub("", text)
    text = text.lower()
    text = _PUNCT_RE.sub("", text)
    text = _WS_RE.sub(" ", text).strip()
    return text


def _match_ratio(
    transcript_segments: list[dict[str, Any]], srt_lines: list[str]
) -> tuple[float, int, float, float]:
    """Compare transcript segments against reference SRT lines. Returns
    (ratio in 0..1, number of compared reference lines, full_ratio, hit_rate)
    -- the last two are the blended ratio's own components, returned
    alongside it (not just folded away) so callers can put the full-text vs
    per-line signals in evidence separately. Formula documented in the
    module docstring."""
    transcript_lines = [_normalize(seg.get("text", "")) for seg in transcript_segments]
    transcript_lines = [line for line in transcript_lines if line]
    norm_srt = [_normalize(line) for line in srt_lines]
    norm_srt = [line for line in norm_srt if line]

    if not transcript_lines or not norm_srt:
        return 0.0, len(norm_srt), 0.0, 0.0

    full_ratio = fuzz.token_set_ratio(" ".join(transcript_lines), " ".join(norm_srt)) / 100.0

    hits = sum(
        1
        for line in norm_srt
        if any(fuzz.token_set_ratio(line, seg) >= _LINE_HIT_THRESHOLD for seg in transcript_lines)
    )
    hit_rate = hits / len(norm_srt)

    return 0.5 * full_ratio + 0.5 * hit_rate, len(norm_srt), full_ratio, hit_rate


def _candidate_window(
    episodes: list[dict[str, Any]], claimed_ids: list[int], limit: int
) -> list[dict[str, Any]]:
    """The `limit` episodes nearest the claimed ones by index in
    `episodes`, claimed episodes first. Ties (an episode equidistant from
    the claim on either side) resolve by index, so the window is
    deterministic. An episode id not present in `episodes` simply
    contributes no anchor; with no anchors at all the window is the first
    `limit` episodes, which is the same "compare something rather than
    nothing" posture the old season-scoped window took."""
    wanted = set(claimed_ids)
    anchors = [i for i, doc in enumerate(episodes) if doc.get("id") in wanted]
    if not anchors:
        # maparr resolved the claim to these ids but its own listing for
        # this show doesn't contain them -- the two answers disagree, and
        # that is worth saying out loud rather than quietly comparing the
        # first few episodes.
        logger.warning(
            "claimed episode(s) %s are not in this show's episode listing; "
            "comparing the first %d episodes instead",
            sorted(wanted), limit,
        )
        return episodes[:limit]

    def distance(indexed_doc: tuple[int, dict[str, Any]]) -> tuple[int, int]:
        index = indexed_doc[0]
        return min(abs(index - anchor) for anchor in anchors), index

    ranked = sorted(enumerate(episodes), key=distance)
    return [doc for _, doc in ranked[:limit]]


class WhisperSubsPlugin(IdentifierPlugin):
    name = "whisper-subs"
    version = "3.1.0"
    contract_version = 2
    config_model = WhisperSubsConfig

    def __init__(self, config: WhisperSubsConfig | None = None) -> None:
        super().__init__(config or WhisperSubsConfig())

    async def identify(
        self, claimed: ClaimedIdent, assets: AssetBundle, ctx: SeriesContext
    ) -> PluginResult:
        transcript = assets.transcript
        if not transcript:
            return PluginResult(status="abstain", reason="no transcript")

        segments: list[dict[str, Any]] = transcript.get("segments") or []
        if len(segments) < self.config.min_lines:
            return PluginResult(status="abstain", reason="transcript too short")

        window = _candidate_window(ctx.episodes, claimed.episode_ids, _MAX_CANDIDATES)

        # ISO 639-1 code the transcriber detected, or None (blank/missing)
        # to fall through to RefSubService's configured language order —
        # comparing e.g. a Japanese-audio transcript against Japanese subs
        # first rather than always assuming English.
        transcript_language = transcript.get("language") or None
        all_titles = [e.get("title") for e in ctx.episodes if e.get("title")]
        claimed_ids = set(claimed.episode_ids)

        async def compare(episodes: list[dict[str, Any]], spend_quota: bool) -> list[Candidate]:
            # Fetched concurrently — RefSubService's quota reservation is
            # lock-guarded for exactly this. gather() preserves per-input
            # result order, so zipping back against the window (already
            # distance-sorted) keeps candidate ordering deterministic.
            srt_paths = await asyncio.gather(
                *(
                    ctx.refsubs.get(
                        ep["id"],
                        language=transcript_language,
                        episode_title=ep.get("title"),
                        series_episode_titles=all_titles,
                        spend_quota=spend_quota,
                    )
                    for ep in episodes
                )
            )
            measured = [(ep, p) for ep, p in zip(episodes, srt_paths, strict=True) if p]
            # Off the event loop: a wide pass is tens of CPU-bound comparisons.
            return await asyncio.to_thread(
                lambda: [self._candidate(ep, srt_path, segments) for ep, srt_path in measured]
            )

        try:
            candidates = await compare(window, spend_quota=True)
            claimed_covered = any(c.ident.episode_ids[0] in claimed_ids for c in candidates)
            if (
                claimed_covered
                and self.config.wide_window > len(window)
                and all(c.confidence < self.config.match_at for c in candidates)
            ):
                # No match near the claim: look further, by measurement, but
                # never spend the reference provider's daily quota on it.
                seen = {ep["id"] for ep in window}
                wide = _candidate_window(
                    ctx.episodes, claimed.episode_ids, self.config.wide_window
                )
                candidates += await compare(
                    [ep for ep in wide if ep["id"] not in seen], spend_quota=False
                )
        except Exception as exc:
            logger.exception("whisper-subs comparison failed")
            return PluginResult(status="error", reason=f"comparison failed: {exc}")

        if not candidates:
            return PluginResult(status="abstain", reason="no reference subtitles")

        if not claimed_covered:
            # Other episodes were measured, but the claimed episode's own
            # refsub was not -- do not manufacture a 0.0 for it (see module
            # docstring, "Evidence integrity"). Without a claimed-episode
            # comparison the other candidates are unanchored, so the whole
            # result abstains rather than reporting a partial candidate set.
            return PluginResult(
                status="abstain", reason="no reference subtitles for the claimed episode"
            )

        candidates.sort(key=lambda c: c.confidence, reverse=True)
        return PluginResult(status="ok", candidates=candidates)

    def _candidate(
        self, ep: dict[str, Any], srt_path: Path, segments: list[dict[str, Any]]
    ) -> Candidate:
        srt_text = Path(srt_path).read_text(encoding="utf-8", errors="replace")
        ratio, compared, full_ratio, hit_rate = _match_ratio(segments, parse_srt(srt_text))
        discount = min(1.0, compared / self.config.min_compared)
        return Candidate(
            confidence=ratio * discount,
            ident=CandidateIdent(series="claimed", episode_ids=[ep["id"]]),
            evidence={
                "source": "subtitle-similarity",
                "match_ratio": ratio,
                "full_ratio": full_ratio,
                "hit_rate": hit_rate,
                "compared_lines": compared,
                "refsub_path": str(srt_path),
                "refsub_language": _refsub_language(str(srt_path)),
                "thin_refsub_discount": discount,
            },
        )
