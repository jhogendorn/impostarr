import { ExternalLink, Gavel, Search } from 'lucide-react'
import { useLayoutEffect, useRef, useState } from 'react'
import type { KeyboardEvent, MouseEvent, ReactNode } from 'react'
import type { CandidateScore, EpisodeLabel, JobDetail, NodeReportNode, NormalizedCandidate } from '../api/types'
import { formatPercent, scoreBandClass } from '../lib/format'
import { normalizedAnnotation } from '../lib/inspectData'
import {
  candidateEpisodeIds,
  candidateKeyText,
  flattenReport,
  formatCost,
  formatDuration,
  formatModel,
  formatTokens,
  RULING_GRID_COLUMNS,
  sourceChip,
  type FlatNode,
} from '../lib/rulingTree'
import EpisodeRef from './EpisodeRef'
import { tvdbEpisodeUrl } from './ExternalLinks'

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

/** TVDB episode URL for an `in_series` key's first id, when that id has a
 * resolved label with a `tvdb_id` — backs the small external-link
 * affordance rendered after the candidate cell's episode reference. */
function firstEpisodeTvdbUrl(key: NormalizedCandidate, detail: JobDetail): string | null {
  if (key.kind !== 'in_series') return null
  const label = detail.episode_labels[String(key.episode_ids[0])]
  return label ? tvdbEpisodeUrl(label.tvdb_id) : null
}

function CandidateRow({
  score,
  nodeKind,
  detail,
  selectedEpisodeId,
  onSelectEpisode,
}: {
  score: CandidateScore
  nodeKind: NodeReportNode['kind']
  detail: JobDetail
  selectedEpisodeId: number | null
  onSelectEpisode: (episodeId: number) => void
}) {
  const chip = sourceChip(nodeKind, score)
  const evidenceEntries = Object.entries(score.evidence)
  const episodeIds = candidateEpisodeIds(score.key)
  const clickable = episodeIds !== null && episodeIds.length > 0
  const selected = episodeIds !== null && selectedEpisodeId !== null && episodeIds.includes(selectedEpisodeId)
  const evidenceTitle = JSON.stringify(score.evidence)
  const candidateTitle = candidateKeyText(score.key, detail.episode_labels)
  // The row wrapper is `display: contents` (no box of its own, so a shared
  // grid can subgrid it) — a background/hover class on it never paints and
  // its `title` tooltip never surfaces, so both live on each cell instead.
  // `group/row` still works for hover because `:hover` bubbles to ancestors
  // regardless of their own display.
  const cellClass = clickable ? 'cursor-pointer group-hover/row:bg-slate-800/50' : 'cursor-default'
  const select = () => onSelectEpisode(episodeIds![0])
  const tvdbUrl = firstEpisodeTvdbUrl(score.key, detail)
  return (
    <div
      style={{ display: 'contents' }}
      className="group/row"
      {...(clickable
        ? {
            // A click that lands on the episode-ref/TVDB-icon <a> inside
            // this cell must only follow that link, not also select the
            // row — the anchor's own navigation is left untouched (no
            // preventDefault) so ctrl/cmd-click and new-tab still work.
            onClick: (e: MouseEvent) => {
              if ((e.target as HTMLElement).closest('a')) return
              select()
            },
            onKeyDown: (e: KeyboardEvent) => {
              if (e.key === 'Enter') select()
              else if (e.key === ' ') {
                e.preventDefault()
                select()
              }
            },
            role: 'button',
            tabIndex: 0,
          }
        : {})}
    >
      <div className={`truncate ${cellClass} ${selected ? 'font-semibold text-indigo-300' : ''}`} title={candidateTitle}>
        {renderCandidateKey(score.key, detail)}
        {tvdbUrl && (
          <a href={tvdbUrl} target="_blank" rel="noreferrer">
            <ExternalLink size={11} className="inline ml-1 text-slate-500 hover:text-indigo-300" />
          </a>
        )}
      </div>
      <div
        className={`text-right ${cellClass} ${score.derived ? 'italic text-slate-500' : scoreBandClass(score.confidence)}`}
      >
        {formatPercent(score.confidence)}
      </div>
      <div className={cellClass}>
        <span className={`rounded px-1.5 ${SOURCE_CHIP_CLASS[chip]}`}>{chip}</span>
      </div>
      <div className={`truncate ${cellClass}`} title={evidenceTitle}>
        {evidenceEntries.map(([k, v]) => (
          <span key={k} className="mr-1 rounded bg-slate-800 px-1.5 text-slate-400" title={`${k}=${JSON.stringify(v)}`}>
            {k}={truncate(JSON.stringify(v), 24)}
          </span>
        ))}
      </div>
    </div>
  )
}

