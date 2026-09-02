import { describe, expect, it } from 'vitest'
import type { CandidateScore, EpisodeLabel, NodeReportNode, NormalizedCandidate } from '../api/types'
import {
  candidateEpisodeIds,
  candidateKeyText,
  flattenReport,
  formatCost,
  formatDuration,
  formatModel,
  formatTokens,
  isClaimedKey,
  RULING_GRID_COLUMNS,
  sourceChip,
} from './rulingTree'

const EMPTY_STATS = { duration_s: null, tokens_in: null, tokens_out: null, cost: null, provider: null, model: null, cached: null }

function node(partial: Partial<NodeReportNode> & { node_path: string }): NodeReportNode {
  return {
    label: null,
    plugin: 'plugin-x',
    kind: 'expert',
    status: 'ok',
    candidates: [],
    reason: null,
    children: [],
    stats: EMPTY_STATS,
    ...partial,
  }
}

function score(partial: Partial<CandidateScore> = {}): CandidateScore {
  return {
    key: { kind: 'in_series', episode_ids: [1] },
    confidence: 0.5,
    evidence: {},
    derived: false,
    ...partial,
  }
}

describe('RULING_GRID_COLUMNS', () => {
  it('is the exact shared grid-template-columns string', () => {
    expect(RULING_GRID_COLUMNS).toBe('290px minmax(130px,1fr) 48px 74px minmax(160px,1.3fr) 54px 92px 64px 120px')
  })
})

describe('flattenReport', () => {
  it('walks pre-order with correct depth and parentPath on a 3-level tree', () => {
    const grandchild = node({ node_path: 'root.judge1.expert1', kind: 'expert', plugin: 'grandchild-expert' })
    const childJudge = node({ node_path: 'root.judge1', kind: 'judge', plugin: 'child-judge', children: [grandchild] })
    const leaf2 = node({ node_path: 'root.expert2', kind: 'expert', plugin: 'leaf2' })
    const leaf3 = node({ node_path: 'root.expert3', kind: 'expert', plugin: 'leaf3' })
    const root = node({ node_path: 'root', kind: 'judge', plugin: 'root-judge', children: [childJudge, leaf2, leaf3] })

    const flat = flattenReport(root)

    expect(flat.map((f) => f.node.node_path)).toEqual([
      'root',
      'root.judge1',
      'root.judge1.expert1',
      'root.expert2',
      'root.expert3',
    ])
    expect(flat.map((f) => f.depth)).toEqual([0, 1, 2, 1, 1])
    expect(flat.map((f) => f.parentPath)).toEqual([null, 'root', 'root.judge1', 'root', 'root'])
  })
})

describe('sourceChip', () => {
  it('returns "derived" when score.derived is true, regardless of node kind', () => {
    expect(sourceChip('expert', score({ derived: true }))).toBe('derived')
    expect(sourceChip('judge', score({ derived: true }))).toBe('derived')
  })

  it('returns "measured" for an expert with a non-derived score', () => {
    expect(sourceChip('expert', score({ derived: false }))).toBe('measured')
  })

  it('returns "fused" for a judge with a non-derived score', () => {
    expect(sourceChip('judge', score({ derived: false }))).toBe('fused')
  })
})

describe('isClaimedKey', () => {
  it('is true for in_series with the same ids in the same order', () => {
    const key: NormalizedCandidate = { kind: 'in_series', episode_ids: [1, 2, 3] }
    expect(isClaimedKey(key, [1, 2, 3])).toBe(true)
  })

  it('is true for in_series with the same ids in a different order (set comparison)', () => {
    const key: NormalizedCandidate = { kind: 'in_series', episode_ids: [3, 1, 2] }
    expect(isClaimedKey(key, [1, 2, 3])).toBe(true)
  })

  it('is false when the key is a strict subset of claimedIds', () => {
    const key: NormalizedCandidate = { kind: 'in_series', episode_ids: [1, 2] }
    expect(isClaimedKey(key, [1, 2, 3])).toBe(false)
  })

  it('is false when the key is a strict superset of claimedIds', () => {
    const key: NormalizedCandidate = { kind: 'in_series', episode_ids: [1, 2, 3] }
    expect(isClaimedKey(key, [1, 2])).toBe(false)
  })

  it('is false for cross_series keys', () => {
    const key: NormalizedCandidate = { kind: 'cross_series', external_ids: { tvdb: 42 } }
    expect(isClaimedKey(key, [1, 2, 3])).toBe(false)
  })

  it('is false for junk keys', () => {
    const key: NormalizedCandidate = { kind: 'junk' }
    expect(isClaimedKey(key, [1, 2, 3])).toBe(false)
  })
})

