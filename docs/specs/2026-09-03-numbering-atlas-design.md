# Numbering atlas: per-series cross-database episode-numbering alignment

## Goal

A per-series service that loads every numbering system we have data for,
aligns them per episode, and answers three questions no single source can:

1. What episode-ids could this `(source, season, episode)` mean? (lookup)
2. What could this *contextless* number mean across all known systems?
   (hypothesis sets — the disambiguation that motivated the design:
   `docs/ROADMAP.md` § Numbering atlas)
3. How aligned are this series' numbering systems overall? (the per-series
   confusion measurement a judge can use as a prior)

v1 delivers the service, its `SeriesContext` exposure, and its types. The
three consumers named on the roadmap (declared-number cross-check prior,
refsub re-filing, expectation-source resolution in the evaluate harness)
are explicitly follow-ups; this spec defines the API they call, not their
integration.

## Constraints carried in from settled decisions

- **Service, not expert** (`docs/ROADMAP.md`): experts identify a file
  from assets; the atlas computes series-level reference data with no
  file involved. Shape and lifecycle mirror `RefSubService`.
- **In-app, extraction-ready seam**: no standalone deployment; the module
  boundary is the seam (roadmap's deployment-shape decision).
- **Mappings, not metadata**: atlas rows hold numbers, ids, and join
  provenance — never provider titles/synopses beyond what joining needs
  transiently. (Licensing constraint; keeps rows extractable to a future
  shared service.)
- **Numbering invariant** (`CLAUDE.md`): every number in and out is
  source-typed; cross-source equality exists only as episode-id
  comparison. The invariant currently names `normalize.py` as "the one
  sanctioned conversion point"; **this change amends that wording** to
  name two: normalize for sources Sonarr itself carries
  (tvdb/scene/absolute/tmdb-as-tvdb), the atlas for sources needing
  external fetches. The principle — conversion only at named sanctioned
  points, never ad hoc — is unchanged, and neither point ever compares
  raw numbers across sources.

## Data sources (v1 columns)

Verified live 2026-09-03 (`docs/integrations.md` § Numbering databases):

1. **tvdb** — Sonarr roster (`season_number`/`episode_number`). Zero
   fetches; the spine of the table (rows are keyed by Sonarr episode-id).
2. **scene** — Sonarr's TheXEM fields (`scene_season_number`/
   `scene_episode_number`/`scene_absolute_episode_number`), nullable.
3. **absolute** — Sonarr's `absolute_episode_number`, nullable.
4. **tvmaze** — aired/broadcast order. Requires one model addition made
   in this change: `sonarr/types.py`'s `Episode` gains `air_date_utc`
   (Sonarr's `airDateUtc`, nullable) so the join has a date to work with
   — the field is not currently modeled. Fetched:
   `GET /lookup/shows?thetvdb=<id>` (fallback `?imdb=`), then
   `GET /shows/<id>/episodes`. Joined to the spine by the one-to-one
   title-then-date passes under "Join rules" below — an episode matching
   neither pass is a recorded gap, never a guess. Free, no auth;
   requests go through one client with modest pacing; failures degrade to
   a Sonarr-only atlas with `degraded=True`, never an error to callers.

TMDB and AniDB are out of v1 (roadmap inclusion criteria stand).

## Types

`impostarr/numbering.py` grows:

- `NumberingSource` += `"tvmaze"`. It is **not** added to
  `ResolvableSource` — that alias means "resolvable by `normalize.py`
  from Sonarr fields alone" (rename it `SonarrResolvableSource` in this
  change to say so, keeping `ResolvableSource = SonarrResolvableSource`
  as a deprecated compatibility alias: the name is part of the expert
  plugin contract via `CandidateIdent.source`, and external plugins must
  not break on import). Atlas-resolvable sources are the atlas's own
  concern; the two sets overlap but are not equal.

Also in this change: `EpisodeNumbering.season` becomes `int | None`,
with a validator allowing `None` for season-independent numberings —
absolute, TheXEM's scene-absolute channel below, and `declared` (a bare
"episode 47" claim with no season, common in anime absolute numbering,
is a real declared shape). Today's constructors all pass a season, so
behavior is unchanged for existing sources. A seasonless declared number
expands (`hypotheses()`) against season-independent columns only; a
seasoned one against pair-shaped columns only — so every `AtlasNumber`
has a valid declared representation and `alignment()` is total over
rows. `label()` renders season-independent numbers as
`E<episode> (<source>)` with no season part, so every valid value has a
display form.

New module `impostarr/atlas.py`:

```python
class AtlasNumber(BaseModel):
    numbering: EpisodeNumbering
    provenance: Literal["native", "title", "airdate"]  # how it joined

class AtlasEntry(BaseModel):      # one spine row
    episode_id: int               # Sonarr episode id (the comparison key)
    numbers: list[AtlasNumber]    # a source may contribute more than one
        # entry: TheXEM yields both a scene pair
        # (season=S, episode=E, source="scene") and a scene-absolute
        # (season=None, episode=A, source="scene"); absence = gap

class SeriesAtlas(BaseModel):
    series_id: int
    entries: list[AtlasEntry]
    degraded: bool                    # external column(s) failed to load
    spine_gaps: dict[NumberingSource, int]   # spine rows a source missed
    provider_extras: dict[NumberingSource, int]  # provider episodes that
                                                 # joined to no spine row

    def lookup(self, n: EpisodeNumbering) -> frozenset[int]: ...
        # episode-ids whose entry carries a number equal to `n` (same
        # source, same season/episode shape). Usually size 1; 0 = that
        # source doesn't know it. Raises ValueError on source="declared".
    def hypotheses(self, n: EpisodeNumbering) -> dict[NumberingSource, frozenset[int]]: ...
        # the contextless-number expansion. Requires source="declared" —
        # the type that says "unvouched, convention unknown" — and
        # answers: for each system, the ids this season/episode pair
        # would mean under THAT system. The symmetry is deliberate:
        # lookup resolves vouched numbers, hypotheses expands unvouched
        # ones; neither accepts the other's kind.
    def ambiguity(self, n: EpisodeNumbering) -> int: ...
        # len(union of hypotheses values) - 1; 0 = all systems agree on
        # what this pair means. Same source="declared" contract.
    def alignment(self) -> float: ...
        # fraction of spine rows that are cross-source unambiguous: for
        # every AtlasNumber on the row, take its bare (season, episode)
        # pair as a declared-source number and expand it via
        # hypotheses(); the row is aligned iff every such expansion's
        # union is exactly {this row's episode_id}. This is what a
        # contextless number costs on this series: on an aligned show
        # every pair the row is known by means only that row; on an
        # American Dad-style offset, tvdb's (5,16) also addresses a
        # different row via the tvmaze column, so the row is misaligned.
        # Computed entirely via hypothesis sets in episode-id space — no
        # raw cross-source number comparison anywhere.
```

## Service

```python
class NumberingAtlasService:
    def __init__(self, http: httpx.AsyncClient) -> None: ...
    async def get(
        self, instance_name: str, series: dict, episodes: list[dict]
    ) -> SeriesAtlas: ...
```

- Inputs are the already-fetched Sonarr series/episodes dicts (the same
  ones `SeriesContext` carries) — the atlas never talks to Sonarr itself.
- Cached in-memory keyed by `(instance name, series id)` — the same key
  the series-context cache uses (`pipeline._get_series_context`), for the
  same reason: two instances can know different series under one id. Same
  invalidation story: process restart. No DB tables in v1; the
  mappings-not-metadata constraint is what keeps adding persistence later
  cheap.
- Ownership: `main.py` constructs one `NumberingAtlasService` (its own
  `httpx.AsyncClient`, closed in the lifespan alongside the refsubs
  client) and puts it on `PipelineDeps` next to `refsubs`;
  `_get_series_context` awaits `atlas.get(...)` while building the
  context and attaches the result.
- Never raises to callers: any tvmaze failure logs and yields the
  Sonarr-only atlas with `degraded=True` (mirrors `RefSubService`'s
  never-raise contract).

Exposure: `SeriesContext` gains an `atlas` field (populated in
`pipeline._get_series_context`, excluded from serialization like
`refsubs`), so experts and core code (pipeline, evaluate harness) reach
it the way they reach refsubs. Judges do NOT see `SeriesContext` —
`JudgeContext` carries only handles/config — so the judge-prior
follow-up owns a `JudgeContext` extension; it is out of v1. Court
documents never reference the atlas directly — it is context, not a
node.

## Join rules (tvmaze → spine)

- Title normalization: lowercase, strip punctuation/whitespace (the
  `_title_tokens` treatment in `refsubs.py`, factored to a shared helper).
- Pass 1: **one-to-one** normalized-title matches only — a title
  appearing more than once on either side (e.g. "Pilot" recurring in
  specials) is excluded from this pass entirely, never assigned.
- Pass 2: among everything pass 1 left unmatched, **one-to-one** air-date
  matches (date only — provider timezones make times unreliable). A date
  shared by multiple episodes on either side is likewise excluded.
- Everything still unmatched: a spine row missing a source's number
  counts in `spine_gaps[source]`; a provider episode joining no spine row
  counts in `provider_extras[source]`; both logged at debug with labels.
  **No positional/ordinal fallback** — guessing by position is exactly
  the unknowing cross-source comparison the invariant forbids.

## Error handling

- tvmaze HTTP failure / show not found / zero joins: degraded atlas,
  logged once per series per process.
- Missing *optional* Sonarr fields (scene numbers, absolute, air date —
  all nullable on the model): the row simply contributes fewer numbers,
  and absences count as gaps. Structurally invalid episode dicts cannot
  reach the service in production (`Episode` validates before
  `model_dump()`); tolerating them is defensive behavior for direct/test
  callers only, not a supported input class.
- The service is read-only everywhere: no writes to DB, disk, or Sonarr.

## Testing

- Join rules: unit tests over fixture rosters — aligned show (ambiguity
  0 everywhere), American Dad-shaped show (tvmaze season offset vs tvdb;
  assert `hypotheses`/`ambiguity`/`alignment` report the confusion),
  title collisions, date-only matches, gaps on both sides.
- Service: respx-mocked tvmaze (fixtures mirror the live payloads
  recorded in `docs/integrations.md`), cache behavior, degraded path,
  never-raise.
- Types: `lookup` refusing `"declared"` and `hypotheses`/`ambiguity`
  requiring it; `EpisodeNumbering.season=None` accepted only for
  season-independent numberings; `SonarrResolvableSource` rename keeping
  `normalize.py`/`plugins.base` behavior byte-identical (existing tests
  are the guard).
- No live-network tests; live verification stays a documented manual step
  per the integrations-doc convention.

## Follow-ups (out of v1, integration points defined above)

- Judge prior: a judge reading `atlas.alignment()`/`ambiguity()` to
  weight declared-number agreement per series.
- Refsub re-filing: `refsubs.py` using `lookup` on release-string numbers
  to cache a wrong-bucket subtitle under the episode it actually is.
- Evaluate-harness expectation sources: `--expect tvmaze:S5E16` resolved
  via `lookup` (the harness spec's "unresolvable source" error retires
  for atlas-known sources).
- TMDB/AniDB columns; persistence of atlas rows toward the shared
  identification database.