function NodeBand({
  node,
  depth,
  detail,
  registerBox,
  selectedEpisodeId,
  onSelectEpisode,
}: {
  node: NodeReportNode
  depth: number
  detail: JobDetail
  registerBox: (path: string, el: HTMLElement | null) => void
  selectedEpisodeId: number | null
  onSelectEpisode: (episodeId: number) => void
}) {
  const Icon = node.kind === 'judge' ? Gavel : Search
  const displayName = node.label ?? node.plugin
  const modelInfo = formatModel(node.stats.provider, node.stats.model)
  return (
    <div
      data-node-path={node.node_path}
      className="mb-2 grid gap-x-3 rounded-lg border border-slate-800 bg-slate-900/60 p-2"
      style={{ gridTemplateColumns: RULING_GRID_COLUMNS }}
    >
      <div style={{ gridColumn: 1, paddingLeft: 16 + depth * 40 }} className="flex items-start">
        <span
          ref={(el) => registerBox(node.node_path, el)}
          className={`relative z-10 inline-flex items-center gap-1.5 whitespace-nowrap rounded-md border px-2.5 py-1.5 ${STATUS_BOX[node.status]}`}
        >
          <Icon size={15} className={STATUS_ICON[node.status]} />
          {displayName}
        </span>
      </div>
      {node.status === 'ok' ? (
        <div style={{ gridColumn: '2 / 6', display: 'grid', gridTemplateColumns: 'subgrid' }}>
          {node.candidates.map((score, i) => (
            <CandidateRow
              key={i}
              score={score}
              nodeKind={node.kind}
              detail={detail}
              selectedEpisodeId={selectedEpisodeId}
              onSelectEpisode={onSelectEpisode}
            />
          ))}
        </div>
      ) : (
        <div style={{ gridColumn: '2 / 6' }} className={`flex items-center italic ${REASON_COLOR[node.status]}`}>
          {node.status}: {node.reason ?? '(no reason given)'}
        </div>
      )}
      <div style={{ gridColumn: 6 }} className="flex items-start justify-end text-slate-400 tabular-nums whitespace-nowrap">
        {formatDuration(node.stats.duration_s)}
      </div>
      <div style={{ gridColumn: 7 }} className="flex items-start justify-end text-slate-400 tabular-nums whitespace-nowrap">
        {formatTokens(node.stats.tokens_in, node.stats.tokens_out)}
      </div>
      <div style={{ gridColumn: 8 }} className="flex items-start justify-end text-slate-400 tabular-nums whitespace-nowrap">
        {formatCost(node.stats.cost)}
      </div>
      <div
        style={{ gridColumn: 9 }}
        title={modelInfo.title ?? undefined}
        className="flex items-start text-slate-400 tabular-nums whitespace-nowrap"
      >
        {modelInfo.text}
      </div>
    </div>
  )
}

interface Edge {
  d: string
  points: string
}

/** Geometry for one non-root node's edge, anchored on its parent's and its
 * own node-box rects (relative to `container`'s rect). Trunk drops from the
 * parent box's bottom-left (+18px) to the child box's vertical centre, then
 * runs horizontally to 7px short of the child box's left edge, where a
 * right-pointing arrowhead closes the gap. All-zero rects (jsdom) yield a
 * degenerate-but-valid edge at the origin — never NaN. */
