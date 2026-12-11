import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
import type { EpisodeLabel, JobDetail, NodeReportNode } from '../api/types'
import { flattenReport } from '../lib/rulingTree'
import RulingTreeSection from './RulingTreeSection'
import { jobDetailFixture } from './testFixtures'

const EMPTY_STATS = { duration_s: null, tokens_in: null, tokens_out: null, cost: null, provider: null, model: null, cached: null }

const okExpert: NodeReportNode = {
  node_path: 'root.ok-expert',
  label: 'OK Expert',
  plugin: 'ok-expert-plugin',
  kind: 'expert',
  status: 'ok',
  candidates: [
    {
      key: { kind: 'in_series', episode_ids: [200] },
      confidence: 0.7,
      evidence: { hint: 'strong match', score: 0.7 },
      derived: false,
    },
    {
      key: { kind: 'in_series', episode_ids: [100] },
      confidence: 0.0,
      evidence: { claimed: true },
      derived: true,
    },
  ],
  reason: null,
  children: [],
  stats: {
    duration_s: 41.34,
    tokens_in: 14200,
    tokens_out: 400,
    cost: 0.0041,
    provider: 'openai',
    model: 'gpt-4o',
    cached: null,
  },
}

const abstainExpert: NodeReportNode = {
  node_path: 'root.abstain-expert',
  label: null,
  plugin: 'abstain-expert-plugin',
  kind: 'expert',
  status: 'abstain',
  candidates: [],
  reason: 'no subtitle track found',
  children: [],
  stats: EMPTY_STATS,
}

const errorExpert: NodeReportNode = {
  node_path: 'root.error-expert',
  label: null,
  plugin: 'error-expert-plugin',
  kind: 'expert',
  status: 'error',
  candidates: [],
  reason: 'provider timeout',
  children: [],
  stats: EMPTY_STATS,
}

const skippedExpert: NodeReportNode = {
  node_path: 'root.skipped-expert',
  label: null,
  plugin: 'skipped-expert-plugin',
  kind: 'expert',
  status: 'skipped',
  candidates: [],
  reason: null,
  children: [],
  stats: EMPTY_STATS,
}

/** Two ids ([100, 300]) sharing a season, both present in `episodeLabels` —
 * exercises the "shared season" combined-EpisodeRef branch of
 * `renderCandidateKey`. */
const multiEpisodeExpert: NodeReportNode = {
  node_path: 'root.multi-episode-expert',
  label: 'Multi Episode Expert',
  plugin: 'multi-episode-expert-plugin',
  kind: 'expert',
  status: 'ok',
  candidates: [{ key: { kind: 'in_series', episode_ids: [100, 300] }, confidence: 0.6, evidence: {}, derived: false }],
  reason: null,
  children: [],
  stats: EMPTY_STATS,
}

/** A single id (999) with no `episodeLabels` entry at all — exercises the
 * missing-label `#<id>` fallback branch of `renderCandidateKey`. */
const missingLabelExpert: NodeReportNode = {
  node_path: 'root.missing-label-expert',
  label: 'Missing Label Expert',
  plugin: 'missing-label-expert-plugin',
  kind: 'expert',
  status: 'ok',
  candidates: [{ key: { kind: 'in_series', episode_ids: [999] }, confidence: 0.4, evidence: {}, derived: false }],
  reason: null,
  children: [],
  stats: EMPTY_STATS,
}

const rootJudge: NodeReportNode = {
  node_path: 'root',
  label: null,
  plugin: 'root-judge-plugin',
  kind: 'judge',
  status: 'ok',
  candidates: [
    { key: { kind: 'in_series', episode_ids: [100] }, confidence: 0.9, evidence: {}, derived: false },
    { key: { kind: 'in_series', episode_ids: [200] }, confidence: 0.3, evidence: {}, derived: false },
    {
      key: { kind: 'cross_series', external_ids: { tvdb: 999 } },
      confidence: 0.05,
      evidence: {},
      derived: false,
    },
  ],
  reason: null,
  children: [okExpert, abstainExpert, errorExpert, skippedExpert, multiEpisodeExpert, missingLabelExpert],
  stats: EMPTY_STATS,
}

