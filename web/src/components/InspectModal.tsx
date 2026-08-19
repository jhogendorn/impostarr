import { useEffect, useMemo, useState } from 'react'
import { Dialog, DialogBackdrop, DialogPanel, DialogTitle } from '@headlessui/react'
import { getJob } from '../api/client'
import type { JobDetail } from '../api/types'
import { collectAlternates, defaultPreviewEpisodeId } from '../lib/inspectData'
import ActionBar from './ActionBar'
import ComparisonSection from './ComparisonSection'
import DatapackSection from './DatapackSection'
import DetailsSection from './DetailsSection'
import PluginResultsSection from './PluginResultsSection'
import ProposedActionBanner from './ProposedActionBanner'
import RulingTreeSection from './RulingTreeSection'

interface InspectModalProps {
  jobId: number | null
  open: boolean
  onClose: () => void
  onChanged: () => void
  dryRun?: boolean
}

/** Inspect panel v4. Content order: (A) proposed-action banner — ALWAYS
 * renders now, even with no proposal (item 5); (B) action bar, whose
 * Apply Remap combobox+confirm-button is the single control for
 * previewing/performing a remap (item 1) — both sticky at the top
 * together; (C) two-column comparison (Sonarr-label/Content-Identity
 * columns, confidence badge, timeline scrubber moved inside the LHS
 * column below Framegrabs — item 4); (D) the court ruling tree
 * (`RulingTreeSection`) when `detail.report_tree` is present, else the flat
 * plugin-results table (`PluginResultsSection`) as a fallback for jobs
 * ruled before the tree existed; (E) details
 * (fingerprint/probe/remediation log as labelled subsections — item 8);
 * (F) debug datapack. The pre-v3 filename/title/subtitle header row and
 * the "Identification" sentence section are deleted outright — the LHS
 * column's own header/ident rows inside (C) carry that identity
 * information instead (DB links now inline title chips, item 14). A
 * visually-hidden DialogTitle is kept purely for assistive-tech labelling
 * of the dialog itself. `dryRun` is accepted for API-compatibility with
 * existing callers but has no rendering effect — the plain-language
 * dry-run outcome sentence it used to drive was part of the deleted
 * "Identification" section.
 *
 * `selectedEpisodeId` (the Apply Remap preview / RHS "Content Identity"
 * target) is owned here, not by ActionBar or ComparisonSection — they're
 * siblings that both need it (ActionBar's combobox sets it, both it and
 * ComparisonSection's RhsPanel/badge read it), so it's lifted to their
 * common parent. Defaults via `defaultPreviewEpisodeId`, which itself
 * leads with whichever of claimed-vs-alternate is scoring higher (item
 * 16 — previously always defaulted to the top plugin-suggested
 * alternate even when the claimed episode scored higher). */