describe('candidateEpisodeIds', () => {
  it('returns episode_ids for in_series', () => {
    expect(candidateEpisodeIds({ kind: 'in_series', episode_ids: [7, 8] })).toEqual([7, 8])
  })

  it('returns null for cross_series', () => {
    expect(candidateEpisodeIds({ kind: 'cross_series', external_ids: {} })).toBeNull()
  })

  it('returns null for junk', () => {
    expect(candidateEpisodeIds({ kind: 'junk' })).toBeNull()
  })
})

describe('candidateKeyText', () => {
  const labels: Record<string, EpisodeLabel> = {
    '100': { id: 100, season: 1, episode: 1, title: 'Pilot', tvdb_id: 1 },
    '200': { id: 200, season: 1, episode: 2, title: 'Second Episode', tvdb_id: 2 },
    '300': { id: 300, season: 2, episode: 1, title: 'S2 opener', tvdb_id: 3 },
  }

  it('renders a single resolved in_series id as "SxxEyy — Title"', () => {
    expect(candidateKeyText({ kind: 'in_series', episode_ids: [100] }, labels)).toBe('S01E01 — "Pilot"')
  })

  it('renders a resolved in_series id with no title as bare "SxxEyy"', () => {
    const noTitle: Record<string, EpisodeLabel> = { '400': { id: 400, season: 1, episode: 4, title: null, tvdb_id: null } }
    expect(candidateKeyText({ kind: 'in_series', episode_ids: [400] }, noTitle)).toBe('S01E04')
  })

  it('combines multiple ids sharing a season into one "SxxEyyEzz — Title"', () => {
    expect(candidateKeyText({ kind: 'in_series', episode_ids: [100, 200] }, labels)).toBe('S01E01E02 — "Pilot"')
  })

  it('comma-joins per-id SxxEyy when ids span different seasons', () => {
    expect(candidateKeyText({ kind: 'in_series', episode_ids: [100, 300] }, labels)).toBe('S01E01, S02E01')
  })

  it('falls back to "#<id>" for an id with no episode_labels entry', () => {
    expect(candidateKeyText({ kind: 'in_series', episode_ids: [999] }, labels)).toBe('#999')
  })

  it('renders "different series" with tvdb/imdb ids for a cross_series key', () => {
    expect(candidateKeyText({ kind: 'cross_series', external_ids: { tvdb: 999, imdb: 'tt123' } }, {})).toBe(
      'different series (tvdb 999, imdb tt123)',
    )
  })

  it('renders bare "different series" for a cross_series key with no known ids', () => {
    expect(candidateKeyText({ kind: 'cross_series', external_ids: {} }, {})).toBe('different series')
  })

  it('renders "no match" for a junk key', () => {
    expect(candidateKeyText({ kind: 'junk' }, {})).toBe('no match')
  })
})

describe('formatDuration', () => {
  it('formats seconds with one decimal place', () => {
    expect(formatDuration(41.34)).toBe('41.3s')
  })

  it('formats null as em dash', () => {
    expect(formatDuration(null)).toBe('—')
  })
})

describe('formatTokens', () => {
  it('formats both null as em dash', () => {
    expect(formatTokens(null, null)).toBe('—')
  })

  it('formats both values under 1000 as plain integers', () => {
    expect(formatTokens(120, 400)).toBe('120 / 400')
  })

  it('formats values >= 1000 as thousands with one decimal and a k suffix', () => {
    expect(formatTokens(14200, 400)).toBe('14.2k / 400')
  })

  it('formats a null side as "?"', () => {
    expect(formatTokens(14200, null)).toBe('14.2k / ?')
    expect(formatTokens(null, 400)).toBe('? / 400')
  })
})

describe('formatCost', () => {
  it('formats cost with four decimal places', () => {
    expect(formatCost(0.0041)).toBe('$0.0041')
  })

  it('formats null as em dash', () => {
    expect(formatCost(null)).toBe('—')
  })
})

describe('formatModel', () => {
  it('returns em dash text and null title when both are null', () => {
    expect(formatModel(null, null)).toEqual({ text: '—', title: null })
  })

  it('returns the model as text with no title when only model is set', () => {
    expect(formatModel(null, 'gpt-4o')).toEqual({ text: 'gpt-4o', title: null })
  })

  it('returns the model as text with a provider·model title when both are set', () => {
    expect(formatModel('openai', 'gpt-4o')).toEqual({ text: 'gpt-4o', title: 'openai·gpt-4o' })
  })

  it('returns the provider as text with no title when only provider is set', () => {
    expect(formatModel('openai', null)).toEqual({ text: 'openai', title: null })
  })
})
