# maparr Integration Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Impostarr reasons about episodes as maparr ids and reads every number and label from maparr documents, exactly as `docs/specs/2026-09-03-maparr-design.md` § 7 specifies; Sonarr ids stay the file's identity in Sonarr.

**Architecture:** A `MaparrClient` (one per process, memoised, TTL) is the only thing that talks to maparr. Sonarr ids on `files.*` are untouched; the claim is resolved to maparr ids at job start and stored on the verdict. The expert contract moves to ids-only (`CandidateIdent.episode_ids`, `ClaimedIdent.episode_ids`, contract version 2), the executor stops normalising, the LLM roster and whisper-subs candidate generation read maparr episode documents, refsubs fetches the `resources.subtitles` links maparr hands it, routes and the UI read labels from maparr at render time, and remediation translates target maparr ids to Sonarr ids through `alt.sonarr.<instance>.id`. Startup fails closed on maparr's health endpoint.

**Tech Stack:** as the repo: Python 3.12, FastAPI, SQLAlchemy 2 + Alembic, pydantic v2, httpx, respx; React 19 + Vite + vitest.

**Prerequisite:** a running maparr v1 (`~/ws/maparr`, plan `docs/plans/2026-09-03-maparr-v1.md` there) reachable from Impostarr. Its API (`GET /api/v1/health`, `show/{id}`, `show/?query=`, `show/{id}/episode/`, `show/{id}/episode/?query=`, `episode/{id}`, `episode/?query=`; `X-Api-Key` on everything but health; 301 on aliased ids; plain JSON) and its document shapes (spec § 3) are the contract this plan codes against.

**Branch:** `feat/maparr` off `main`, worktree `.worktrees/maparr`. Merge with `Merge feat/maparr: <summary>`.

---

## Verified facts about the current code (2026-09-03, `main` at 9250e8a)

- `files.series_id`, `files.episode_ids`, `files.episode_file_id` are Sonarr ids (`models.py:119-121`). Discovery reads ids only, never numbers (`discovery.py`).
- `plugins/base.py`: `CandidateIdent(series: Literal["claimed"] | ExternalIds, season: int, episodes: list[int], source: ResolvableSource)` :53-59; `ClaimedIdent(season, episodes, episode_ids, source)` :86-95; `SeriesContext(series: dict, episodes: list[dict], refsubs: Any)` :109-122; `IdentifierPlugin(name, version, config_model)` :125-147, no contract-version constant; `PluginResult` validator requires an `ident.series == "claimed"` candidate on `ok` :73-83.
- `plugins/loader.py`: `load_plugins() -> list[LoadedPlugin]` :83, `load_judges()` :113.
- `dag/executor.py`: `JobContext(job_id, assets, claimed, series_ctx, asset_fingerprints)` :230-245; `normalize(` at :429 and :606; `_score_candidates` :418-441 keys candidates by `InSeriesCandidate(episode_ids=frozenset)` and stamps the derived zero on the claimed key.
- `candidates.py`: `InSeriesCandidate`, `CrossSeriesCandidate`, `JunkCandidate`, `NormalizedCandidate`, `Unnormalizable`, `EpisodeDict`.
- `scoring.py`: keys are `frozenset[int]` (:39, :67); `Remap(target_episode_ids=sheet.alt_key)` :150.
- `llm/identify.py`: `RosterEntry(episode_id, season, episode)` :24-37; `Roster(lines, entries)` with `render`, `resolve`, `numbering` :40-80; `build_episode_roster(episodes)` :83-108 reads `id`, `season_number`, `episode_number`, `title`, `overview`; `same_season` :418-429; `filter_usable_candidates` :432-457; `build_identified_candidates(result, usable, roster, claimed, extra_evidence)` :460+.
- Experts: whisper-subs `plugin.py` reads `ctx.episodes` by `season_number`/`episode_number` :248-249, `_series_ext_ids(ctx.series)` :216-225, calls `ctx.refsubs.get(ext_ids, EpisodeNumbering(...), language=, episode_title=, series_episode_titles=)` :269-279, builds `CandidateIdent(season=, episodes=[ep_num], source="tvdb")` :297-301. subs-llm and transcript-llm call `build_episode_roster(ctx.episodes)` (:187, :136) and read `ctx.series.get("title")`.
- `refsubs.py`: `RefSubService.__init__(cfg, http)` :96; `get(series_ext_ids, number: EpisodeNumbering, language=None, episode_title=None, series_episode_titles=None) -> Path | None` :157; refuses non-tvdb :176-182; cache `<cache_dir>/v2/<tvdb>/SxxEyy[.lang].srt` :217; manual `<manual_dir>/<tvdb>/SxxEyy[.lang].srt` :133; quota `<cache_dir>/quota.json`. Only src caller: whisper-subs :269. `_search` :441 builds the OpenSubtitles query from `series_ext_ids` (imdb → tvdb → title strategy).
- `pipeline.py`: `PipelineDeps` :87-105 (`refsubs: Any`, `series_cache`, `series_cache_lock`); `_get_series_context` :116-130; `_season_and_numbers` :133-142; `_build_claimed_ident(file, episodes)` :145-154; `_write_phash_corpus` :453-479 (called :610, :620); `_check_duplicates` :408 reads `FrameHash`, not the corpus; verdict `proposed_action = decision.action.model_dump(mode="json")` :570.
- `models.py`: `PhashCorpusEntry(frame_hash_id, external_ids, season, episodes, confidence, source, numbering_source, created_at)` :280-299 — `season`/`episodes`/`external_ids`/`numbering_source` are never read anywhere in src/. `Verdict` :208-231 has `human_ident`, `proposed_action`, `ruling` JSON columns. Migration head: `b8d3f6a2c9e1` (`phash_numbering_source.py`).
- `api/routes.py`: `HumanIdent(season, episodes, source: Literal["tvdb"])` :68-75; `_resolve_human_ident_ids` :201-215; `get_status` :235-300 (`refsubs_quota` via `refsub_service.quota_status()`); `_series_external_ids` :470-498; `_referenced_episode_ids` :501-522; `_series_episodes` :525-538; `_episode_label_dict` :541-548 → `{id, season, episode, title, tvdb_id}`; `_episode_labels` :551-559; `_reference_subtitles` :582-643; `get_job_detail` :647 (response carries `episode_labels`, `series_episodes`, `external_ids`, `file.episode_ids`, `reference_subtitles`, `report_tree`, `plugin_results`); `_write_phash_corpus_for_verdict` :927-952; `post_verdict` :956 (corpus write :993).
- `bootstrap.py`: `EngineParts` :94-112, `make_deps` :114-139, `build_engine` builds `RefSubService` :202-211; no existing startup reachability gate.
- `main.py`: `create_app` loops `settings.sonarr` :112-121; inline lifespan :133-145 starts `worker_pool`.
- `config.py`: `Settings` :146-213; `RefSubsConfig` :61-77; `examples/impostarr.yml` documents each section.
- `evaluate/`: `answers.py` `Expectation` :55, `parse_expectation(text)` :77, `resolve_expectation(exp, episodes) -> frozenset[int]` :131; `cli.py` `preflight` :212, `--expect` :248, resolution :372/:395, `scorecard.score_file` :418.
- `remediate.py`: `remap(job, target_episode_ids: frozenset[int], worker_id)` :314; sorts targets by `episode_number` :344-347; `occupied_labels` `SxxEyy` :362-365; staged filename from `season_number`/`episode_number` :390-393; `execute_manual_import` payload uses ids only :510-518. `replace(job, worker_id)` :171 takes no episode ids.
- Web: `web/src/lib/format.ts:108` `formatSeasonEpisode`; `components/EpisodeRef.tsx`; `components/EpisodeCombobox.tsx` (props `value`, `candidates`, `allEpisodes`, `episodeLabels`); `lib/inspectData.tsx` (`leadingEpisodeId` :296-307 reads `human_ident.{season,episodes}`, `targetNode` :448-457); `components/ActionBar.tsx` builds `ident: {season, episodes}` :94-95, :134-137, :207-213; `InspectModal.tsx:62-80` owns `allEpisodes`/`selectedEpisodeId`; `api/types.ts` `HumanIdent` :216-217, `EpisodeLabel` :276-286, `JobDetail.{episode_labels, series_episodes}` :321-322, `QueueFileSummary.{episode_ids, episode_label, episode_tvdb_ids}` :79-94.
- Homelab: three Sonarr instances (main, 4k, anime); Impostarr deployed by Helm from `~/ws/29c.sh/arr/impostarr/`, port 8484, `dry_run: true`, `approval_required: true`. Deployment changes are **not** in this plan.