const episodeLabels: Record<string, EpisodeLabel> = {
  '100': { id: 100, season: 1, episode: 1, title: 'Pilot', tvdb_id: 378653 },
  '200': { id: 200, season: 1, episode: 2, title: 'Second Episode', tvdb_id: 378654 },
  '300': { id: 300, season: 1, episode: 3, title: 'Third Episode', tvdb_id: 378655 },
}

function buildDetail(reportTree: NodeReportNode | null): JobDetail {
  return {
    ...jobDetailFixture,
    report_tree: reportTree,
    episode_labels: episodeLabels,
    file: { ...jobDetailFixture.file, episode_ids: [100] },
  }
}

describe('RulingTreeSection', () => {
  it('returns null when report_tree is null', () => {
    const { container } = render(<RulingTreeSection detail={buildDetail(null)} selectedEpisodeId={null} onSelectEpisode={vi.fn()} />)
    expect(container).toBeEmptyDOMElement()
  })

  it('renders the "Ruling" heading', () => {
    render(<RulingTreeSection detail={buildDetail(rootJudge)} selectedEpisodeId={null} onSelectEpisode={vi.fn()} />)
    expect(screen.getByRole('heading', { name: 'Ruling' })).toBeInTheDocument()
  })

  it('renders all 9 header labels', () => {
    render(<RulingTreeSection detail={buildDetail(rootJudge)} selectedEpisodeId={null} onSelectEpisode={vi.fn()} />)
    for (const label of ['node', 'candidate', 'conf', 'source', 'evidence', 'time', 'tokens', 'cost', 'model']) {
      expect(screen.getByText(label)).toBeInTheDocument()
    }
  })

  it('renders one band per flattenReport entry', () => {
    const detail = buildDetail(rootJudge)
    render(<RulingTreeSection detail={detail} selectedEpisodeId={null} onSelectEpisode={vi.fn()} />)
    const flat = flattenReport(rootJudge)
    for (const { node } of flat) {
      const path = node.node_path
      expect(document.querySelector(`[data-node-path="${path}"]`)).toBeInTheDocument()
    }
    expect(document.querySelectorAll('[data-node-path]')).toHaveLength(flat.length)
  })

  it('renders node display names, label overriding plugin', () => {
    render(<RulingTreeSection detail={buildDetail(rootJudge)} selectedEpisodeId={null} onSelectEpisode={vi.fn()} />)
    // okExpert has a label -> shows label, not plugin name
    expect(screen.getByText('OK Expert')).toBeInTheDocument()
    expect(screen.queryByText('ok-expert-plugin')).not.toBeInTheDocument()
    // root judge has no label -> falls back to plugin name
    expect(screen.getByText('root-judge-plugin')).toBeInTheDocument()
  })

  it('bolds and colours the candidate cell(s) whose episode ids include selectedEpisodeId', () => {
    render(<RulingTreeSection detail={buildDetail(rootJudge)} selectedEpisodeId={100} onSelectEpisode={vi.fn()} />)
    const band = document.querySelector<HTMLElement>('[data-node-path="root.ok-expert"]')!
    const selectedCell = within(band).getByTitle('S01E01 — "Pilot"')
    expect(selectedCell.className).toContain('font-semibold')
    expect(selectedCell.className).toContain('text-indigo-300')
    // the other candidate in the same band (episode 200) is not selected
    const otherCell = within(band).getByTitle('S01E02 — "Second Episode"')
    expect(otherCell.className).not.toContain('font-semibold')
    expect(otherCell.className).not.toContain('text-indigo-300')
  })

  it('does not highlight any row when selectedEpisodeId is null', () => {
    render(<RulingTreeSection detail={buildDetail(rootJudge)} selectedEpisodeId={null} onSelectEpisode={vi.fn()} />)
    const band = document.querySelector<HTMLElement>('[data-node-path="root.ok-expert"]')!
    const cell = within(band).getByTitle('S01E01 — "Pilot"')
    expect(cell.className).not.toContain('font-semibold')
    expect(cell.className).not.toContain('text-indigo-300')
  })

  it('moves the highlight to the row matching a different selectedEpisodeId', () => {
    render(<RulingTreeSection detail={buildDetail(rootJudge)} selectedEpisodeId={200} onSelectEpisode={vi.fn()} />)
    const band = document.querySelector<HTMLElement>('[data-node-path="root.ok-expert"]')!
    const nowSelected = within(band).getByTitle('S01E02 — "Second Episode"')
    expect(nowSelected.className).toContain('font-semibold')
    expect(nowSelected.className).toContain('text-indigo-300')
    const noLongerSelected = within(band).getByTitle('S01E01 — "Pilot"')
    expect(noLongerSelected.className).not.toContain('font-semibold')
    expect(noLongerSelected.className).not.toContain('text-indigo-300')
  })

  it('renders a derived candidate italic with a "derived" source chip', () => {
    render(<RulingTreeSection detail={buildDetail(rootJudge)} selectedEpisodeId={null} onSelectEpisode={vi.fn()} />)
    const derivedChips = screen.getAllByText('derived')
    expect(derivedChips.length).toBeGreaterThan(0)
    // the confidence cell for the derived candidate is italic/slate, not band-coloured
    const confCell = screen.getByText('0%')
    expect(confCell.className).toContain('italic')
    expect(confCell.className).toContain('text-slate-500')
  })

  it('renders a "measured" source chip for a non-derived expert candidate', () => {
    render(<RulingTreeSection detail={buildDetail(rootJudge)} selectedEpisodeId={null} onSelectEpisode={vi.fn()} />)
    const band = document.querySelector<HTMLElement>('[data-node-path="root.ok-expert"]')!
    expect(within(band).getByText('measured')).toBeInTheDocument()
  })

  it('renders a "fused" source chip for a non-derived judge candidate', () => {
    render(<RulingTreeSection detail={buildDetail(rootJudge)} selectedEpisodeId={null} onSelectEpisode={vi.fn()} />)
    expect(screen.getAllByText('fused').length).toBeGreaterThan(0)
  })

  it('renders abstain/error/skipped reason rows with the right prefix', () => {
    render(<RulingTreeSection detail={buildDetail(rootJudge)} selectedEpisodeId={null} onSelectEpisode={vi.fn()} />)
    expect(screen.getByText('abstain: no subtitle track found')).toBeInTheDocument()
    expect(screen.getByText('error: provider timeout')).toBeInTheDocument()
    expect(screen.getByText('skipped: (no reason given)')).toBeInTheDocument()
  })

  it('renders formatted stats for a node with values, and "—" for a node with null stats', () => {
    render(<RulingTreeSection detail={buildDetail(rootJudge)} selectedEpisodeId={null} onSelectEpisode={vi.fn()} />)
    expect(screen.getByText('41.3s')).toBeInTheDocument()
    expect(screen.getByText('14.2k / 400')).toBeInTheDocument()
    expect(screen.getByText('$0.0041')).toBeInTheDocument()
    expect(screen.getByText('gpt-4o')).toBeInTheDocument()
    // root judge's stats are all null -> em-dashes
    const rootBand = document.querySelector('[data-node-path="root"]')!
    expect(rootBand.textContent).toContain('—')
  })

  it('renders a single combined SxxEyyEzz reference for a multi-id in_series candidate sharing a season', () => {
    render(<RulingTreeSection detail={buildDetail(rootJudge)} selectedEpisodeId={null} onSelectEpisode={vi.fn()} />)
    const band = document.querySelector<HTMLElement>('[data-node-path="root.multi-episode-expert"]')!
    // one combined reference: a single "S01" prefix immediately followed by
    // both episode segments, not two separate "S01Exx" refs joined by ", "
    expect(band.textContent).toContain('S01E01E03')
    expect(band.textContent).not.toContain(',')
    expect(within(band).getByRole('link', { name: 'E01' })).toBeInTheDocument()
    expect(within(band).getByRole('link', { name: 'E03' })).toBeInTheDocument()
  })

  it('renders the raw #<id> text for an in_series candidate id with no episode_labels entry', () => {
    render(<RulingTreeSection detail={buildDetail(rootJudge)} selectedEpisodeId={null} onSelectEpisode={vi.fn()} />)
    const band = document.querySelector<HTMLElement>('[data-node-path="root.missing-label-expert"]')!
    expect(within(band).getByText('#999')).toBeInTheDocument()
  })

  it('renders a measured SVG edge layer with one path+polygon per non-root node', () => {
    const { container } = render(<RulingTreeSection detail={buildDetail(rootJudge)} selectedEpisodeId={null} onSelectEpisode={vi.fn()} />)
    const flat = flattenReport(rootJudge)
    const nonRootCount = flat.length - 1
    const svg = container.querySelector('svg[data-testid="ruling-tree-edges"]')!
    expect(svg).toBeInTheDocument()
    expect(svg.getAttribute('aria-hidden')).toBe('true')
    expect(svg.getAttribute('class')).toContain('pointer-events-none')
    expect(svg.querySelectorAll('path')).toHaveLength(nonRootCount)
    expect(svg.querySelectorAll('polygon')).toHaveLength(nonRootCount)
  })

  it('calls onSelectEpisode with the first episode id when clicking the claimed candidate row', async () => {
    const user = userEvent.setup()
    const onSelectEpisode = vi.fn()
    render(<RulingTreeSection detail={buildDetail(rootJudge)} selectedEpisodeId={null} onSelectEpisode={onSelectEpisode} />)
    const band = document.querySelector<HTMLElement>('[data-node-path="root.ok-expert"]')!
    // the claimed row is the derived candidate with episode_ids [100]
    const row = within(band).getByTitle('S01E01 — "Pilot"').closest('[role="button"]')!
    await user.click(row)
    expect(onSelectEpisode).toHaveBeenCalledWith(100)
  })

  it('calls onSelectEpisode with the first id (100) when clicking a multi-episode candidate row', async () => {
    const user = userEvent.setup()
    const onSelectEpisode = vi.fn()
    render(<RulingTreeSection detail={buildDetail(rootJudge)} selectedEpisodeId={null} onSelectEpisode={onSelectEpisode} />)
    const band = document.querySelector<HTMLElement>('[data-node-path="root.multi-episode-expert"]')!
    const row = within(band).getByRole('button')
    await user.click(row)
    expect(onSelectEpisode).toHaveBeenCalledWith(100)
  })

  it('does not make the cross_series row clickable', () => {
    render(<RulingTreeSection detail={buildDetail(rootJudge)} selectedEpisodeId={null} onSelectEpisode={vi.fn()} />)
    const band = document.querySelector<HTMLElement>('[data-node-path="root"]')!
    const cell = within(band).getByText('different series').closest('div[title]')!
    const wrapper = cell.parentElement!
    expect(wrapper.getAttribute('role')).not.toBe('button')
    expect(wrapper).not.toHaveAttribute('tabindex')
    expect(cell.className).toContain('cursor-default')
    expect(cell.className).not.toContain('cursor-pointer')
  })

  it('gives clickable candidate row cells a cursor-pointer and hover class', () => {
    render(<RulingTreeSection detail={buildDetail(rootJudge)} selectedEpisodeId={null} onSelectEpisode={vi.fn()} />)
    const band = document.querySelector<HTMLElement>('[data-node-path="root.ok-expert"]')!
    const rows = within(band).getAllByRole('button')
    expect(rows.length).toBeGreaterThan(0)
    for (const row of rows) {
      const cells = Array.from(row.children) as HTMLElement[]
      expect(cells.length).toBeGreaterThan(0)
      for (const cell of cells) {
        expect(cell.className).toContain('cursor-pointer')
        expect(cell.className).toContain('group-hover/row:bg-slate-800/50')
      }
    }
  })

  it('gives clickable rows tabIndex 0 and leaves non-clickable rows untabbable', () => {
    render(<RulingTreeSection detail={buildDetail(rootJudge)} selectedEpisodeId={null} onSelectEpisode={vi.fn()} />)
    const okBand = document.querySelector<HTMLElement>('[data-node-path="root.ok-expert"]')!
    const clickableRow = within(okBand).getAllByRole('button')[0]
    expect(clickableRow).toHaveAttribute('tabindex', '0')

    const rootBand = document.querySelector<HTMLElement>('[data-node-path="root"]')!
    const nonClickableWrapper = within(rootBand).getByText('different series').closest('div[title]')!.parentElement!
    expect(nonClickableWrapper).not.toHaveAttribute('tabindex')
  })

  it('top-aligns the node cell and the four stat cells instead of centering them', () => {
    render(<RulingTreeSection detail={buildDetail(rootJudge)} selectedEpisodeId={null} onSelectEpisode={vi.fn()} />)
    const band = document.querySelector<HTMLElement>('[data-node-path="root.ok-expert"]')!
    const cells = Array.from(band.children) as HTMLElement[]
    // gridColumn 1 (node) plus the four stat cells (6-9): time, tokens, cost, model
    const topAligned = [cells[0], cells[2], cells[3], cells[4], cells[5]]
    for (const cell of topAligned) {
      expect(cell.className).toContain('items-start')
      expect(cell.className).not.toContain('items-center')
    }
  })

  it('gives the candidate cell its own plain-text title, not the evidence JSON', () => {
    render(<RulingTreeSection detail={buildDetail(rootJudge)} selectedEpisodeId={null} onSelectEpisode={vi.fn()} />)
    const band = document.querySelector<HTMLElement>('[data-node-path="root.ok-expert"]')!
    // OK Expert's claimed candidate: key { in_series, episode_ids: [100] } -> label 100 is "Pilot"
    const cell = within(band).getByTitle('S01E01 — "Pilot"')
    expect(cell.getAttribute('title')).toBe('S01E01 — "Pilot"')
  })

  it('gives the candidate cell a raw #<id> title when the episode has no label', () => {
    render(<RulingTreeSection detail={buildDetail(rootJudge)} selectedEpisodeId={null} onSelectEpisode={vi.fn()} />)
    const band = document.querySelector<HTMLElement>('[data-node-path="root.missing-label-expert"]')!
    const cell = within(band).getByText('#999').closest('div[title]')!
    expect(cell.getAttribute('title')).toBe('#999')
  })

  it('gives the candidate cell a "different series" title for a cross_series key', () => {
    render(<RulingTreeSection detail={buildDetail(rootJudge)} selectedEpisodeId={null} onSelectEpisode={vi.fn()} />)
    const band = document.querySelector<HTMLElement>('[data-node-path="root"]')!
    const cell = within(band).getByText('different series').closest('div[title]')!
    expect(cell.getAttribute('title')).toBe('different series (tvdb 999)')
  })

  it('gives each evidence chip its own untruncated k=value title', () => {
    render(<RulingTreeSection detail={buildDetail(rootJudge)} selectedEpisodeId={null} onSelectEpisode={vi.fn()} />)
    const band = document.querySelector<HTMLElement>('[data-node-path="root.ok-expert"]')!
    const chip = within(band).getByText('hint="strong match"')
    expect(chip.getAttribute('title')).toBe('hint="strong match"')
  })

  it('removes the title attribute from the conf and source cells', () => {
    render(<RulingTreeSection detail={buildDetail(rootJudge)} selectedEpisodeId={null} onSelectEpisode={vi.fn()} />)
    const band = document.querySelector<HTMLElement>('[data-node-path="root.ok-expert"]')!
    const confCell = within(band).getByText('70%')
    expect(confCell).not.toHaveAttribute('title')
    const sourceChipEl = within(band).getByText('measured')
    expect(sourceChipEl.parentElement).not.toHaveAttribute('title')
  })

  it('renders a TVDB external-link icon anchor for an in_series candidate whose first episode has a tvdb_id', () => {
    render(<RulingTreeSection detail={buildDetail(rootJudge)} selectedEpisodeId={null} onSelectEpisode={vi.fn()} />)
    const band = document.querySelector<HTMLElement>('[data-node-path="root.ok-expert"]')!
    // claimed candidate: episode_ids [100] -> episodeLabels['100'].tvdb_id 378653
    const cell = within(band).getByTitle('S01E01 — "Pilot"')
    const icon = cell.querySelector('a[target="_blank"]')!
    expect(icon).toBeInTheDocument()
    expect(icon.getAttribute('href')).toBe('https://thetvdb.com/dereferrer/episode/378653')
    expect(icon.getAttribute('rel')).toBe('noreferrer')
  })

  it('does not render a TVDB icon for an in_series candidate with no episode_labels entry', () => {
    render(<RulingTreeSection detail={buildDetail(rootJudge)} selectedEpisodeId={null} onSelectEpisode={vi.fn()} />)
    const band = document.querySelector<HTMLElement>('[data-node-path="root.missing-label-expert"]')!
    const cell = within(band).getByText('#999').closest('div[title]')!
    expect(cell.querySelector('a[target="_blank"]')).not.toBeInTheDocument()
  })

  it('does not call onSelectEpisode when clicking an anchor inside a clickable row', async () => {
    const user = userEvent.setup()
    const onSelectEpisode = vi.fn()
    render(<RulingTreeSection detail={buildDetail(rootJudge)} selectedEpisodeId={null} onSelectEpisode={onSelectEpisode} />)
    const band = document.querySelector<HTMLElement>('[data-node-path="root.ok-expert"]')!
    const cell = within(band).getByTitle('S01E01 — "Pilot"')
    const link = cell.querySelector('a')!
    await user.click(link)
    expect(onSelectEpisode).not.toHaveBeenCalled()
  })

  it('still calls onSelectEpisode when clicking a non-anchor part of a clickable row', async () => {
    const user = userEvent.setup()
    const onSelectEpisode = vi.fn()
    render(<RulingTreeSection detail={buildDetail(rootJudge)} selectedEpisodeId={null} onSelectEpisode={onSelectEpisode} />)
    const band = document.querySelector<HTMLElement>('[data-node-path="root.ok-expert"]')!
    const cell = within(band).getByTitle('S01E01 — "Pilot"')
    await user.click(cell)
    expect(onSelectEpisode).toHaveBeenCalledWith(100)
  })

  it('fires onSelectEpisode on Enter and Space keydown of a clickable row', async () => {
    const user = userEvent.setup()
    const onSelectEpisode = vi.fn()
    render(<RulingTreeSection detail={buildDetail(rootJudge)} selectedEpisodeId={null} onSelectEpisode={onSelectEpisode} />)
    const band = document.querySelector<HTMLElement>('[data-node-path="root.ok-expert"]')!
    const row = within(band).getByTitle('S01E01 — "Pilot"').closest('[role="button"]') as HTMLElement
    row.focus()

    await user.keyboard('{Enter}')
    expect(onSelectEpisode).toHaveBeenCalledWith(100)

    onSelectEpisode.mockClear()
    await user.keyboard(' ')
    expect(onSelectEpisode).toHaveBeenCalledWith(100)
  })

  it('renders gate and check nodes carrying report-level evidence', () => {
    const gate: NodeReportNode = {
      ...abstainExpert, node_path: 'court[0].hears[1]', label: 'verify', plugin: 'gate', kind: 'judge',
      reason: 'gated: claimed 0.42 < 0.8', evidence: { gated: { confidence: 0.42, pass_above: 0.8, pass_below: null } },
    }
    const check: NodeReportNode = {
      ...okExpert, node_path: 'court[0].hears[2]', label: null, plugin: 'check', kind: 'judge',
      evidence: { checked: { candidate: [200], checker_confidence: 0.6, verdict: 'corroborated' } },
    }
    render(<RulingTreeSection detail={buildDetail({ ...rootJudge, children: [gate, check] })} selectedEpisodeId={null} onSelectEpisode={vi.fn()} />)
    expect(screen.getByText('verify')).toBeInTheDocument()
    expect(screen.getByText('check')).toBeInTheDocument()
  })
})