function computeEdges(flat: FlatNode[], boxes: Map<string, HTMLElement>, container: HTMLElement): Edge[] {
  const containerRect = container.getBoundingClientRect()
  const edges: Edge[] = []
  for (const { node, parentPath } of flat) {
    if (parentPath === null) continue
    const parentBox = boxes.get(parentPath)
    const childBox = boxes.get(node.node_path)
    if (!parentBox || !childBox) continue
    const p = parentBox.getBoundingClientRect()
    const c = childBox.getBoundingClientRect()
    const tx = p.left - containerRect.left + 18
    const ty = p.bottom - containerRect.top
    const cy = c.top - containerRect.top + c.height / 2
    const cx = c.left - containerRect.left
    edges.push({
      d: `M ${tx},${ty} L ${tx},${cy} L ${cx - 7},${cy}`,
      points: `${cx - 7},${cy - 4} ${cx},${cy} ${cx - 7},${cy + 4}`,
    })
  }
  return edges
}

function Legend() {
  return (
    <div className="mb-2 flex flex-wrap items-center gap-3 text-xs text-slate-400">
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
 * candidate rows resolved through `episode_labels`, and a measured SVG
 * layer drawing one edge per non-root node from its parent's node box to
 * its own. A candidate row whose key resolves to `in_series` episode ids
 * calls `onSelectEpisode` with the first id on click (cross_series/junk
 * rows and reason rows are not clickable). Rows whose candidate episode
 * ids include `selectedEpisodeId` (the RHS preview selection) are
 * highlighted bold/indigo instead of carrying a "(claimed)" text marker. */
function RulingTreeSection({
  detail,
  selectedEpisodeId,
  onSelectEpisode,
}: {
  detail: JobDetail
  selectedEpisodeId: number | null
  onSelectEpisode: (episodeId: number) => void
}) {
  const reportTree = detail.report_tree

  const containerRef = useRef<HTMLDivElement>(null)
  const boxRefs = useRef<Map<string, HTMLElement>>(new Map())
  const [edges, setEdges] = useState<Edge[]>([])
  const [svgSize, setSvgSize] = useState({ width: 0, height: 0 })

  const registerBox = (path: string, el: HTMLElement | null) => {
    if (el) boxRefs.current.set(path, el)
    else boxRefs.current.delete(path)
  }

  useLayoutEffect(() => {
    const container = containerRef.current
    if (!container || !reportTree) return
    const recompute = () => {
      const rect = container.getBoundingClientRect()
      setSvgSize({ width: rect.width, height: rect.height })
      setEdges(computeEdges(flattenReport(reportTree), boxRefs.current, container))
    }
    recompute()
    const observer = new ResizeObserver(recompute)
    observer.observe(container)
    return () => observer.disconnect()
  }, [reportTree])

  if (!reportTree) return null
  const flat = flattenReport(reportTree)

  return (
    <section className="glow-panel rounded-lg p-4">
      <h3 className="mb-2 font-medium text-slate-200">Ruling</h3>
      <Legend />
      <div ref={containerRef} className="relative text-xs">
        <svg
          data-testid="ruling-tree-edges"
          aria-hidden="true"
          className="pointer-events-none absolute left-0 top-0 z-0"
          width={svgSize.width}
          height={svgSize.height}
        >
          {edges.map((edge, i) => (
            <g key={i}>
              <path d={edge.d} stroke="#7ea2f5" strokeWidth={1.5} fill="none" opacity={0.65} />
              <polygon points={edge.points} fill="#7ea2f5" opacity={0.85} />
            </g>
          ))}
        </svg>
        {/* Same horizontal padding + (transparent) border as a NodeBand, so
         * both grids resolve identical fr tracks — without this the header's
         * content box is 18px wider and its labels drift up to 9px off the
         * band columns (invisible to jsdom; caught by scripts/verify-ruling-tree.mjs). */}
        <div
          className="mb-1 grid gap-x-3 border-x border-transparent px-2 uppercase text-slate-500"
          style={{ gridTemplateColumns: RULING_GRID_COLUMNS }}
        >
          {HEADER_LABELS.map((label) => (
            <span key={label} className={['conf', 'time', 'tokens', 'cost'].includes(label) ? 'text-right' : undefined}>
              {label}
            </span>
          ))}
        </div>
        {flat.map(({ node, depth }) => (
          <NodeBand
            key={node.node_path}
            node={node}
            depth={depth}
            detail={detail}
            registerBox={registerBox}
            selectedEpisodeId={selectedEpisodeId}
            onSelectEpisode={onSelectEpisode}
          />
        ))}
      </div>
    </section>
  )
}

export default RulingTreeSection
