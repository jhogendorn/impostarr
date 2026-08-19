# Ruling Tree Inspect UI Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Render `JobDetail.report_tree` in the inspect panel as a vertical flowchart with a shared score-table grid, replacing the flat plugin-results table whenever a ruling exists.

**Architecture:** One pure helper module (`rulingTree.ts`) flattens the recursive `NodeReportNode` tree and formats stats; one component (`RulingTreeSection.tsx`) renders bands on a shared CSS grid with a measured SVG edge layer; `InspectModal` picks it over `PluginResultsSection` when `detail.report_tree` is non-null. No backend changes, no new dependencies.

**Tech Stack:** React 19, Tailwind 4, lucide-react (already a dep), vitest + testing-library, Playwright for live verification.

**Spec:** `docs/specs/2026-08-20-ruling-tree-ui-design.md`. Visual reference (local only, gitignored): `.superpowers/brainstorm/61749-1787149319/content/dag-full-stats-v3.html` — open it in a browser if pixel questions come up.

**Branch:** work on `feat/ruling-tree-ui` off `main`.

**Working directory for all commands:** `web/` unless a path says otherwise.

---

## Verified facts (do not re-derive; do not trust memory over these)

- `NodeReportNode`, `CandidateScore`, `NormalizedCandidate`, `NodeStats` are in `web/src/api/types.ts:175-212`. `JobDetail.report_tree: NodeReportNode | null` is at `types.ts:318`.
- Model invariants (backend-enforced): non-`ok` node → `candidates` is `[]`; `skipped` node → `children` is `[]`. A judge and an expert have the same shape; only `kind`/`children` differ.
- `InspectModal.tsx` renders `<PluginResultsSection detail={detail} />` at line 155, inside a block guarded by `detail && selectedEpisodeId !== null`. Episode selection is `onSelectEpisode(episodeId: number)` defined at line ~73 (`setManualSelection` keyed by job id).
- `hoverKey` in `InspectModal` is the proposed-action explainer key. It is NOT episode hover. Do not touch it.
- Existing helpers to reuse, not duplicate:
  - `web/src/lib/format.ts`: `formatScore` (2-decimal), `scoreBandClass` (confidence colour class), `formatSeasonEpisode`.
  - `web/src/lib/inspectData.tsx`: `normalizedAnnotation(entry)` renders a cross_series/junk annotation (accepts the `NormalizedCandidate` shape — it duck-types on `kind`).
  - `web/src/components/EpisodeRef.tsx`: `<EpisodeRef season episodes={[{episode, tvdbId}]}/>` — the ONLY way to render SxxEyy.
  - `detail.episode_labels: Record<string, EpisodeLabel>` (key = String(episode id)) gives `season`/`episode`/`title`/`tvdb_id` for every id in the payload.
  - `detail.file.episode_ids: number[]` is the claimed episode-id set.
- lucide-react icons: `Gavel` (judge), `Search` (expert). Import named from `'lucide-react'`.
- Component tests are colocated (`*.test.tsx`); run one file with `npm test -- src/components/RulingTreeSection.test.tsx`. jsdom does no layout: `getBoundingClientRect()` returns zeros, so edge-geometry assertions belong to the Playwright task only.

## Column grid (single source of truth)