## Decisions locked here

- **Two id spaces, fixed boundary (spec § 7).** `files.*` keep Sonarr ids and change in no way. maparr ids appear on: `ClaimedIdent`, `CandidateIdent`, `HumanIdent`, `verdicts.claimed_episode_ids` (new), `verdicts.human_ident`, `verdicts.proposed_action.target_episode_ids`, `verdicts.ruling` keys, `plugin_results.normalized`, `phash_corpus.episode_ids` (new). Any code that receives an id must know which space it is in from the field it came from; no field carries both.
- **`MaparrClient` memoises documents** for `maparr.cache_ttl_s` seconds (default 600). This is the "in-process memo" spec row 2 allows; nothing Impostarr derives is cached and nothing persists.
- **maparr unreachable:** at startup, workers do not start and `/status` reports it (the API stays up so the operator can see why). At job start (claim resolution or series context), the job goes to `error` with the reason. At render time, a label that cannot be fetched renders as `episode <sonarr id>` and logs at WARNING; the endpoint does not fail.
- **Contract version 2.** `plugins/base.py` gains `CONTRACT_VERSION = 2` and `IdentifierPlugin.contract_version: int = 1`; the loader refuses an expert whose `contract_version != CONTRACT_VERSION` with an error naming the plugin and both versions. In-tree experts declare 2. Judges are untouched (their keys are already id sets).
- **Cross-series candidates** keep `ExternalIds` (show-level tvdb/tmdb/imdb) and may carry `episode_ids: []`; the claimed-key rule and the routing keys are unchanged in shape.
- **The executor no longer normalises.** A candidate's key is derived from its ident alone (`candidates.candidate_key_from_ident`). `Unnormalizable` and `normalize.py` are deleted in the cleanup task; until then they are unused.
- **LLM roster** lines are `[e<maparr id>] <title> — <synopsis>`; the cross-season filter (`same_season`) is deleted, since an ids-only candidate can span seasons without misresolving.
- **whisper-subs candidates** are the `_MAX_CANDIDATES` episodes nearest the claimed ids by index in the show's aired-order list (`SeriesContext.episodes`), claimed ids first.
- **refsubs transitional adapter (Task 2), full rewrite later (Task 8).** In the contract-flip task `RefSubService.get` takes a maparr episode id and internally reads the episode and show documents to keep today's OpenSubtitles search and the `v2` cache working (tvdb numbers from `alt.tvdb`, show tvdb/imdb ids from the show document). Task 8 replaces the search with the `resources.subtitles` links, adds gestdown (free, first) before OpenSubtitles (quota), and moves the cache to `v3/<maparr id>/<lang>/<sha256 of content, 16 hex>.srt` served first-file-wins. Manual drop-ins stay `<manual_dir>/<tvdb series id>/SxxEyy[.lang].srt` because operators write them by hand.
- **Corpus rows** carry `episode_ids` (maparr) and `external_ids` = `{"<system>": <alt.<system>.id>}` for every non-Sonarr system with an id on the episode document (a snapshot for portability); `season`, `episodes`, `numbering_source` are dropped in the cleanup migration; legacy rows get `episode_ids = []`. Nothing reads those columns today.
- **Human verdicts** send maparr ids (`HumanIdent.episode_ids`). The UI picks from `series_episodes`; a typed number is a client-side filter over that list, never a server resolution.
- **Remediation:** `remap` translates every target maparr id through `episode/{id}` → `alt.sonarr.<instance>.id`; a target lacking that entry appends a `remap_refused_no_sonarr_id` log step and stops. `replace` is unchanged. The staged filename uses `alt.tvdb.season/episode` of the target documents.
- **Evaluate harness expectations:** `--expect maparr:26`, `--expect tvdb:S05E16`, `--expect tvmaze:S04E16`, `--expect scene:S04E16`, `--expect addic7ed:S04E09`, multi-episode `tvdb:S05E01-E02`; each `<system>:SxxEyy` resolves through `show/{id}/episode/?query={"alt":{"<system>":{"season":S,"episode":E}}}` against the claimed file's show; `declared:` and unknown systems fail with "unresolvable source".
- **CLAUDE.md invariant wording** changes in the cleanup task to the spec § 7 form: an episode is a maparr id; a number is an `alt.<system>` entry read from a maparr document; maparr is the one place numbers are converted. `docs/ROADMAP.md` § Numbering atlas is deleted (superseded by the spec). `docs/integrations.md` gains a gestdown section with the facts in the maparr plan.
- **Not in this plan:** Helm/29c.sh deployment of maparr and the `maparr:` config block on the cluster; `demo/e2e.sh` compose changes; the content-agreement verifier (collation § 6.3).

