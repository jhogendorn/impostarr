import { describe, expect, it } from 'vitest'
import type { AlternateCandidate, Candidate } from './inspectData'
import { episodeOptionLabel, describeProposal, hasProposal, proposalTone, defaultExplanation, defaultPreviewEpisodeId, EXPLAINERS, labelledEpisodes, leadingEpisodeId, NO_PROPOSAL_EXPLANATION, pluginReasoning } from './inspectData'
import { jobDetailFixture, jobDetailHumanIdentFixture } from '../components/testFixtures'

const altCandidate: AlternateCandidate = { episodeIds: [200], confidence: 0.468 }

describe('leadingEpisodeId (item 16: claimed-vs-alternate display bug)', () => {
  it('leads with the CLAIMED episode when s_claimed >= s_alt (job 14 case: 0.600 vs 0.468)', () => {
    const job = { ...jobDetailFixture, verdict: { ...jobDetailFixture.verdict!, s_claimed: 0.6, s_alt: 0.468 } }
    expect(leadingEpisodeId(job, [altCandidate])).toBe(job.file.episode_ids[0])
  })

  it('leads with the ALTERNATE candidate when s_alt > s_claimed', () => {
    const job = { ...jobDetailFixture, verdict: { ...jobDetailFixture.verdict!, s_claimed: 0.1, s_alt: 0.9 } }
    expect(leadingEpisodeId(job, [altCandidate])).toBe(200)
  })

  it('leads with the claimed episode when there is no alternate at all', () => {
    const job = { ...jobDetailFixture, verdict: { ...jobDetailFixture.verdict!, s_claimed: 0.3, s_alt: null } }
    expect(leadingEpisodeId(job, [])).toBe(job.file.episode_ids[0])
  })

  it('leads with the claimed episode on an exact tie (s_claimed == s_alt)', () => {
    const job = { ...jobDetailFixture, verdict: { ...jobDetailFixture.verdict!, s_claimed: 0.5, s_alt: 0.5 } }
    expect(leadingEpisodeId(job, [altCandidate])).toBe(job.file.episode_ids[0])
  })

  it('an explicit human is_other override always wins regardless of s_claimed/s_alt', () => {
    expect(leadingEpisodeId(jobDetailHumanIdentFixture, [altCandidate])).toBe(700)
  })

  it('the claimed episode is claimed_episode_ids[0] (maparr id), not file.episode_ids[0] (Sonarr id)', () => {
    const job = { ...jobDetailFixture, claimed_episode_ids: [555], file: { ...jobDetailFixture.file, episode_ids: [100] } }
    expect(leadingEpisodeId(job, [])).toBe(555)
  })
})

describe('pre-v2 human verdict (human_ident without episode_ids)', () => {
  const legacy = {
    ...jobDetailHumanIdentFixture,
    verdict: {
      ...jobDetailHumanIdentFixture.verdict!,
      human_ident: { season: 1, episodes: [2], source: 'tvdb' } as never,
    },
  }

  it('does not throw, and offers no proposal for the ident the backend refuses', () => {
    expect(leadingEpisodeId(legacy, [])).toBe(legacy.claimed_episode_ids[0])
    expect(defaultPreviewEpisodeId(legacy, [])).toBe(legacy.claimed_episode_ids[0])
    expect(describeProposal(legacy)).toBeNull()
    expect(hasProposal(legacy)).toBe(false)
    expect(proposalTone(legacy)).toBeNull()
  })
})