function InspectModal({ jobId, open, onClose, onChanged }: InspectModalProps) {
  const [detail, setDetail] = useState<JobDetail | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  // Apply Remap's preview selection (item 1) — shared by ActionBar's
  // combobox and the RHS "Content Identity" preview, lifted here since
  // ActionBar and ComparisonSection are siblings. Keyed by job id so a
  // manual pick doesn't leak across jobs; otherwise falls back to
  // `defaultPreviewEpisodeId` (items 13 + 16) recomputed fresh each render.
  const [manualSelection, setManualSelection] = useState<{ jobId: number; episodeId: number } | null>(null)
  // Which action's explainer the Proposed Action banner's second line shows
  // (item 2) — lifted here since ActionBar (whose buttons set it on
  // hover/focus) and ProposedActionBanner (which reads it) are siblings.
  const [hoverKey, setHoverKey] = useState<string | null>(null)

  const labelledIds = useMemo(() => new Set(detail?.file.episode_ids ?? []), [detail])
  const candidates = useMemo(() => (detail ? collectAlternates(detail, labelledIds) : []), [detail, labelledIds])
  const allEpisodes = useMemo(
    () => (detail ? [...(detail.series_episodes ?? [])].sort((a, b) => a.season - b.season || a.episode - b.episode) : []),
    [detail],
  )
  const selectedEpisodeId = detail
    ? manualSelection && manualSelection.jobId === detail.job.id
      ? manualSelection.episodeId
      : defaultPreviewEpisodeId(detail, candidates)
    : null
  function onSelectEpisode(episodeId: number) {
    if (detail) setManualSelection({ jobId: detail.job.id, episodeId })
  }

  useEffect(() => {
    if (!open || jobId === null) {
      setDetail(null)
      return
    }
    let cancelled = false
    setDetail(null)
    setLoading(true)
    setError(null)
    getJob(jobId)
      .then((data) => {
        if (!cancelled) setDetail(data)
      })
      .catch((err) => {
        if (!cancelled) setError(err instanceof Error ? err.message : String(err))
      })
      .finally(() => {
        if (!cancelled) setLoading(false)
      })
    return () => {
      cancelled = true
    }
  }, [open, jobId])

  function handleChanged() {
    onChanged()
    if (jobId !== null) {
      getJob(jobId)
        .then(setDetail)
        .catch(() => {})
    }
  }

  return (
    <Dialog open={open} onClose={onClose} className="relative z-50">
      <DialogBackdrop className="fixed inset-0 bg-black/70" />
      <div className="fixed inset-0 flex items-center justify-center p-4">
        <DialogPanel className="glow-elevated relative flex max-h-[85vh] w-[90vw] max-w-7xl flex-col overflow-hidden rounded-lg bg-slate-900 text-slate-100">
          <DialogTitle className="sr-only">{`Job #${jobId} inspect panel`}</DialogTitle>

          {/* Positioned against DialogPanel itself (not the sticky header
           * below, which is only a scrolling child) so the inset reads
           * against the modal's own top-right corner and radius, and
           * z-30 so it stays above the sticky header's z-20 rather than
           * scrolling as part of the banner row. */}
          <button
            type="button"
            aria-label="Close"
            onClick={onClose}
            className="absolute right-3 top-3 z-30 flex h-8 w-8 items-center justify-center rounded-lg text-slate-400 hover:bg-slate-800 hover:text-slate-200"
          >
            ✕
          </button>

          {/* Scroll container is a separate element from the rounded,
           * clipping DialogPanel above: `position: sticky` combined with
           * `border-radius` + `overflow-auto` on the *same* element is a
           * known browser quirk that throws off the sticky offset
           * calculation, leaving a gap the scrolling content bleeds through
           * above the "stuck" header. Splitting the clip (DialogPanel,
           * overflow-hidden + rounded-lg, not scrolling) from the scroll
           * (this div, overflow-y-auto, square) fixes it — DialogPanel's
           * own clip still rounds this div's contents, including the
           * sticky header once it reaches the top. */}
          <div className="min-h-0 flex-1 overflow-y-auto">
            {/* Sections A + B share this sticky header. No horizontal/top
             * padding on the scroll container above means this can sit
             * flush against the scrollport's real top edge — no
             * negative-margin bleed trick needed. pt-6 matches px-6 so the
             * gap from the modal's top edge to the banner reads the same as
             * the side gaps (previously pt-4, visibly tighter than px-6). */}
            <div className="sticky top-0 z-20 border-b border-slate-800 bg-slate-900 px-6 pb-4 pt-6">
              {/* Sections A (banner) + B (action bar) now share one
               * bordered/glow section (item 3) instead of two separate
               * blocks. pr-10 clears the close button pinned to the
               * DialogPanel corner above — kept on the banner's own line
               * only (not the whole section) so ActionBar's row keeps its
               * full width. */}
              <div className="glow-panel rounded-lg p-4">
                <div className="pr-10">{detail && <ProposedActionBanner job={detail} hoverKey={hoverKey} />}</div>
                {detail && selectedEpisodeId !== null && (
                  <ActionBar
                    job={detail}
                    onChanged={handleChanged}
                    selectedEpisodeId={selectedEpisodeId}
                    onSelectEpisode={onSelectEpisode}
                    candidates={candidates}
                    allEpisodes={allEpisodes}
                    hoverKey={hoverKey}
                    setHoverKey={setHoverKey}
                  />
                )}
              </div>
            </div>

            <div className="px-6 pb-6">
              {loading && <p className="mt-4 text-sm text-slate-400">Loading…</p>}
              {error && <p className="mt-4 text-sm text-red-400">{error}</p>}

              {detail && selectedEpisodeId !== null && (
                <div className="mt-6 space-y-6 text-sm">
                  <ComparisonSection detail={detail} selectedEpisodeId={selectedEpisodeId} candidates={candidates} />
                  {detail.report_tree ? (
                    <RulingTreeSection detail={detail} selectedEpisodeId={selectedEpisodeId} onSelectEpisode={onSelectEpisode} />
                  ) : (
                    <PluginResultsSection detail={detail} />
                  )}
                  <DetailsSection detail={detail} />
                  <DatapackSection jobId={detail.job.id} />
                </div>
              )}
            </div>
          </div>
        </DialogPanel>
      </div>
    </Dialog>
  )
}

export default InspectModal