## File structure

```
src/impostarr/maparr.py            MaparrClient, MaparrError, MaparrUnavailable, label helpers  (new)
src/impostarr/config.py            MaparrConfig; Settings.maparr                                 (modify)
src/impostarr/bootstrap.py         build MaparrClient; EngineParts.maparr; make_deps threads it   (modify)
src/impostarr/main.py              lifespan health gate; app.state.maparr                         (modify)
src/impostarr/plugins/base.py      contract v2 types                                              (modify)
src/impostarr/plugins/loader.py    contract version check                                         (modify)
src/impostarr/candidates.py        candidate_key_from_ident; drop Unnormalizable (cleanup)        (modify)
src/impostarr/dag/executor.py      no normalize; keys from idents                                 (modify)
src/impostarr/pipeline.py          maparr series context, claim, corpus write                     (modify)
src/impostarr/llm/identify.py      roster from maparr docs; no season filter                      (modify)
src/impostarr_expert_*/plugin.py   contract v2                                                    (modify)
src/impostarr/refsubs.py           get(episode_id, ...); Task 8 rewrite                           (modify)
src/impostarr/api/routes.py        labels from maparr; HumanIdent ids; /status                    (modify)
src/impostarr/remediate.py         target translation                                             (modify)
src/impostarr/evaluate/answers.py  expectation resolution via maparr                              (modify)
src/impostarr/evaluate/cli.py      preflight maparr; pass client                                  (modify)
src/impostarr/migrations/versions/<rev>_maparr_ids.py         verdicts.claimed_episode_ids, phash_corpus.episode_ids (add)
src/impostarr/migrations/versions/<rev>_drop_phash_numbers.py drop season/episodes/numbering_source (cleanup)
src/impostarr/numbering.py, normalize.py                        deleted (cleanup)
web/src/api/types.ts, lib/inspectData.tsx, components/ActionBar.tsx, components/InspectModal.tsx  (modify)
examples/impostarr.yml, README.md, CLAUDE.md, docs/ROADMAP.md, docs/integrations.md, docs/scoring.md (docs)
tests/test_maparr.py (new); every test file named per task                                        (modify)
```

## Interfaces