describe('defaultPreviewEpisodeId (item 13 layered on item 16)', () => {
  it('defaults to the claimed episode (no refsubs anywhere) when claimed leads', () => {
    const job = { ...jobDetailFixture, verdict: { ...jobDetailFixture.verdict!, s_claimed: 0.6, s_alt: 0.468 }, reference_subtitles: [] }
    expect(defaultPreviewEpisodeId(job, [altCandidate])).toBe(job.file.episode_ids[0])
  })

  it('defaults to the alternate when it leads AND has cached refsubs', () => {
    const job = {
      ...jobDetailFixture,
      verdict: { ...jobDetailFixture.verdict!, s_claimed: 0.1, s_alt: 0.9 },
      reference_subtitles: [{ label: 'S05E02', language: 'en', cues: [{ start_s: 0, text: 'x' }], episode_ids: [200] }],
    }
    expect(defaultPreviewEpisodeId(job, [altCandidate])).toBe(200)
  })

  it('regression (live job 14): claimed leads (0.6 vs 0.468) but has NO cached refsubs while its alternate does — must still show the CLAIMED episode, not silently swap to the alternate', () => {
    const job = {
      ...jobDetailFixture,
      verdict: { ...jobDetailFixture.verdict!, s_claimed: 0.6, s_alt: 0.468 },
      // claimed episode (100) has no cached track; the alternate (200) does.
      reference_subtitles: [{ label: 'S01E02', language: 'en', cues: [{ start_s: 0, text: 'x' }], episode_ids: [200] }],
    }
    const altWithRefsubs: AlternateCandidate = { episodeIds: [200], confidence: 0.468 }
    expect(defaultPreviewEpisodeId(job, [altWithRefsubs])).toBe(job.file.episode_ids[0])
  })

  it('falls back to a populated refsub track when the leading id (alt) has none cached', () => {
    const job = {
      ...jobDetailFixture,
      verdict: { ...jobDetailFixture.verdict!, s_claimed: 0.1, s_alt: 0.9 },
      reference_subtitles: [{ label: 'S01E01', language: 'en', cues: [{ start_s: 0, text: 'x' }], episode_ids: [100] }],
    }
    // 200 (the leading alt) has no cached refsubs, but 100 (the claimed
    // episode) does — never silently default to an empty view.
    expect(defaultPreviewEpisodeId(job, [altCandidate])).toBe(100)
  })
})

describe('defaultExplanation (item 2: Proposed Action banner second line default)', () => {
  it('reports the Apply Remap explainer when the proposal is a remap', () => {
    expect(defaultExplanation(jobDetailFixture)).toBe(EXPLAINERS.applyRemap)
  })

  it('reports the Trash and Regrab explainer when the proposal is a replace', () => {
    const job = { ...jobDetailFixture, verdict: { ...jobDetailFixture.verdict!, proposed_action: { kind: 'replace' } } }
    expect(defaultExplanation(job)).toBe(EXPLAINERS.trashRegrab)
  })

  it('falls back to the "nothing proposed" copy when there is no proposal', () => {
    const job = { ...jobDetailFixture, verdict: { ...jobDetailFixture.verdict!, proposed_action: null } }
    expect(defaultExplanation(job)).toBe(NO_PROPOSAL_EXPLANATION)
  })
})

describe('pluginReasoning (evidence_quotes fallback for the rebuilt LLM experts)', () => {
  const candidate = (evidence: Record<string, unknown>): Candidate => ({
    confidence: 0.9,
    ident: { series: 'claimed', episode_ids: [999] },
    evidence,
  })

  it('uses evidence.reasoning when present (old plugins/verdicts)', () => {
    expect(pluginReasoning([candidate({ reasoning: 'matches the cold open' })])).toBe(
      'matches the cold open',
    )
  })

  it('falls back to evidence_quotes joined with newlines when reasoning is absent', () => {
    expect(
      pluginReasoning([candidate({ evidence_quotes: ['hello there', 'general kenobi'] })]),
    ).toBe('hello there\ngeneral kenobi')
  })

  it('prefers reasoning over evidence_quotes when both are present', () => {
    expect(
      pluginReasoning([candidate({ reasoning: 'prose wins', evidence_quotes: ['quote'] })]),
    ).toBe('prose wins')
  })

  it('returns null when neither reasoning nor evidence_quotes is present', () => {
    expect(pluginReasoning([candidate({ derived: true })])).toBeNull()
  })

  it('returns null for an empty evidence_quotes array', () => {
    expect(pluginReasoning([candidate({ evidence_quotes: [] })])).toBeNull()
  })
})

describe('labelledEpisodes', () => {
  it('resolves the claimed label from claimed_episode_ids when it differs from file.episode_ids', () => {
    const job = {
      ...jobDetailFixture,
      claimed_episode_ids: [555],
      file: { ...jobDetailFixture.file, episode_ids: [100] },
      episode_labels: { ...jobDetailFixture.episode_labels, '555': { id: 555, season: 3, episode: 9, title: 'Maparr', tvdb_id: null } },
    }
    expect(labelledEpisodes(job).map((l) => l.id)).toEqual([555])
  })
})

describe('episodeOptionLabel', () => {
  it('never prints nulls for a maparr document without alt.tvdb', () => {
    expect(episodeOptionLabel({ id: 9, season: null as never, episode: null as never, title: 'Pilot', tvdb_id: null })).toBe('Pilot')
    expect(episodeOptionLabel({ id: 9, season: null as never, episode: null as never, title: null, tvdb_id: null })).toBe('episode 9')
    expect(episodeOptionLabel({ id: 9, season: 1, episode: 2, title: 'Pilot', tvdb_id: null })).toBe('S01E02 - Pilot')
  })
})
