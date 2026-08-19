/** Pure helpers for flattening and formatting a `NodeReportNode` ruling tree
 * (court engine output, `JobDetail.report_tree`) for the ruling-tree UI. */

import type { CandidateScore, EpisodeLabel, NodeReportNode, NormalizedCandidate } from '../api/types'
import { formatSeasonEpisode } from './format'

/** Shared grid-template-columns string for the ruling-tree row layout. */
export const RULING_GRID_COLUMNS =
  '290px minmax(130px,1fr) 48px 74px minmax(160px,1.3fr) 54px 92px 64px 120px'

export interface FlatNode {
  node: NodeReportNode
  depth: number
  parentPath: string | null
}

/** Pre-order flatten of the ruling tree (node before children, children in
 * array order), tracking depth from the root and each node's parent path. */
export function flattenReport(root: NodeReportNode): FlatNode[] {
  const out: FlatNode[] = []
  function walk(node: NodeReportNode, depth: number, parentPath: string | null) {
    out.push({ node, depth, parentPath })
    for (const child of node.children) walk(child, depth + 1, node.node_path)
  }
  walk(root, 0, null)
  return out
}

/** Where a candidate score came from: a derived zero (claimed-key rule), a
 * directly measured expert score, or a judge's fused score. */
export function sourceChip(nodeKind: 'expert' | 'judge', score: CandidateScore): 'derived' | 'measured' | 'fused' {
  if (score.derived) return 'derived'
  return nodeKind === 'expert' ? 'measured' : 'fused'
}

/** True iff `key` is `in_series` and its episode ids equal `claimedIds` as
 * sets (order-insensitive; subset/superset are not equal). */
export function isClaimedKey(key: NormalizedCandidate, claimedIds: number[]): boolean {
  if (key.kind !== 'in_series') return false
  if (key.episode_ids.length !== claimedIds.length) return false
  const claimedSet = new Set(claimedIds)
  return key.episode_ids.every((id) => claimedSet.has(id))
}

/** Episode ids for an `in_series` key, or null for any other candidate kind. */
export function candidateEpisodeIds(key: NormalizedCandidate): number[] | null {
  return key.kind === 'in_series' ? key.episode_ids : null
}

/** Plain-text gist for a `cross_series`/`junk` candidate key, mirroring
 * `inspectData.normalizedAnnotation`'s wording without the JSX/links —
 * used as the candidate cell's `title` (that cell renders
 * `normalizedAnnotation` itself for these kinds). */
function candidateKeyGist(key: NormalizedCandidate): string {
  if (key.kind !== 'cross_series') return 'no match'
  const ids = key.external_ids
  const tvdb = ids.tvdb_id ?? ids.tvdb
  const imdb = ids.imdb_id ?? ids.imdb
  const parts = [tvdb != null && `tvdb ${tvdb}`, imdb != null && `imdb ${imdb}`].filter((p): p is string => !!p)
  return parts.length > 0 ? `different series (${parts.join(', ')})` : 'different series'
}

/** Full plain-text of what the ruling tree's candidate cell displays for
 * `key`, for use as that cell's `title` (it truncates with an ellipsis
 * and needs its own hover text rather than the evidence-cell stopgap it
 * used to share). Mirrors `RulingTreeSection.renderCandidateKey`'s
 * resolution exactly: `in_series` ids resolved through `episodeLabels`
 * (a single "SxxEyy — Title" when every id shares a season and resolves,
 * else comma-joined per-id "SxxEyy"/`#id` fallbacks); `cross_series`/
 * `junk` use the shared gist above. */
export function candidateKeyText(key: NormalizedCandidate, episodeLabels: Record<string, EpisodeLabel>): string {
  if (key.kind !== 'in_series') return candidateKeyGist(key)
  const ids = key.episode_ids
  const labels = ids.map((id) => episodeLabels[String(id)])
  if (labels.every((label): label is EpisodeLabel => label != null)) {
    const seasons = new Set(labels.map((label) => label.season))
    if (seasons.size === 1) {
      const se = formatSeasonEpisode(labels[0].season, labels.map((label) => label.episode))
      return labels[0].title ? `${se} — "${labels[0].title}"` : se
    }
  }
  return ids.map((id, i) => (labels[i] ? formatSeasonEpisode(labels[i].season, [labels[i].episode]) : `#${id}`)).join(', ')
}

export function formatDuration(s: number | null): string {
  return s === null ? '—' : `${s.toFixed(1)}s`
}

function formatTokenCount(n: number): string {
  return n >= 1000 ? `${(n / 1000).toFixed(1)}k` : `${n}`
}

export function formatTokens(tIn: number | null, tOut: number | null): string {
  if (tIn === null && tOut === null) return '—'
  const left = tIn === null ? '?' : formatTokenCount(tIn)
  const right = tOut === null ? '?' : formatTokenCount(tOut)
  return `${left} / ${right}`
}

export function formatCost(cost: number | null): string {
  return cost === null ? '—' : `$${cost.toFixed(4)}`
}

export function formatModel(provider: string | null, model: string | null): { text: string; title: string | null } {
  if (model === null && provider === null) return { text: '—', title: null }
  if (model === null) return { text: provider as string, title: null }
  if (provider === null) return { text: model, title: null }
  return { text: model, title: `${provider}·${model}` }
}