```python
# maparr.py
class MaparrError(Exception): ...             # non-2xx other than 404, malformed body
class MaparrUnavailable(MaparrError): ...     # transport failure, timeout, health != 200

@dataclass(frozen=True)
class EpisodeLabel:                           # the routes' label shape, built from a document
    id: int                                   # maparr id
    season: int | None
    episode: int | None
    title: str | None
    tvdb_id: int | None
    def as_dict(self) -> dict                 # {"id","season","episode","title","tvdb_id"}

class MaparrClient:
    def __init__(self, cfg: MaparrConfig, http: httpx.AsyncClient, *, clock: Callable[[], float] = time.monotonic) -> None
    async def health(self) -> dict                                   # raises MaparrUnavailable unless 200
    async def show(self, show_id: int) -> dict | None                # follows 301; None on 404
    async def episode(self, episode_id: int) -> dict | None
    async def episodes_for_show(self, show_id: int, *, specials: bool = True) -> list[dict]
    async def find_shows(self, query: dict) -> list[dict]
    async def find_episodes(self, query: dict, *, show_id: int | None = None) -> list[dict]
    async def show_by_sonarr(self, instance: str, sonarr_series_id: int) -> dict | None
    async def episode_by_sonarr(self, instance: str, sonarr_episode_id: int) -> dict | None
    async def episodes_by_sonarr(self, instance: str, sonarr_episode_ids: Iterable[int]) -> dict[int, dict | None]
    def invalidate(self) -> None                                     # drops the memo (tests, /status action later)

def label_from_document(doc: dict) -> EpisodeLabel        # season/episode/tvdb_id from doc["alt"]["tvdb"]; title from doc["title"]
def sonarr_episode_id(doc: dict, instance: str) -> int | None        # doc["alt"]["sonarr"][instance]["id"]
def external_ids_snapshot(doc: dict) -> dict[str, int | str]         # {system: alt[system]["id"]} for systems with an id, excluding "sonarr"
```
Every read is memoised by (method, args) for `cfg.cache_ttl_s`; `find_*` are memoised by the JSON-serialised query. 404 → `None`/`[]` and is not cached. `X-Api-Key` from `cfg.api_key`; `follow_redirects=True` on the http client.

```python
# config.py
class MaparrConfig(BaseModel):
    url: str = ""                 # required at startup; empty refuses (no fallback mode, spec § 8)
    api_key: str = ""
    cache_ttl_s: int = 600
    timeout_s: float = 5.0
# Settings gains: maparr: MaparrConfig = Field(default_factory=MaparrConfig)
```

```python
# plugins/base.py (contract v2)
CONTRACT_VERSION = 2

class CandidateIdent(BaseModel):
    series: Literal["claimed"] | ExternalIds
    episode_ids: list[int] = Field(default_factory=list)     # maparr ids; validator: non-empty when series == "claimed"

class ClaimedIdent(BaseModel):
    show: int                                                # maparr show id
    episode_ids: list[int] = Field(min_length=1)             # maparr ids

class SeriesContext(BaseModel):
    series: dict[str, Any]                                   # maparr show document
    episodes: list[dict[str, Any]]                           # maparr episode documents, aired order, specials included
    refsubs: Any = Field(default=None, exclude=True)
    maparr: Any = Field(default=None, exclude=True)          # MaparrClient handle

class IdentifierPlugin(ABC):
    name: str
    version: str
    contract_version: int = 1
    config_model: type[BaseModel] | None = None
```

```python
# candidates.py
def candidate_key_from_ident(ident: CandidateIdent | None) -> NormalizedCandidate
    # None -> JunkCandidate(); ExternalIds -> CrossSeriesCandidate(external_ids=...); "claimed" -> InSeriesCandidate(frozenset(ident.episode_ids))
```

```python
# refsubs.py (Task 2 adapter signature; Task 8 keeps it)
class RefSubService:
    def __init__(self, cfg: RefSubsConfig, http: httpx.AsyncClient, maparr: MaparrClient) -> None
    async def get(self, episode_id: int, language: str | None = None, episode_title: str | None = None,
                  series_episode_titles: list[str] | None = None) -> Path | None
```

```python
# llm/identify.py
class RosterEntry(BaseModel):
    episode_id: int                                          # maparr id
class Roster(BaseModel):
    lines: list[str]; entries: dict[str, RosterEntry]
    def render(self) -> str
    def resolve(self, ref: str) -> int | None
def build_episode_roster(episodes: list[dict]) -> Roster     # maparr docs; ref f"e{doc['id']}"; sorted by (season is None, season, episode is None, episode)
def filter_usable_candidates(result, roster) -> tuple[list[IdentifiedCandidate], str | None]   # drops unresolvable refs only
def build_identified_candidates(result, usable, roster, claimed: ClaimedIdent, extra_evidence) -> list[Candidate]
```

```python
# pipeline.py
async def _get_series_context(deps, series_id: int) -> SeriesContext      # series_id is the Sonarr id; raises ClaimUnresolvable
async def _build_claimed_ident(deps, file: File, ctx: SeriesContext) -> ClaimedIdent   # raises ClaimUnresolvable
class ClaimUnresolvable(Exception): ...     # message names instance, Sonarr ids, and the cause (unknown to maparr / maparr unavailable)
def _write_phash_corpus(session, frame_hash_row, episode_docs: list[dict], confidence: float, source: str) -> None
```

```python
# api/routes.py
class HumanIdent(BaseModel):
    episode_ids: list[int] = Field(min_length=1)             # maparr ids
# get_job_detail response additions: "claimed_episode_ids": list[int]  (maparr), "maparr_show_id": int | None
# /status addition: "maparr": {"reachable": bool, "checked_at": iso, "error": str | None}
```

```python
# remediate.py
async def remap(self, job: Job, target_episode_ids: frozenset[int], worker_id: str) -> None   # maparr ids in
```

