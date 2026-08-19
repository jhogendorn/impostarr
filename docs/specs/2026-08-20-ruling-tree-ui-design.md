# Ruling tree in the inspect panel — design

2026-08-20. Agreed via mockup iteration (screenshots in `.superpowers/brainstorm/`,
gitignored; final mockup: `dag-full-stats-v3.html`).

## Problem

The court engine now produces a recursive `NodeReport` ruling (judges with
`children`, experts as leaves), serialized to `verdict.ruling` and delivered to
the UI as `JobDetail.report_tree`. The inspect panel still renders
`detail.plugin_results` — a flat table with no hierarchy, no judge/expert
distinction, no fused-vs-measured provenance. `report_tree` is fully typed in
`web/src/api/types.ts` (`NodeReportNode`) but consumed nowhere.

## Decision

Replace `PluginResultsSection` with a **vertical flowchart + aligned score
table** rendering of `report_tree`. One full-width band per node, ordered by
pre-order tree walk (root judge first). Each band is one row of a single shared
CSS grid, so table columns align down the whole page:

```
node (box) | candidate | conf | source | evidence | time | tokens | cost | model
```

- **Node cell**: a pill box, indented by tree depth. Box colour encodes
  status — green `ok`, yellow `abstain`, red `error`, blue `skipped` — with a
  legend above the chart. A left-side icon encodes kind: gavel = judge,
  magnifier = expert (lucide-react `Gavel` / `Search`, already a dependency).
  Box content never wraps.
- **Edges**: an absolutely-positioned SVG layer over the band backgrounds
  but under the node boxes (svg positioned z-0, boxes `relative z-10` —
  matches the approved mockup's stacking; edges only ever cross the
  column-1 gutter, so nothing readable is ever underneath them). For each
  judge, one trunk drops from the bottom of its box, with an elbow and a
  right-pointing arrowhead into the left edge of each child's box (reads
  "this judge consulted these"). Edge coordinates are **measured** from the
  rendered boxes (refs + `getBoundingClientRect`), recomputed on resize via
  `ResizeObserver` — never hand-placed offsets.
- **Candidate rows** (spanning the candidate→evidence columns, subgrid):
  - candidate: episode label via the existing `inspectData` helpers
    (`SxxEyy — "Title"`), `(claimed)` marker on the claimed key;
    cross-series/junk keys use the existing `_key_repr`-equivalent labels.
  - conf: 2-decimal, colour-graded high/low; derived zeros grey-italic.
  - source chip, deterministic: `derived` when `derived=true`; else
    `measured` on expert nodes; else `fused` on judge nodes. (The mockup's
    `scaled` label was flavour — judges all read `fused`.)
  - evidence: every top-level key of `CandidateScore.evidence` as `k=v`
    chips; values compact-stringified, truncated with full JSON in `title`.
- **Non-ok nodes** have no candidates (model invariant); the `reason` text
  renders across the candidate columns, tinted to match status.
- **Node stat columns** (one value per band, from `NodeStats`): time
  (`duration_s`), tokens (`in/out`), cost, model (provider·model folded, full
  pair on hover). Missing values render `—` so columns stay aligned.

## Interactions

Match the flat table's existing behaviour, wired to the same `InspectModal`
state:

- Click a candidate row → `InspectModal.onSelectEpisode(episodeId)` (first
  episode id for multi-episode candidates), driving `selectedEpisodeId` and
  the RHS "Content Identity" preview.
- Hover a candidate row → row background highlight (local CSS only;
  `hoverKey` is the proposed-action explainer state, not an episode hover).
- Rows for candidates that can't map to an episode (junk/cross-series) are
  not clickable and show `cursor: default`.

## Fallback

`report_tree` is `null` for human-sourced verdicts, pre-DAG rows, and jobs
without a verdict. In that case render the existing flat
`PluginResultsSection` unchanged. The new component fully replaces it only
when a ruling exists.

## Components

```
web/src/components/RulingTreeSection.tsx   — the whole section (grid, bands, edge layer)
web/src/lib/rulingTree.ts                  — pure helpers: flatten(report_tree) →
                                             [{node, depth, parentPath}] pre-order;
                                             source-chip derivation; stat formatting
```

`InspectModal` chooses: `detail.report_tree ? <RulingTreeSection/> :
<PluginResultsSection/>`. `inspectData.tsx` episode-labelling helpers are
reused, not duplicated. No new dependencies.

## Testing

- vitest: `rulingTree.ts` flatten/derivation unit tests; component tests for
  status colours, reason rows, fallback selection, click/hover wiring.
- Per CLAUDE.md UI rules: verify against real data with a Playwright
  screenshot, asserting layout with numbers — column x-positions equal across
  bands, edge trunk x within each judge box's horizontal extent, arrowhead y
  within each child box's vertical extent, `cursor: pointer` on clickable
  rows.

## Out of scope

- Collapsing/expanding subtrees (flat pre-order is fine at current court sizes).
- Rendering `plugin_results` history across reruns; the tree shows the
  canonical ruling only.
- Any backend/API change — the data is already delivered.
