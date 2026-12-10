"""Identifier plugin contract: pydantic models + abstract base class.

Mirrors the spec's "Plugin contract" section exactly. A plugin receives
`(claimed, assets, ctx)` and returns a `PluginResult`.

This module covers the "expert" plugin kind (leaf nodes) only. The second
kind, "judge" (interior nodes weighing child handles into a `NodeReport`),
lives in the sibling module `plugins/judge.py` — one module per taxonomy
kind, matching the spec's package layout; see `impostarr.candidates` for the
import-graph rationale.

Claimed-ident validation note: `PluginResult`'s `ok` validator only checks
that *some* candidate has `ident.series == "claimed"` — i.e. references the
claimed series at all. It cannot check that candidate's episode ids match
the actual claimed ones, because the contract models (this module) have no
access to the `ClaimedIdent` the plugin was called with; that stronger
check ("is there a candidate for the *exact* claimed episode") is a
caller-side concern, not a model validator.

Numbering (contract v2): experts no longer emit season/episode numbers at
all. An episode is a **maparr episode id** — maparr owns the mapping
between numbering systems (see `impostarr.maparr` and
`docs/specs/2026-09-03-maparr-design.md`), so a candidate names episodes by
id and nothing in core has to convert a `(season, episode, source)` triple
into anything. `SeriesContext.episodes` carries maparr episode *documents*;
an expert that wants a number reads it off `doc["alt"]["<system>"]` itself,
where it is unambiguously that system's number. Which is why the executor
no longer normalizes: a candidate's key is derived from its ident alone
(`candidates.candidate_key_from_ident`).

`CONTRACT_VERSION` pins that shape. `IdentifierPlugin.contract_version`
defaults to `1` so a plugin written against the pre-maparr contract is
*detected* rather than silently fed documents it will misread;
`plugins/loader.py` refuses to load any expert that doesn't declare the
current version.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

# The expert contract's version. Bumped whenever the shapes below change in
# a way an existing expert cannot survive; `plugins/loader.py` refuses any
# expert declaring a different one. v2 = maparr ids replace season/episode
# numbers throughout.
CONTRACT_VERSION = 2


class ExternalIds(BaseModel):
    """Cross-database series identifiers; at least one must be set."""

    tvdb: int | None = None
    tmdb: int | None = None
    imdb: str | None = None

    @model_validator(mode="after")
    def _at_least_one(self) -> ExternalIds:
        if self.tvdb is None and self.tmdb is None and self.imdb is None:
            raise ValueError("ExternalIds requires at least one of tvdb/tmdb/imdb")
        return self


class CandidateIdent(BaseModel):
    """Which episode(s) an expert is naming. `episode_ids` are maparr
    episode ids, never numbers. Empty is legal only for a cross-series
    candidate (`series` is an `ExternalIds`), where the expert is saying
    "this is a different show entirely" without claiming to know which
    episode of it."""

    series: Literal["claimed"] | ExternalIds
    episode_ids: list[int] = Field(default_factory=list)

    @model_validator(mode="after")
    def _claimed_needs_ids(self) -> CandidateIdent:
        if self.series == "claimed" and not self.episode_ids:
            raise ValueError("episode_ids is required when series == 'claimed'")
        return self


class Candidate(BaseModel):
    confidence: float = Field(ge=0.0, le=1.0)
    ident: CandidateIdent | None
    evidence: dict[str, Any] = Field(default_factory=dict)


class PluginResult(BaseModel):
    status: Literal["ok", "abstain", "error"]
    reason: str | None = None
    candidates: list[Candidate] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate(self) -> PluginResult:
        if self.status in ("abstain", "error") and not self.reason:
            raise ValueError(f"reason is required when status={self.status!r}")
        if self.status == "ok" and not any(
            c.ident is not None and c.ident.series == "claimed" for c in self.candidates
        ):
            raise ValueError(
                "status 'ok' requires at least one candidate with ident.series == 'claimed'"
            )
        return self


class ClaimedIdent(BaseModel):
    """The episode Sonarr claims the file is, as passed to a plugin —
    already translated out of Sonarr's id space into maparr's by
    `pipeline._build_claimed_ident`. `show` is the maparr show id (the same
    document `SeriesContext.series` holds); `episode_ids` are maparr episode
    ids."""

    show: int
    episode_ids: list[int] = Field(min_length=1)


class AssetBundle(BaseModel):
    """Cached extraction artifacts for a file, all optional (extraction is
    best-effort; plugins abstain when what they need is missing)."""

    probe: dict[str, Any] | None = None
    audio_path: str | None = None
    transcript: dict[str, Any] | None = None
    sub_paths: list[str] = Field(default_factory=list)
    frame_hashes: dict[str, Any] | None = None


class CandidateScope(BaseModel):
    """The candidates a judge asks a scoped expert about, best first: each a
    set of maparr episode ids, with optional hint text per candidate (empty,
    or one entry per candidate). Runtime data a judge builds; never court
    configuration. See `docs/specs/2026-09-03-court-vocabulary-design.md`,
    "The candidate-scope seam"."""

    model_config = ConfigDict(frozen=True)

    candidates: tuple[frozenset[int], ...] = Field(min_length=1)
    hints: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _hint_per_candidate(self) -> CandidateScope:
        if self.hints and len(self.hints) != len(self.candidates):
            raise ValueError("hints must be empty or one per candidate")
        return self

    def canonical(self) -> dict[str, Any]:
        """Order kept (it is the ranking the expert is asked about), ids sorted."""
        return {
            "candidates": [sorted(ids) for ids in self.candidates],
            "hints": list(self.hints),
        }


class SeriesContext(BaseModel):
    """maparr show/episode documents plus the service handles an expert may
    need.

    `series` is the maparr show document; `episodes` is every episode
    document for that show in aired (lane) order, specials included. Both
    are raw maparr JSON — an expert reads `doc["alt"]["tvdb"]["season"]`
    (or whichever system it cares about) rather than being handed a
    pre-flattened number in an unnamed convention.

    `refsubs` holds a `RefSubService` and `maparr` a `MaparrClient`; both
    are typed `Any` here (rather than importing those modules) to avoid a
    plugins -> refsubs/maparr -> plugins import cycle risk, and excluded
    from serialization since neither is data.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    series: dict[str, Any]
    episodes: list[dict[str, Any]]
    refsubs: Any = Field(default=None, exclude=True)
    maparr: Any = Field(default=None, exclude=True)


class IdentifierPlugin(ABC):
    """Base class for identifier plugins, discovered via the
    `impostarr.experts` entry-point group.

    Constructor accepts an optional validated `config` (an instance of the
    subclass's `config_model`), stored on `self.config`. The loader
    (`plugins/loader.py`) passes it through when `config_model` is set;
    plugins with no `config_model` are instantiated bare (`self.config`
    stays `None`). Subclasses that want a non-`None` default may override
    `__init__` and call `super().__init__(config or MyConfig())`.

    `contract_version` declares which version of the models above the
    plugin was written against. It defaults to `1` — the pre-maparr,
    season/episode contract — so a plugin that predates `CONTRACT_VERSION`
    existing is refused by the loader rather than silently handed maparr
    documents it would misread.
    """

    name: str
    version: str
    contract_version: int = 1
    config_model: type[BaseModel] | None = None
    # True: `identify()` also takes a keyword-only `scope: CandidateScope |
    # None = None` and the executor passes it; False: called without it.
    accepts_scope: bool = False

    def __init__(self, config: BaseModel | None = None) -> None:
        self.config = config

    @abstractmethod
    async def identify(
        self, claimed: ClaimedIdent, assets: AssetBundle, ctx: SeriesContext
    ) -> PluginResult: ...