```python
# evaluate/answers.py
@dataclass(frozen=True)
class Expectation:
    system: str                  # "maparr" | "tvdb" | "tvmaze" | "scene" | "addic7ed" | ...
    ids: tuple[int, ...] = ()    # for system == "maparr"
    season: int | None = None
    episodes: tuple[int, ...] = ()
def parse_expectation(text: str) -> Expectation
async def resolve_expectation(exp: Expectation, maparr: MaparrClient, show_id: int) -> frozenset[int]   # ValueError on unresolvable
```

## Tasks

### Task 1: MaparrClient, config, wiring, startup gate, /status

**Files:** create `src/impostarr/maparr.py`, `tests/test_maparr.py`; modify `src/impostarr/config.py`, `examples/impostarr.yml`, `README.md` (config table row), `src/impostarr/bootstrap.py`, `src/impostarr/main.py`, `src/impostarr/api/routes.py` (`get_status` only), `tests/test_bootstrap.py`, `tests/api/test_routes.py` (status), `tests/test_config.py`.

- [ ] `MaparrConfig` and `Settings.maparr` per Interfaces; `examples/impostarr.yml` gets an annotated `maparr:` block after `refsubs:`; README config table gets its row. `load_settings` does not validate `url` (tests build settings without maparr); `bootstrap.build_engine` refuses an empty `maparr.url` with `RuntimeError("maparr.url is required; there is no fallback mode")`.
- [ ] `MaparrClient` per Interfaces, with the memo, 404 handling, 301 following, `MaparrUnavailable` on transport errors and on `health()` != 200.
- [ ] `bootstrap.build_engine` constructs one `httpx.AsyncClient(follow_redirects=True, timeout=cfg.timeout_s)` and one `MaparrClient`; `EngineParts.maparr`; `make_deps` sets `PipelineDeps.maparr` (new field, `Any`). Close the client in the lifespan next to the refsubs client.
- [ ] `main.create_app` lifespan: `await parts.maparr.health()` before `worker_pool.start()`; on `MaparrUnavailable` log at ERROR, set `app.state.maparr_status = {"reachable": False, "checked_at": ..., "error": str(exc)}`, and skip starting the pool; on success set `reachable: True` and start it. Store `parts.maparr` on `app.state.maparr`.
- [ ] `get_status` adds the `maparr` key from `app.state.maparr_status`.
- [ ] Tests: respx-mocked maparr for every client method incl. memo hit (second call makes no request), TTL expiry (inject `clock`), 404 → `None` and not cached, 301 → survivor document, `X-Api-Key` sent, health 503 → `MaparrUnavailable`; bootstrap refuses empty url; lifespan with a failing health leaves the pool stopped and `/status.maparr.reachable == False`; with a passing health the pool starts. `tests/test_bootstrap.py` and `tests/api/test_routes.py` fixtures gain a respx health mock (or a stub client) so existing tests keep passing.
- [ ] `uv run pytest -q` green, `uv run ruff check .` clean. Commit: `feat(maparr): client, config, startup gate`.

### Task 2: Contract v2 — ids replace numbers (executor, pipeline, experts, roster, refsubs adapter)

This is the one task that cannot be split without leaving the suite red. Give it the stronger implementer.

**Files:** modify `src/impostarr/plugins/base.py`, `src/impostarr/plugins/loader.py`, `src/impostarr/candidates.py`, `src/impostarr/dag/executor.py`, `src/impostarr/dag/adapter.py` (only if it imports `normalize`), `src/impostarr/pipeline.py`, `src/impostarr/scoring.py` (docstring only), `src/impostarr/llm/identify.py`, `src/impostarr_expert_whisper_subs/plugin.py`, `src/impostarr_expert_subs_llm/plugin.py`, `src/impostarr_expert_transcript_llm/plugin.py`, `src/impostarr/refsubs.py`, `src/impostarr/bootstrap.py` (pass `maparr` to `RefSubService`), `src/impostarr/models.py`, new migration `<rev>_maparr_ids.py`; tests: `tests/plugins/test_base.py`, `tests/plugins/conftest.py`, `tests/plugins/test_whisper_subs.py`, `tests/test_executor.py`, `tests/test_pipeline.py`, `tests/test_llm_prompt.py`, `tests/test_llm_schema.py`, `tests/test_refsubs.py`, `tests/test_court_loader.py`, `tests/test_adapter.py`, `tests/test_dag_report.py`, `tests/test_scoring.py`, `tests/evaluate/test_e2e.py`, `tests/test_models.py`; delete `tests/test_normalize.py`.

