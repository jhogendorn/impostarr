"""`claim-verifier` identifier plugin.

A decision-model expert: one `state` (the transcript) plus one typed `noul`
question per candidate episode goes in, one probability per question comes
out ("is this the dialogue of the episode this synopsis describes?"). The
model is non-generative, so there is no prompt to drift and no JSON to
repair. The wire format is System One-compatible; it needs an endpoint that
speaks it and abstains without one.

A confirmation is weaker evidence than a refutation: a generic synopsis can
score high against another episode's dialogue, while a clear no is reliable.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx
from pydantic import BaseModel, Field

from impostarr.plugins.base import (
    AssetBundle,
    Candidate,
    CandidateIdent,
    ClaimedIdent,
    IdentifierPlugin,
    PluginResult,
    SeriesContext,
)

logger = logging.getLogger(__name__)

# Measured wording (spike on labelled American Dad files); do not paraphrase.
INSTR = (
    'Is `transcript` the spoken dialogue of the TV episode described here? '
    'Episode title: "{title}". Episode synopsis: {overview}'
)
CRIT = {
    "true": "The dialogue shows the events, characters or situations that the synopsis describes.",
    "false": (
        "The dialogue shows a different story: the events the synopsis describes "
        "do not happen in it."
    ),
}


class ClaimVerifierConfig(BaseModel):
    base_url: str = ""  # full endpoint URL; empty means not configured
    model: str = "clef-flash"
    max_chars: int = Field(default=3000, ge=300)
    neighbours: int = Field(default=1, ge=0)
    min_segments: int = Field(default=20, ge=1)
    # The local model takes tens of seconds per question on a CPU.
    timeout_s: float = Field(default=600, gt=0)


def sample_transcript(text: str, max_chars: int) -> str:
    """Whole text when it fits, else three `max_chars // 3` slices from 15%,
    45% and 75%. The head is the cold open and theme song every episode shares."""
    if len(text) <= max_chars:
        return text
    size = max_chars // 3
    return " ... ".join(text[int(len(text) * q) :][:size] for q in (0.15, 0.45, 0.75))


def _overview(doc: dict[str, Any]) -> str:
    return (doc.get("synopsis") or "").strip()


def _question(doc: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "noul",
        "instructions": INSTR.format(title=doc.get("title") or "", overview=_overview(doc)),
        "criteria": CRIT,
    }


class ClaimVerifierPlugin(IdentifierPlugin):
    name = "claim-verifier"
    version = "1.0.0"
    contract_version = 2
    config_model = ClaimVerifierConfig

    def __init__(
        self, config: ClaimVerifierConfig | None = None, http: httpx.AsyncClient | None = None
    ) -> None:
        config = config or ClaimVerifierConfig()
        super().__init__(config)
        self._owns_http = http is None
        # timeout_s is for the model's thinking; a host that is down or asleep fails in seconds.
        self._http = http or httpx.AsyncClient(
            timeout=httpx.Timeout(config.timeout_s, connect=10.0)
        )

    async def aclose(self) -> None:
        """Closes the owned client; an injected one is left to its owner."""
        if self._owns_http:
            await self._http.aclose()

    def _candidate_docs(
        self, claimed_id: int, ctx: SeriesContext
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        """The claimed document (or None) and the docs to ask about, claim first."""
        docs = ctx.episodes
        idx = next((i for i, d in enumerate(docs) if d.get("id") == claimed_id), None)
        if idx is None or not _overview(docs[idx]):
            return None, []
        claimed_doc = docs[idx]
        n = self.config.neighbours
        near = docs[max(0, idx - n) : idx] + docs[idx + 1 : idx + 1 + n]
        asked = [claimed_doc] + [
            d
            for d in near
            if d.get("season") == claimed_doc.get("season") and _overview(d) and "id" in d
        ]
        return claimed_doc, asked

    async def identify(
        self, claimed: ClaimedIdent, assets: AssetBundle, ctx: SeriesContext
    ) -> PluginResult:
        try:
            return await self._identify(claimed, assets, ctx)
        except Exception as exc:
            # Belt-and-braces: an identifier plugin must never raise out of identify().
            logger.exception("claim-verifier identify failed")
            return PluginResult(status="error", reason=f"claim-verifier failed: {exc}")

    async def _identify(
        self, claimed: ClaimedIdent, assets: AssetBundle, ctx: SeriesContext
    ) -> PluginResult:
        if not self.config.base_url:
            return PluginResult(status="abstain", reason="no decision model configured")
        if not assets.transcript:
            return PluginResult(status="abstain", reason="no transcript")
        segments: list[dict[str, Any]] = assets.transcript.get("segments") or []
        if len(segments) < self.config.min_segments:
            return PluginResult(status="abstain", reason="transcript too short")
        # shortcut: the transcript covers only the first 15 minutes, so the second half of a
        # double episode cannot be measured; upgrade when transcripts span the whole file.
        if len(claimed.episode_ids) != 1:
            return PluginResult(status="abstain", reason="claim names more than one episode")
        claimed_id = claimed.episode_ids[0]
        claimed_doc, asked = self._candidate_docs(claimed_id, ctx)
        if claimed_doc is None:
            return PluginResult(
                status="abstain", reason="claimed episode has no overview in the series data"
            )

        text = sample_transcript(
            "\n".join((seg.get("text") or "").strip() for seg in segments), self.config.max_chars
        )
        body = {
            "model": self.config.model,
            "state": {"transcript": text},
            "questions": {f"e{d['id']}": _question(d) for d in asked},
        }
        try:
            resp = await self._http.post(self.config.base_url, json=body)
            resp.raise_for_status()
            payload = resp.json()
            answers = payload["answers"]
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            logger.warning("claim-verifier request failed: %s", exc)
            return PluginResult(status="error", reason=f"decision model request failed: {exc!r}")

        model = payload.get("model") or self.config.model
        candidates = []
        for doc in asked:
            try:
                p = min(1.0, max(0.0, float(answers[f"e{doc['id']}"]["noul"])))
            except (KeyError, TypeError, ValueError):
                if doc is claimed_doc:
                    return PluginResult(
                        status="error", reason="decision model gave no answer for the claim"
                    )
                continue
            candidates.append(
                Candidate(
                    confidence=p,
                    ident=CandidateIdent(series="claimed", episode_ids=[doc["id"]]),
                    evidence={"p_yes": p, "chars_sent": len(text), "model": model},
                )
            )
        return PluginResult(status="ok", candidates=candidates)
