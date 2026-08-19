import { Gavel, Search } from 'lucide-react'
import type { ReactNode } from 'react'
import type { CandidateScore, EpisodeLabel, JobDetail, NodeReportNode, NormalizedCandidate } from '../api/types'
import { formatScore, scoreBandClass } from '../lib/format'
import { normalizedAnnotation } from '../lib/inspectData'
import {
  flattenReport,
  formatCost,
  formatDuration,
  formatModel,
  formatTokens,
  isClaimedKey,
  RULING_GRID_COLUMNS,
  sourceChip,
} from '../lib/rulingTree'
import EpisodeRef from './EpisodeRef'

type Status = NodeReportNode['status']

const STATUS_BOX: Record<Status, string> = {
  ok: 'border-emerald-600 bg-emerald-950/50',
  abstain: 'border-yellow-600 bg-yellow-950/50',
  error: 'border-red-600 bg-red-950/50',
  skipped: 'border-blue-600 bg-blue-950/40',
}

const STATUS_ICON: Record<Status, string> = {
  ok: 'text-emerald-400',
  abstain: 'text-yellow-400',
  error: 'text-red-400',
  skipped: 'text-blue-400',
}

const REASON_COLOR: Record<Exclude<Status, 'ok'>, string> = {
  abstain: 'text-yellow-500',
  error: 'text-red-400',
  skipped: 'text-blue-400',
}

const SOURCE_CHIP_CLASS: Record<'measured' | 'fused' | 'derived', string> = {
  measured: 'bg-sky-950 text-sky-300',
  fused: 'bg-indigo-950 text-indigo-300',
  derived: 'bg-purple-950 text-purple-300',
}

const HEADER_LABELS = ['node', 'candidate', 'conf', 'source', 'evidence', 'time', 'tokens', 'cost', 'model']

/** One `in_series` id resolved to an `EpisodeRef`, or `#<id>` when its
 * label isn't present in `detail.episode_labels`. */
function episodeRefOrRawId(id: number, label: EpisodeLabel | undefined): ReactNode {
  return label ? <EpisodeRef season={label.season} episodes={[{ episode: label.episode, tvdbId: label.tvdb_id }]} /> : `#${id}`
}

/** Renders a candidate key: `in_series` resolves through `episode_labels`
 * (a single `EpisodeRef` when every id shares a season, else comma-separated
 * per-id refs/raw-ids); `cross_series`/`junk` fall back to the shared
 * `normalizedAnnotation` label. */
function renderCandidateKey(key: NormalizedCandidate, detail: JobDetail): ReactNode {
  if (key.kind !== 'in_series') return normalizedAnnotation(key)
  const ids = key.episode_ids
  const labels = ids.map((id) => detail.episode_labels[String(id)])
  if (labels.every((label): label is EpisodeLabel => label != null)) {
    const seasons = new Set(labels.map((label) => label.season))
    if (seasons.size === 1) {
      const first = labels[0]
      return (
        <>
          <EpisodeRef season={first.season} episodes={labels.map((label) => ({ episode: label.episode, tvdbId: label.tvdb_id }))} />
          {first.title && ` — "${first.title}"`}
        </>
      )
    }
  }
  return (
    <>
      {ids.map((id, i) => (
        <span key={id}>
          {i > 0 && ', '}
          {episodeRefOrRawId(id, labels[i])}
        </span>
      ))}
    </>
  )
}

function truncate(text: string, max: number): string {
  return text.length > max ? `${text.slice(0, max)}…` : text
}

function CandidateRow({ score, nodeKind, detail }: { score: CandidateScore; nodeKind: NodeReportNode['kind']; detail: JobDetail }) {
  const claimed = isClaimedKey(score.key, detail.file.episode_ids)
  const chip = sourceChip(nodeKind, score)
  const evidenceEntries = Object.entries(score.evidence)
  return (
    <div style={{ display: 'contents' }} title={JSON.stringify(score.evidence)}>
      <div className="truncate">
        {renderCandidateKey(score.key, detail)}
        {claimed && <span className="ml-1 text-slate-400">(claimed)</span>}
      </div>
      <div className={`text-right ${score.derived ? 'italic text-slate-500' : scoreBandClass(score.confidence)}`}>
        {formatScore(score.confidence)}
      </div>
      <div>
        <span className={`rounded px-1.5 text-[10.5px] ${SOURCE_CHIP_CLASS[chip]}`}>{chip}</span>
      </div>
      <div className="truncate">
        {evidenceEntries.map(([k, v]) => (
          <span key={k} className="mr-1 rounded bg-slate-800 px-1.5 text-[11px] text-slate-400">
            {k}={truncate(JSON.stringify(v), 24)}
          </span>
        ))}
      </div>
    </div>
  )
}