- [ ] Migration: `verdicts.claimed_episode_ids` JSON nullable; `phash_corpus.episode_ids` JSON nullable. Models updated. (The three legacy corpus columns stay until Task 9.)
- [ ] `plugins/base.py` per Interfaces; `PluginResult` validator unchanged. `loader.load_plugins` checks `contract_version` and raises `PluginLoadError` (or the module's existing error type) naming the plugin, its version and `CONTRACT_VERSION`. The three in-tree experts set `contract_version = 2`.
- [ ] `candidates.candidate_key_from_ident`; executor uses it at both former `normalize(` sites; `normalized` JSON persisted per plugin result keeps its `{kind, episode_ids | external_ids}` shape; `_score_candidates` unchanged in logic. The cache key's series digest hashes the maparr episode documents' `id` list.
- [ ] `pipeline._get_series_context`: `show_by_sonarr(instance, series_id)` → `episodes_for_show(show["id"], specials=True)` → `SeriesContext(series=show, episodes=docs, refsubs=deps.refsubs, maparr=deps.maparr)`; same cache key. `_build_claimed_ident(deps, file, ctx)`: `episodes_by_sonarr(instance, file.episode_ids)`; any `None` → `ClaimUnresolvable`. `process_job` catches `ClaimUnresolvable` and `MaparrUnavailable` at that point and moves the job to `error` with the message (use the existing error-transition path). The verdict row gets `claimed_episode_ids`. `_write_phash_corpus(session, frame_hash_row, episode_docs, confidence, source)` writes `episode_ids` and `external_ids_snapshot` merged over the docs; delete `_season_and_numbers`.
- [ ] `llm/identify.py` per Interfaces: roster from documents, `same_season` deleted, `build_identified_candidates` emits `CandidateIdent(series="claimed", episode_ids=identified.episode_ids)` and the derived claimed candidate `CandidateIdent(series="claimed", episode_ids=list(claimed.episode_ids))`. Prompt text that mentions season/episode declaration stays (record-only evidence).
- [ ] whisper-subs: candidate generation by aired-order index around the claimed ids; per candidate `ctx.refsubs.get(doc["id"], language=..., episode_title=doc.get("title"), series_episode_titles=[d["title"] for d in ctx.episodes if d.get("title")])`; `CandidateIdent(series="claimed", episode_ids=[doc["id"]])`; delete `_series_ext_ids`; evidence keeps `refsub_path`/`refsub_language`.
- [ ] refsubs adapter: `__init__(cfg, http, maparr)`; `get(episode_id, ...)` reads `await maparr.episode(episode_id)` and `await maparr.show(doc["show"])`, takes `alt.tvdb.season/episode` and the show's `alt.tvdb.id` / `alt.imdb.id` / `alt.tmdb.id` / `title`, then runs the unchanged manual → `v2` cache → OpenSubtitles path. A document without `alt.tvdb` or a show without `alt.tvdb` → `None` with a log line (never raise). `EpisodeNumbering` no longer appears in this module.
- [ ] Tests updated to the new shapes; `tests/plugins/conftest.py` gains a `maparr_docs()` helper that builds spec-shaped show/episode documents for a small fake show (ids 100..110, `alt.tvdb`, `alt.sonarr.main`) and a `StubMaparr` with the client's method names; whisper-subs tests assert the index-window candidate set and the ids emitted; executor tests assert keys from idents and the derived claimed zero; pipeline tests assert `ClaimUnresolvable` → job `error` and the `claimed_episode_ids` column; refsubs tests keep their OpenSubtitles/cache assertions with the adapter fed by `StubMaparr`; LLM tests assert the `[e<id>]` roster and that a multi-season ref set is no longer dropped.
- [ ] `uv run pytest -q` green, `uv run ruff check .` clean. Commit: `feat(contract): experts emit maparr ids; executor stops normalising`.

### Task 3: Routes — labels from maparr, HumanIdent ids, corpus write

**Files:** modify `src/impostarr/api/routes.py`, `tests/api/test_routes.py`, `tests/api/conftest.py` (or wherever the app fixture lives).

- [ ] `HumanIdent(episode_ids)`; delete `_resolve_human_ident_ids`; `post_verdict` stores `human_ident = {"episode_ids": [...]}` and `claimed_episode_ids` (resolved through `episodes_by_sonarr` at submission time); `_write_phash_corpus_for_verdict(session, file, frame_hash, episode_docs, confidence, source)` mirrors the pipeline writer. (Shipped without that function: with the episode documents in hand it had no work left that `pipeline._write_phash_corpus` wasn't already doing and no use for `file`, so that writer went public as `pipeline.write_phash_corpus` and routes calls it — one writer of `phash_corpus`, not two that drift. Resolution failing is a **409**, and it happens *before* the fenced status transition so a refusal leaves the job untouched.)
- [ ] Labels: `_episode_label_dict` → `label_from_document(doc).as_dict()`; `_series_episodes` → `maparr.episodes_for_show(show_id, specials=True)` where `show_id` comes from `show_by_sonarr(instance, file.series_id)`; `_series_external_ids` → from the show document's `alt` (`tvdb.id`, `imdb.id`, `tmdb.id`, `title`); `_referenced_episode_ids` seeds from the resolved claimed maparr ids, `proposed_action.target_episode_ids`, and `normalized.episode_ids`; `_reference_subtitles` reads `candidate["ident"]["episode_ids"]` directly. `get_job_detail` adds `claimed_episode_ids` and `maparr_show_id`. Queue summaries (`episode_label`, `episode_tvdb_ids`) resolve through `episodes_by_sonarr` with the label fallback `episode <sonarr id>` on failure. Trash rows likewise. (Shipped deviation: `series_episodes` is **no longer re-sorted** by `(season, episode)` — maparr's listing is already aired order, and those numbers are `alt.tvdb` values an episode may not have at all. `external_ids.sonarr_url` stays: maparr has no `titleSlug` and Sonarr's UI has no by-id series route, so `get_job_detail` keeps one `client.series()` GET for that field alone, degrading it to `null` with a WARNING on any Sonarr error.)
- [ ] Tests: verdict with maparr ids; job detail carries `claimed_episode_ids`, labels from the stub documents, `series_episodes` in aired order; queue label fallback when the stub raises `MaparrUnavailable`; corpus row from a human verdict carries `episode_ids` and the snapshot.
- [ ] Green + clean. Commit: `feat(api): labels and human verdicts in maparr ids`.

### Task 4: Web UI

**Files:** modify `web/src/api/types.ts`, `web/src/lib/inspectData.tsx`, `web/src/components/ActionBar.tsx`, `web/src/components/InspectModal.tsx`, and the tests named in the facts (`ActionBar.test.tsx`, `InspectModal.test.tsx`, `lib/inspectData.test.tsx`, `QueueTable.test.tsx` fixtures).

- [ ] `HumanIdent = { episode_ids: number[] }`; `JobDetail` gains `claimed_episode_ids: number[]` and `maparr_show_id: number | null`. Every place that used `file.episode_ids` to find the claimed label uses `claimed_episode_ids`. `leadingEpisodeId` reads `human_ident.episode_ids[0]`. `ActionBar` posts `{episode_ids: [selectedEpisodeId]}`. `EpisodeLabel`, `EpisodeRef`, `formatSeasonEpisode`, `EpisodeCombobox` are unchanged (they already take ids + season/episode from labels).
- [ ] `SeriesExternalIds.sonarr_url` becomes `string | null` (Task 3 made the Sonarr lookup behind it degrade instead of failing the request); `DetailsSection`'s dupe "other file" link must handle `null`.
- [ ] Copy is data: no label strings change.
- [ ] `npm test`, `npm run lint`, `npm run build` green. Then, per CLAUDE.md "Working on the UI": run against the local stack from Task 10 and screenshot the inspect panel; assert with `getBoundingClientRect` that the episode combobox renders the maparr-labelled list and that submitting a verdict sends `episode_ids`. Record measurements in the report.
- [ ] Commit: `feat(web): verdicts and claims in maparr ids`.

### Task 5: Remediation

**Files:** modify `src/impostarr/remediate.py`, `tests/test_remediate.py`.

- [ ] `remap`: for each target maparr id, `doc = await self.maparr.episode(id)`; `sonarr_id = sonarr_episode_id(doc, self.instance_cfg.name)`; any `None` → append log step `remap_refused_no_sonarr_id` with the ids, and return (no Sonarr call). Then the existing logic over Sonarr ids. Staged filename from `label_from_document(doc)` season/episode of the targets. `Remediator.__init__` gains `maparr: MaparrClient`.
- [ ] Docstring: update the module's invariant text (`MUTATING_STEPS` unchanged; the refusal step is non-mutating).
- [ ] Tests: translation happy path (ids → Sonarr ids in the manual import payload), refusal step on a missing `alt.sonarr` entry, staged filename from document numbers.
- [ ] Green + clean. Commit: `feat(remediate): translate maparr targets to Sonarr ids`.

### Task 6: Evaluate harness expectations

**Files:** modify `src/impostarr/evaluate/answers.py`, `src/impostarr/evaluate/cli.py`, `tests/evaluate/test_answers.py` (or the existing answers test file), `tests/evaluate/test_e2e.py`, README "Evaluate harness" section.

- [ ] `Expectation` and `parse_expectation` per Interfaces: accepts `maparr:26`, `maparr:26+27`, `<system>:SxxEyy`, `<system>:SxxEyy-Ezz`; rejects bare `SxxEyy`, `declared:`, and unknown systems (`ValueError` "unresolvable source"). `resolve_expectation(exp, maparr, show_id)` queries `find_episodes({"alt": {system: {"season": S, "episode": E}}}, show_id=show_id)` per episode number; every number must resolve to exactly one document, else `ValueError`.
- [ ] `cli.py`: `preflight` adds a maparr health check (named in the refusal message); the per-file path resolves the claim's show through `show_by_sonarr` and passes `show_id` to `resolve_expectation`.
- [ ] Tests: parsing table; resolution against a stub client; e2e smoke updated for the new claim path.
- [ ] Green + clean. Commit: `feat(evaluate): expectations resolve through maparr`.

### Task 7: Court default document and plugin docs

**Files:** `src/impostarr_court_default/court.yml` (only if any node config references numbering sources — verify; likely none), `docs/scoring.md` (references to `normalize`/numbering), `src/impostarr/plugins/base.py` docstring, `docs/llm-identification.md` (roster line shape).

- [ ] Update every doc mention of `normalize.py`, `ResolvableSource`, `EpisodeNumbering`, `SxxEyy` cache paths and the roster shape to the v2 contract. Grep the three docs and `src/**/*.py` docstrings for those names; the cleanup task greps again.
- [ ] Commit: `docs: expert contract v2`.

### Task 8: refsubs — resources links, gestdown, v3 cache

**Files:** modify `src/impostarr/refsubs.py`, `src/impostarr/config.py` (`RefSubsConfig.providers: list[str] = ["gestdown", "opensubtitles"]`), `examples/impostarr.yml`, `docs/integrations.md` (gestdown section), `tests/test_refsubs.py`.

- [ ] `get()` reads `doc["resources"]["subtitles"]`; providers in `cfg.providers` order; for each provider, each link for the requested language in document order; first verified subtitle wins. gestdown link: GET → `{"episode": {"title"}, "matchingSubtitles": [...]}`; skip when `episode.title` is `N/A` or does not normalise to `episode_title` (title verification, same `_title_tokens` rule as today); choose the first `completed` subtitle; GET `https://api.gestdown.info` + `downloadUri`; no quota. OpenSubtitles link: GET the link URL with the existing auth/pacing; the existing result selection and title verification; quota reservation as today.
- [ ] Cache `v3/<episode_id>/<lang>/<sha256[:16]>.srt`; lookup serves the first file in the directory; `v2` is never read. Manual drop-ins unchanged (keyed by the show's `alt.tvdb.id` and `alt.tvdb` numbers).
- [ ] Module docstring rewritten for the link-driven design; `docs/integrations.md` gets the gestdown facts from `~/ws/maparr/docs/plans/2026-09-03-maparr-v1.md` "Verified facts".
- [ ] Tests: provider order; gestdown title mismatch skipped; `N/A` skipped; OpenSubtitles via link URL; cache hit serves without a request; manual drop-in wins; never raises.
- [ ] Green + clean. Commit: `feat(refsubs): fetch maparr resource links; gestdown first`.

### Task 9: Cleanup — delete numbering code, drop legacy columns, invariant wording

**Files:** delete `src/impostarr/numbering.py`, `src/impostarr/normalize.py`; modify `src/impostarr/candidates.py` (drop `Unnormalizable`, `EpisodeDict` if unused), `src/impostarr/models.py`, new migration `<rev>_drop_phash_numbers.py`, `CLAUDE.md`, `docs/ROADMAP.md`, `docs/BACKLOG.md` (items that name the atlas or `SxxEyy` caches), `tests/test_models.py`, `tests/test_import_order.py`.

- [ ] Migration in SQLite batch mode: drop `phash_corpus.season`, `episodes`, `numbering_source`; set `episode_ids = '[]'` where NULL; make `episode_ids` non-null.
- [ ] `grep -rn "numbering\.\|normalize\.\|ResolvableSource\|EpisodeNumbering\|_season_and_numbers\|SxxEyy" src/ docs/ CLAUDE.md README.md` returns only the spec, the plan, and history docs.
- [ ] CLAUDE.md: the "episode numbering is a type" invariant paragraph becomes the spec § 7 wording; the Plugins section names contract version 2; the Architecture list's `normalize.py` entry is removed and `maparr.py` is added. `docs/ROADMAP.md` § Numbering atlas deleted. (Task 2 already reworded the invariant paragraph and repointed the Architecture entry, because the old text was false once contract v2 landed — this is the wording pass over what it left, not a rewrite from the pre-maparr text.)
- [ ] Nothing migrates legacy `verdicts.human_ident` rows (`{season, episodes, source}`): the conversion needs maparr, which a migration has no access to. Task 3 made `approve_job` refuse them with `409 "verdict predates maparr ids; re-submit the verdict"` — confirm that is still the behaviour after the column drops, and that no migration here tries to convert them.
- [ ] `impostarr/llm/identify.py`: drop the now-dead `roster` parameter from `filter_usable_candidates` and `build_identified_candidates` (both `del roster` today, kept only so Task 2 left the two experts' call sites untouched), and update `impostarr_expert_subs_llm`/`impostarr_expert_transcript_llm` accordingly.
- [ ] `tests/plugins/conftest.py`: remove the `make_series`/`make_episode` aliases (thin wrappers over `maparr_show`/`maparr_episode` whose `season * 1000 + episode` id convention exists only so the LLM-expert suites migrated mechanically in Task 2) and point those suites at the maparr helpers directly.
- [ ] Green + clean. Commit: `chore: remove in-process numbering; maparr is the conversion point`.

### Task 10: Live verification (manual, documented)

**Files:** `docs/local-deployment.md` (gitignored notes).

- [ ] Run maparr locally (`~/ws/maparr`, main instance only, key from 1Password) on port 8585; wait for `health` 200.
- [ ] Run Impostarr locally with an `impostarr.yml` that has `dry_run: true`, `approval_required: true`, the main Sonarr instance, `maparr: {url: http://localhost:8585, api_key: ...}`, refsubs pointed at a scratch `cache_dir`, and a court with whisper-subs only (LLM keys optional). Backfill one American Dad S05 file that is on the read-only media mount. Assert: the job reaches a verdict; `verdicts.claimed_episode_ids` holds maparr ids; the inspect panel shows `S05E16 · Delorean Story-An` from maparr labels; `plugin_results.normalized` carries maparr ids; a `remap` proposal (if any) translates to Sonarr ids in the DRY-RUN log line.
- [ ] Stop maparr; start Impostarr: workers do not start and `/status.maparr.reachable == false`. Start maparr; restart Impostarr: workers start.
- [ ] Record the observed values in `docs/local-deployment.md`.

## Sequencing

1 → 2 → 3 → 4 → 5 → 6 → 7 → 8 → 9 → 10. Task 4 (UI) can run in parallel with 5–7 once 3 is merged into the branch. Task 8 can run in parallel with 5–7.

Task 2 needs the stronger implementer; Tasks 3, 5, 6, 8 the standard one; 1, 4, 7, 9 are mechanical.

## Verification criteria (whole plan)

- `uv run pytest -q`, `uv run ruff check .`, `cd web && npm test && npm run lint && npm run build` all green.
- No `season`/`episodes`/`source` field remains on `CandidateIdent`, `ClaimedIdent`, `HumanIdent`.
- `grep -rn "def normalize\|EpisodeNumbering\|ResolvableSource" src/` is empty after Task 9.
- Live run (Task 10) shows maparr labels in the UI and maparr ids on the verdict row.
- Startup without maparr leaves the worker pool stopped and reports it on `/status`.