Both the header row and every band use the same `grid-template-columns`; define it ONCE as an exported constant in `rulingTree.ts` (a plain CSS string applied via `style={{gridTemplateColumns: RULING_GRID_COLUMNS}}` — Tailwind can't share an arbitrary value across files):

```
290px minmax(130px,1fr) 48px 74px minmax(160px,1.3fr) 54px 92px 64px 120px
```

Columns: node | candidate | conf | source | evidence | time | tokens | cost | model. Candidate sub-rows span columns 2–5 via a nested grid with `gridTemplateColumns: 'subgrid'` and `gridColumn: '2 / 6'`. Alignment across separate band grids holds because the template has no content-sized tracks.

## Status/type visual encoding (pin these classes)

| status  | band box classes                             | icon colour        |
|---------|----------------------------------------------|--------------------|
| ok      | `border-emerald-600 bg-emerald-950/50`       | `text-emerald-400` |
| abstain | `border-yellow-600 bg-yellow-950/50`         | `text-yellow-400`  |
| error   | `border-red-600 bg-red-950/50`               | `text-red-400`     |
| skipped | `border-blue-600 bg-blue-950/40`             | `text-blue-400`    |

Node box: `inline-flex items-center gap-1.5 whitespace-nowrap rounded-md border px-2.5 py-1.5 text-[13px]`, indented `paddingLeft: 16 + depth * 40` px on its cell. Icon 15×15. A colour legend line renders above the grid (spec: "legend above the chart").

---

### Task 0: Branch + spec read

- [ ] **Step 1:** From repo root: `git checkout -b feat/ruling-tree-ui main`
- [ ] **Step 2:** Read `docs/specs/2026-08-20-ruling-tree-ui-design.md` end to end. It is the acceptance contract for every task below.

### Task 1: `rulingTree.ts` pure helpers

**Files:**
- Create: `web/src/lib/rulingTree.ts`
- Test: `web/src/lib/rulingTree.test.ts`

Interfaces to implement (exact signatures):

```ts
export const RULING_GRID_COLUMNS: string  // the template string above
export interface FlatNode { node: NodeReportNode; depth: number; parentPath: string | null }
export function flattenReport(root: NodeReportNode): FlatNode[]
export function sourceChip(nodeKind: 'expert' | 'judge', score: CandidateScore): 'derived' | 'measured' | 'fused'
export function isClaimedKey(key: NormalizedCandidate, claimedIds: number[]): boolean
export function candidateEpisodeIds(key: NormalizedCandidate): number[] | null
export function formatDuration(s: number | null): string      // '41.3s' (1dp), '—' for null
export function formatTokens(tIn: number | null, tOut: number | null): string  // '14.2k / 0.4k'; '—' when both null; a bare side renders '?' e.g. '14.2k / ?'
export function formatCost(cost: number | null): string       // '$0.0041' (4dp), '—' for null
export function formatModel(provider: string | null, model: string | null): { text: string; title: string | null }
  // model alone → text=model; both → text=model, title='provider·model'; neither → text='—'
```

Behaviours:
- `flattenReport`: pre-order walk (node before children, children in array order). `depth` 0 at root. `parentPath` is the parent's `node_path` (null at root).
- `sourceChip`: `derived` if `score.derived`; else `measured` for experts, `fused` for judges. (Spec: deterministic; no evidence sniffing.)
- `isClaimedKey`: true iff `key.kind === 'in_series'` and its `episode_ids` equal `claimedIds` as sets.
- `candidateEpisodeIds`: `episode_ids` for `in_series`, `null` otherwise.
- Token counts format as thousands with one decimal (`14200 → '14.2k'`), values `< 1000` as plain integers.

- [ ] **Step 1:** Write `rulingTree.test.ts` covering: pre-order order + depths + parentPaths on a 3-level tree (root judge → judge → expert, plus 2 leaf siblings); all three `sourceChip` outcomes; `isClaimedKey` set-equality (order-insensitive, subset ≠ equal, cross_series → false); each formatter's null and non-null cases listed above.
- [ ] **Step 2:** `npm test -- src/lib/rulingTree.test.ts` — expect FAIL (module missing).
- [ ] **Step 3:** Implement `rulingTree.ts` to those signatures/behaviours.
- [ ] **Step 4:** `npm test -- src/lib/rulingTree.test.ts` — expect PASS.
- [ ] **Step 5:** From repo root: `git add web/src/lib/rulingTree.*` then commit `feat(web): ruling-tree flatten + format helpers`.

### Task 2: `RulingTreeSection` static render

**Files:**
- Create: `web/src/components/RulingTreeSection.tsx`
- Test: `web/src/components/RulingTreeSection.test.tsx`

Component contract:

```ts
function RulingTreeSection({ detail, onSelectEpisode }:
  { detail: JobDetail; onSelectEpisode: (episodeId: number) => void }): JSX.Element
```

Caller guarantees `detail.report_tree !== null` (assert via non-null after an early `if (!detail.report_tree) return null` guard — belt and braces, typed narrow).

Render, per the spec's Decision section:
- Section shell matches siblings: `<section className="glow-panel rounded-lg p-4">` with heading `Ruling` (h3, same classes as PluginResultsSection's heading).
- Legend line, then header row (uppercase 11px slate-500 labels: node, candidate, conf, source, evidence, time, tokens, cost, model), then one band per `flattenReport` entry.
- Band: `rounded-lg` dark card (`bg-slate-900/60 border border-slate-800`, `mb-2`), grid per RULING_GRID_COLUMNS.
- Node cell: depth-indented status-coloured box, `Gavel`/`Search` icon by `kind`, node display name = `label ?? plugin`.
- `ok` nodes: one sub-row per `candidates` entry —
  - candidate: `in_series` → `<EpisodeRef>` with per-episode tvdb ids from `episode_labels`, plus ` — "title"` when the label has one, plus `(claimed)` when `isClaimedKey(key, detail.file.episode_ids)`; `cross_series`/`junk` → `normalizedAnnotation(score.key)`.
  - conf: `formatScore(confidence)` coloured by `scoreBandClass(confidence)`; derived scores get `text-slate-500 italic` instead.
  - source: chip from `sourceChip` (`measured` sky tint, `fused` indigo tint, `derived` purple tint; small rounded px-1.5).
  - evidence: one chip per top-level key, `k=v`, `v` = compact `JSON.stringify` truncated at 24 chars with `…`; full `JSON.stringify(evidence)` as the row's `title`.
- non-`ok` nodes: single row spanning columns 2–5, `<status>: <reason ?? '(no reason given)'>`, italic, text colour matching status (yellow/red/blue families above).
- Stat cells (columns 6–9, one per band, right-aligned numerics): `formatDuration(stats.duration_s)`, `formatTokens`, `formatCost`, `formatModel` (render `title` when present).

- [ ] **Step 1:** Write `RulingTreeSection.test.tsx`. Build one fabricated `JobDetail` fixture (helper in the test file) whose `report_tree` has: root ok judge with 2 candidates (one claimed in_series, one non-claimed), a child ok expert (1 measured + 1 derived candidate), an abstain expert with reason, an error expert, a skipped expert, and a cross_series candidate somewhere. Assert: band count = flatten length; node names render; claimed row shows `(claimed)`; derived row has italic class and `derived` chip; abstain/error/skipped rows show `abstain:`/`error:`/`skipped:` prefixed reasons; stats cells show formatted values and `—` for nulls; header labels all present.
- [ ] **Step 2:** `npm test -- src/components/RulingTreeSection.test.tsx` — expect FAIL.
- [ ] **Step 3:** Implement the component (no edge layer yet — next task).
- [ ] **Step 4:** `npm test -- src/components/RulingTreeSection.test.tsx` — expect PASS.
- [ ] **Step 5:** Commit `feat(web): RulingTreeSection static render`.

### Task 3: measured SVG edge layer

**Files:**
- Modify: `web/src/components/RulingTreeSection.tsx`
- Test: extend `web/src/components/RulingTreeSection.test.tsx`

Contract (spec "Edges"): an absolutely-positioned `<svg>` (`pointer-events-none`, behind bands via z-index; boxes `relative z-10`) inside the chart container (`relative`). For every non-root flat node: trunk drops from `(parentBox.left - container.left + 18, parentBox.bottom - container.top)` vertically to the child box's vertical centre, then horizontally to `child.left - 7`, plus a 7px right-pointing arrowhead polygon ending at the child's left edge. Stroke `#7ea2f5` at 0.65 opacity, width 1.5; arrowhead fill same colour 0.85 opacity.

Mechanics:
- Box refs collected in a `useRef<Map<string, HTMLElement>>` keyed by `node_path`; container ref for the chart div.
- Geometry computed in `useLayoutEffect`; recompute on a `ResizeObserver` observing the container (disconnect on cleanup). Store paths in state; render as `<path>`/`<polygon>` elements.
- jsdom yields zero rects — the component must not crash on zeros, and the test asserts structure only: one `path` + one `polygon` per non-root node.

- [ ] **Step 1:** Add the structural test (path/polygon counts; svg has `aria-hidden="true"`). `npm test -- src/components/RulingTreeSection.test.tsx` — expect FAIL.
- [ ] **Step 2:** Implement the edge layer. Expect PASS.
- [ ] **Step 3:** Commit `feat(web): measured SVG edges for ruling tree`.

### Task 4: interactions

**Files:**
- Modify: `web/src/components/RulingTreeSection.tsx`
- Test: extend `web/src/components/RulingTreeSection.test.tsx`

Contract (spec "Interactions"):
- A candidate sub-row whose `candidateEpisodeIds(key)` is non-null and non-empty is clickable: `onClick={() => onSelectEpisode(ids[0])}`, `cursor-pointer`, `role="button"`, hover highlight `hover:bg-slate-800/50`.
- cross_series/junk rows: no onClick, `cursor-default`, no hover class.
- Reason rows and node boxes are not clickable.

- [ ] **Step 1:** Tests: clicking the claimed row calls `onSelectEpisode` with the first episode id (vi.fn spy); the cross_series row has no `role="button"` and no `cursor-pointer` class; clickable rows have `cursor-pointer`. Expect FAIL.
- [ ] **Step 2:** Implement. Expect PASS.
- [ ] **Step 3:** Commit `feat(web): ruling-tree candidate rows drive episode preview`.

### Task 5: `InspectModal` integration + fallback

**Files:**
- Modify: `web/src/components/InspectModal.tsx` (line ~155)
- Test: `web/src/components/InspectModal.test.tsx` (extend existing if present, else create)

Contract (spec "Fallback"): where `<PluginResultsSection detail={detail} />` renders today, render instead:

```tsx
{detail.report_tree ? <RulingTreeSection detail={detail} onSelectEpisode={onSelectEpisode} /> : <PluginResultsSection detail={detail} />}
```

`PluginResultsSection` itself is unchanged.

- [ ] **Step 1:** Tests (mock `getJob` the way the existing InspectModal tests do — read them first): with `report_tree` non-null the `Ruling` heading renders and `Plugin Results` does not; with `report_tree: null` the reverse. Expect FAIL.
- [ ] **Step 2:** Implement the swap. Expect PASS.
- [ ] **Step 3:** Run the whole frontend suite + gates: `npm test`, `npm run lint`, `npm run build`. All must pass.
- [ ] **Step 4:** Commit `feat(web): inspect panel renders ruling tree, flat table as fallback`.

### Task 6: live verification (CLAUDE.md UI rules — numbers, not eyeballs)

**Files:**
- Create: `web/scripts/verify-ruling-tree.mjs` (playwright script; `playwright` is available via `npx playwright`)

Real data: follow `docs/local-deployment.md` (gitignored operator notes — if unreachable in your environment, STOP and report back rather than substituting mocks; the orchestrator will run this task with operator help). Point the Vite dev proxy at the backend, open a job that has a court verdict, open its inspect panel.

The script must assert, printing each measurement:
1. Column alignment: for every band, each grid column's x-position equals the header row's corresponding column x (±1px) — `getBoundingClientRect` on cells.
2. Edges: for every non-root node, the trunk path's x lies within the parent box's horizontal extent, and the arrowhead's y within the child box's vertical extent (parse the `d`/`points` attributes).
3. Every clickable candidate row has `getComputedStyle(...).cursor === 'pointer'`.
4. Clicking a non-claimed clickable row changes the RHS "Content Identity" panel's episode heading.
5. No horizontal overflow: `document.documentElement.scrollWidth <= window.innerWidth` inside the modal's scroll container.
6. Screenshot saved to `web/scripts/out/ruling-tree.png`.

- [ ] **Step 1:** Write and run the script against the live app. Fix whatever it finds; re-run until green.
- [ ] **Step 2:** Report the measurements (not just "passed") in the task summary.
- [ ] **Step 3:** Commit `test(web): live layout verification script for ruling tree` (script only; out/ stays untracked — add `web/scripts/out/` to `.gitignore`).

### Task 7: docs + merge

- [ ] **Step 1:** README: if the inspect panel's plugin-results table is described anywhere (`grep -n "Plugin Results" README.md`), update the wording to the ruling tree + fallback. If absent, skip.
- [ ] **Step 2:** From repo root: full backend suite untouched-but-verify `uv run pytest -q` (should be unaffected; must stay green).
- [ ] **Step 3:** Merge: `git checkout main && git merge --no-ff feat/ruling-tree-ui -m "Merge feat/ruling-tree-ui: inspect panel renders the court ruling as a flowchart"`.

---

## Self-review notes

- Spec coverage: Decision→Tasks 2–3, Interactions→Task 4, Fallback→Task 5, Components→Tasks 1–2, Testing→every task's TDD steps + Task 6, Out-of-scope respected (no collapse, no rerun history, no backend change).
- The `scaled` chip from the mockup is deliberately absent (spec self-review made chips deterministic: derived/measured/fused).
- `formatPercent` (flat table) vs `formatScore` (tree): intentional — the mockup showed 2-decimal fractions and the spec pins that.
