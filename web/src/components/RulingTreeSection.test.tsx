import { render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import type { EpisodeLabel, JobDetail, NodeReportNode } from '../api/types'
import { flattenReport } from '../lib/rulingTree'
import RulingTreeSection from './RulingTreeSection'

const EMPTY_STATS = { duration_s: null, tokens_in: null, tokens_out: null, cost: null, provider: null, model: null }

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
  children: [okExpert, abstainExpert, errorExpert, skippedExpert],
  stats: EMPTY_STATS,
}

const episodeLabels: Record<string, EpisodeLabel> = {
  '100': { id: 100, season: 1, episode: 1, title: 'Pilot', tvdb_id: 378653 },
  '200': { id: 200, season: 1, episode: 2, title: 'Second Episode', tvdb_id: 378654 },
}

function jobDetailFixture(reportTree: NodeReportNode | null): JobDetail {
  return {
    job: { id: 42, status: 'quarantine', attempts: 1, created_at: '2026-08-01T00:00:00Z', updated_at: '2026-08-02T00:00:00Z' },
    instance: 'main',
    external_ids: null,
    file: {
      series_id: 10,
      episode_ids: [100],
      episode_file_id: 555,
      sonarr_path: '/media/Show/Season 01/Show.S01E01.mkv',
      local_path: null,
      size: null,
      content_hash: null,
      quality: null,
      languages: null,
      history_id: null,
      download_id: null,
      source_title: null,
      indexer: null,
      guid: null,
    },
    plugin_results: [],
    verdict: null,
    report_tree: reportTree,
    assets: [],
    episode_labels: episodeLabels,
    series_episodes: [],
    reference_subtitles: [],
    frame_hash_present: false,
    frame_hash: null,
    phash_corpus: null,
  } as JobDetail
}

describe('RulingTreeSection', () => {
  it('returns null when report_tree is null', () => {
    const { container } = render(<RulingTreeSection detail={jobDetailFixture(null)} onSelectEpisode={vi.fn()} />)
    expect(container).toBeEmptyDOMElement()
  })

  it('renders the "Ruling" heading', () => {
    render(<RulingTreeSection detail={jobDetailFixture(rootJudge)} onSelectEpisode={vi.fn()} />)
    expect(screen.getByRole('heading', { name: 'Ruling' })).toBeInTheDocument()
  })

  it('renders all 9 header labels', () => {
    render(<RulingTreeSection detail={jobDetailFixture(rootJudge)} onSelectEpisode={vi.fn()} />)
    for (const label of ['node', 'candidate', 'conf', 'source', 'evidence', 'time', 'tokens', 'cost', 'model']) {
      expect(screen.getByText(label)).toBeInTheDocument()
    }
  })

  it('renders one band per flattenReport entry', () => {
    const detail = jobDetailFixture(rootJudge)
    render(<RulingTreeSection detail={detail} onSelectEpisode={vi.fn()} />)
    const flat = flattenReport(rootJudge)
    for (const { node } of flat) {
      const path = node.node_path
      expect(document.querySelector(`[data-node-path="${path}"]`)).toBeInTheDocument()
    }
    expect(document.querySelectorAll('[data-node-path]')).toHaveLength(flat.length)
  })

  it('renders node display names, label overriding plugin', () => {
    render(<RulingTreeSection detail={jobDetailFixture(rootJudge)} onSelectEpisode={vi.fn()} />)
    // okExpert has a label -> shows label, not plugin name
    expect(screen.getByText('OK Expert')).toBeInTheDocument()
    expect(screen.queryByText('ok-expert-plugin')).not.toBeInTheDocument()
    // root judge has no label -> falls back to plugin name
    expect(screen.getByText('root-judge-plugin')).toBeInTheDocument()
  })

  it('shows a (claimed) marker on the claimed candidate row', () => {
    render(<RulingTreeSection detail={jobDetailFixture(rootJudge)} onSelectEpisode={vi.fn()} />)
    const claimedMarkers = screen.getAllByText('(claimed)')
    expect(claimedMarkers.length).toBeGreaterThan(0)
  })

  it('renders a derived candidate italic with a "derived" source chip', () => {
    render(<RulingTreeSection detail={jobDetailFixture(rootJudge)} onSelectEpisode={vi.fn()} />)
    const derivedChips = screen.getAllByText('derived')
    expect(derivedChips.length).toBeGreaterThan(0)
    // the confidence cell for the derived candidate is italic/slate, not band-coloured
    const confCell = screen.getByText('0.00')
    expect(confCell.className).toContain('italic')
    expect(confCell.className).toContain('text-slate-500')
  })

  it('renders a "measured" source chip for a non-derived expert candidate', () => {
    render(<RulingTreeSection detail={jobDetailFixture(rootJudge)} onSelectEpisode={vi.fn()} />)
    expect(screen.getByText('measured')).toBeInTheDocument()
  })

  it('renders a "fused" source chip for a non-derived judge candidate', () => {
    render(<RulingTreeSection detail={jobDetailFixture(rootJudge)} onSelectEpisode={vi.fn()} />)
    expect(screen.getAllByText('fused').length).toBeGreaterThan(0)
  })

  it('renders abstain/error/skipped reason rows with the right prefix', () => {
    render(<RulingTreeSection detail={jobDetailFixture(rootJudge)} onSelectEpisode={vi.fn()} />)
    expect(screen.getByText('abstain: no subtitle track found')).toBeInTheDocument()
    expect(screen.getByText('error: provider timeout')).toBeInTheDocument()
    expect(screen.getByText('skipped: (no reason given)')).toBeInTheDocument()
  })

  it('renders formatted stats for a node with values, and "—" for a node with null stats', () => {
    render(<RulingTreeSection detail={jobDetailFixture(rootJudge)} onSelectEpisode={vi.fn()} />)
    expect(screen.getByText('41.3s')).toBeInTheDocument()
    expect(screen.getByText('14.2k / 400')).toBeInTheDocument()
    expect(screen.getByText('$0.0041')).toBeInTheDocument()
    expect(screen.getByText('gpt-4o')).toBeInTheDocument()
    // root judge's stats are all null -> em-dashes
    const rootBand = document.querySelector('[data-node-path="root"]')!
    expect(rootBand.textContent).toContain('—')
  })
})