function NodeBand({ node, depth, detail }: { node: NodeReportNode; depth: number; detail: JobDetail }) {
  const Icon = node.kind === 'judge' ? Gavel : Search
  const displayName = node.label ?? node.plugin
  const modelInfo = formatModel(node.stats.provider, node.stats.model)
  return (
    <div
      data-node-path={node.node_path}
      className="mb-2 grid rounded-lg border border-slate-800 bg-slate-900/60 p-2"
      style={{ gridTemplateColumns: RULING_GRID_COLUMNS }}
    >
      <div style={{ gridColumn: 1, paddingLeft: 16 + depth * 40 }} className="flex items-center">
        <span
          className={`inline-flex items-center gap-1.5 whitespace-nowrap rounded-md border px-2.5 py-1.5 text-[13px] ${STATUS_BOX[node.status]}`}
        >
          <Icon size={15} className={STATUS_ICON[node.status]} />
          {displayName}
        </span>
      </div>
      {node.status === 'ok' ? (
        <div style={{ gridColumn: '2 / 6', display: 'grid', gridTemplateColumns: 'subgrid' }}>
          {node.candidates.map((score, i) => (
            <CandidateRow key={i} score={score} nodeKind={node.kind} detail={detail} />
          ))}
        </div>
      ) : (
        <div style={{ gridColumn: '2 / 6' }} className={`flex items-center italic ${REASON_COLOR[node.status]}`}>
          {node.status}: {node.reason ?? '(no reason given)'}
        </div>
      )}
      <div style={{ gridColumn: 6 }} className="flex items-center justify-end text-xs text-slate-400 tabular-nums whitespace-nowrap">
        {formatDuration(node.stats.duration_s)}
      </div>
      <div style={{ gridColumn: 7 }} className="flex items-center justify-end text-xs text-slate-400 tabular-nums whitespace-nowrap">
        {formatTokens(node.stats.tokens_in, node.stats.tokens_out)}
      </div>
      <div style={{ gridColumn: 8 }} className="flex items-center justify-end text-xs text-slate-400 tabular-nums whitespace-nowrap">
        {formatCost(node.stats.cost)}
      </div>
      <div
        style={{ gridColumn: 9 }}
        title={modelInfo.title ?? undefined}
        className="flex items-center text-xs text-slate-400 tabular-nums whitespace-nowrap"
      >
        {modelInfo.text}
      </div>
    </div>
  )
}

function Legend() {
  return (
    <div className="mb-2 flex flex-wrap items-center gap-3 text-[11px] text-slate-400">
      <span className="flex items-center gap-1">
        <span className={`h-2.5 w-2.5 rounded-sm border ${STATUS_BOX.ok}`} /> ok
      </span>
      <span className="flex items-center gap-1">
        <span className={`h-2.5 w-2.5 rounded-sm border ${STATUS_BOX.abstain}`} /> abstain
      </span>
      <span className="flex items-center gap-1">
        <span className={`h-2.5 w-2.5 rounded-sm border ${STATUS_BOX.error}`} /> error
      </span>
      <span className="flex items-center gap-1">
        <span className={`h-2.5 w-2.5 rounded-sm border ${STATUS_BOX.skipped}`} /> skipped
      </span>
      <span>gavel = judge, magnifier = expert</span>
    </div>
  )
}

/** Renders `detail.report_tree` as a shared-grid flowchart: one band per
 * `flattenReport` entry, node status/kind encoded on the node pill,
 * candidate rows resolved through `episode_labels`. Static render only —
 * no edges (Task 3) and no click handling (Task 4); `onSelectEpisode` is
 * accepted now so the contract is stable across those tasks. */
function RulingTreeSection({ detail, onSelectEpisode: _onSelectEpisode }: { detail: JobDetail; onSelectEpisode: (episodeId: number) => void }) {
  if (!detail.report_tree) return null
  const reportTree = detail.report_tree
  const flat = flattenReport(reportTree)
  return (
    <section className="glow-panel rounded-lg p-4">
      <h3 className="mb-2 font-medium text-slate-200">Ruling</h3>
      <Legend />
      <div className="mb-1 grid text-[11px] uppercase text-slate-500" style={{ gridTemplateColumns: RULING_GRID_COLUMNS }}>
        {HEADER_LABELS.map((label) => (
          <span key={label} className={['conf', 'time', 'tokens', 'cost'].includes(label) ? 'text-right' : undefined}>
            {label}
          </span>
        ))}
      </div>
      {flat.map(({ node, depth }) => (
        <NodeBand key={node.node_path} node={node} depth={depth} detail={detail} />
      ))}
    </section>
  )
}

export default RulingTreeSection
