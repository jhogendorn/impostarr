import { useEffect, useState } from 'react'
import { parkJob, postVerdict, replaceJob, rerunJob, unparkJob } from '../api/client'
import type { InstanceSummary, JobStatus, JobSummary, QueuePage, QueueSortField, SortDir } from '../api/types'
import { ACTION_ICON, ACTION_LABEL, ACTION_TONE, type ActionKey } from '../lib/actionIcons'
import { formatPercent, pathBasename, relativeTime, scoreBandClass } from '../lib/format'
import { REIDENTIFY_STATUSES, VERDICT_STATUSES } from './ActionBar'
import IconButton from './IconButton'

const PAGE_SIZE_OPTIONS = [25, 50, 100, 200] as const

// 'reidentify' (not 'rerun') per the panel-wide Rerun->Reidentify rename —
// the underlying client fn (`rerunJob`, hitting the unrenamed
// `/jobs/{id}/rerun` endpoint) keeps its name; only user-facing copy/keys
// tied to display change. markCorrect/trashRegrab/ignoreMismatch match
// ActionBar's hoverKey/ActionKey names so the icon/tone/label lookups
// (`ACTION_ICON`/`ACTION_TONE`/`ACTION_LABEL`) are shared, not re-authored.
type BulkAction = 'reidentify' | 'markCorrect' | 'trashRegrab' | 'ignoreMismatch' | 'park' | 'unpark'

const BULK_ACTION_FNS: Record<BulkAction, (id: number) => Promise<unknown>> = {
  reidentify: rerunJob,
  markCorrect: (id) => postVerdict(id, { verdict: 'is_claimed' }),
  trashRegrab: replaceJob,
  ignoreMismatch: (id) => postVerdict(id, { verdict: 'ignore' }),
  park: parkJob,
  unpark: unparkJob,
}

const BULK_ACTION_LABELS: Record<BulkAction, string> = {
  reidentify: ACTION_LABEL.reidentify,
  markCorrect: ACTION_LABEL.markCorrect,
  trashRegrab: ACTION_LABEL.trashRegrab,
  ignoreMismatch: ACTION_LABEL.ignoreMismatch,
  park: 'Park',
  unpark: 'Unpark',
}

// Only the six backlog-item-8 actions have an assigned icon; Park/Unpark
// keep their existing text-only rendering (no icon in the backlog table).
const BULK_ACTION_ICON: Partial<Record<BulkAction, ActionKey>> = {
  reidentify: 'reidentify',
  markCorrect: 'markCorrect',
  trashRegrab: 'trashRegrab',
  ignoreMismatch: 'ignoreMismatch',
}

function isEligible(action: BulkAction, status: JobStatus): boolean {
  if (action === 'reidentify') return REIDENTIFY_STATUSES.has(status)
  if (action === 'markCorrect' || action === 'trashRegrab' || action === 'ignoreMismatch') {
    return VERDICT_STATUSES.has(status)
  }
  if (action === 'park') return status === 'pending'
  return status === 'hold' // unpark
}

interface RowActionsProps {
  job: JobSummary
  onChanged: () => void
}

/** Contextual per-row action buttons, same eligibility rules as ActionBar's
 * controls in the inspect modal. Icon-only per backlog item 8 (aria-label +
 * tooltip + focus ring via IconButton) for the six actions with an assigned
 * icon; Park/Unpark keep the pre-existing text buttons since the backlog
 * doesn't assign them one. Dismiss and Apply Remap are NOT included here —
 * their eligibility (`hasProposal`) and target-episode data only exist on
 * the full `JobDetail` fetched for the inspect panel, not on the queue
 * list's `JobSummary` rows. No Inspect button here — the row itself is
 * already a click target for that. */
function RowActions({ job, onChanged }: RowActionsProps) {
  const [pending, setPending] = useState(false)

  async function run(action: () => Promise<unknown>) {
    setPending(true)
    try {
      await action()
      onChanged()
    } catch (err) {
      console.error('row action failed', err)
    } finally {
      setPending(false)
    }
  }

  const buttonClass =
    'rounded border border-slate-700 px-2 py-1 text-xs text-slate-300 hover:bg-slate-700 disabled:cursor-not-allowed disabled:opacity-40'

  return (
    <div className="flex flex-wrap items-center gap-1" onClick={(e) => e.stopPropagation()}>
      {VERDICT_STATUSES.has(job.status) && (
        <>
          <IconButton
            label={ACTION_LABEL.markCorrect}
            icon={ACTION_ICON.markCorrect}
            tone={ACTION_TONE.markCorrect}
            disabled={pending}
            onClick={() => void run(() => postVerdict(job.job_id, { verdict: 'is_claimed' }))}
          />
          <IconButton
            label={ACTION_LABEL.trashRegrab}
            icon={ACTION_ICON.trashRegrab}
            tone={ACTION_TONE.trashRegrab}
            disabled={pending}
            onClick={() => void run(() => replaceJob(job.job_id))}
          />
          <IconButton
            label={ACTION_LABEL.ignoreMismatch}
            icon={ACTION_ICON.ignoreMismatch}
            tone={ACTION_TONE.ignoreMismatch}
            disabled={pending}
            onClick={() => void run(() => postVerdict(job.job_id, { verdict: 'ignore' }))}
          />
        </>
      )}
      {REIDENTIFY_STATUSES.has(job.status) && (
        <IconButton
          label={ACTION_LABEL.reidentify}
          icon={ACTION_ICON.reidentify}
          tone={ACTION_TONE.reidentify}
          disabled={pending}
          onClick={() => void run(() => rerunJob(job.job_id))}
        />
      )}
      {job.status === 'pending' && (
        <button type="button" disabled={pending} className={buttonClass} onClick={() => void run(() => parkJob(job.job_id))}>
          Park
        </button>
      )}
      {job.status === 'hold' && (
        <button type="button" disabled={pending} className={buttonClass} onClick={() => void run(() => unparkJob(job.job_id))}>
          Unpark
        </button>
      )}
    </div>
  )
}

interface SortableThProps {
  field: QueueSortField
  label: string
  sortField: QueueSortField
  sortDir: SortDir
  onSortChange: (field: QueueSortField, dir: SortDir) => void
}

/** A clickable column header (item 18): the ENTIRE `<th>` is the click
 * target (the inner button fills it edge-to-edge, padding moved onto the
 * button rather than the th) — not just the label glyph, so a click
 * anywhere in the header cell registers. `cursor-pointer` sits on the
 * `<th>` itself (not just a descendant) since `cursor` doesn't inherit
 * from a child up to its parent — a hover/computed-style check against
 * the th needs it set there directly. Click cycles asc/desc when it's
 * already the active sort field, or switches to this field (defaulting
 * to desc) when it isn't. The active field gets a bright accent ▲/▼ and
 * `aria-sort`; inactive sortable columns get an always-visible (if dim)
 * neutral ⇅ so it reads as clickable before the first click, not just
 * after. */
function SortableTh({ field, label, sortField, sortDir, onSortChange }: SortableThProps) {
  const active = field === sortField
  return (
    <th
      className="cursor-pointer p-0 hover:bg-slate-800/60"
      aria-sort={active ? (sortDir === 'asc' ? 'ascending' : 'descending') : 'none'}
    >
      <button
        type="button"
        onClick={() => onSortChange(field, active ? (sortDir === 'asc' ? 'desc' : 'asc') : 'desc')}
        className="flex w-full items-center gap-1 px-3 py-2 text-left uppercase tracking-wide text-slate-500 hover:text-slate-300"
      >
        {label}
        <span className={active ? 'text-indigo-400 font-bold' : 'text-slate-500'}>
          {active ? (sortDir === 'asc' ? '▲' : '▼') : '⇅'}
        </span>
      </button>
    </th>
  )
}

interface QueueTableProps {
  page: QueuePage | null
  pageIndex: number
  pageSize: number
  onPageChange: (pageIndex: number) => void
  onPageSizeChange: (pageSize: number) => void
  onInspect: (jobId: number) => void
  instances: InstanceSummary[]
  selectedInstance: string | undefined
  onInstanceChange: (instance: string | undefined) => void
  sortField: QueueSortField
  sortDir: SortDir
  onSortChange: (field: QueueSortField, dir: SortDir) => void
  onChanged: () => void
}

/** Paged rows for the active queue tab. Data + paging/filter-by-instance/sort
 * state owned by the parent (App), which refetches on change and on
 * debounced SSE `job_update` events. Free-text filtering, row selection, and
 * bulk actions are client-local to this component. */
function QueueTable({
  page,
  pageIndex,
  pageSize,
  onPageChange,
  onPageSizeChange,
  onInspect,
  instances,
  selectedInstance,
  onInstanceChange,
  sortField,
  sortDir,
  onSortChange,
  onChanged,
}: QueueTableProps) {
  const [filterText, setFilterText] = useState('')
  const [selected, setSelected] = useState<Set<number>>(new Set())
  const [bulkProgress, setBulkProgress] = useState<{ action: BulkAction; done: number; total: number } | null>(null)
  const [bulkErrors, setBulkErrors] = useState<string[]>([])

  // A freshly-fetched page is a new object identity — reset selection so
  // stale row ids from a previous page/tab/filter don't linger selected.
  useEffect(() => {
    setSelected(new Set())
  }, [page])

  const allItems = page?.items ?? []
  const total = page?.total ?? 0
  const rangeStart = total === 0 ? 0 : (pageIndex - 1) * pageSize + 1
  const hasNext = pageIndex * pageSize < total
  const lastPage = Math.max(1, Math.ceil(total / pageSize))

  const needle = filterText.trim().toLowerCase()
  const items = needle
    ? allItems.filter(
        (job) =>
          job.file.sonarr_path.toLowerCase().includes(needle) || String(job.file.series_id).includes(needle),
      )
    : allItems

  function toggleRow(jobId: number) {
    setSelected((prev) => {
      const next = new Set(prev)
      if (next.has(jobId)) next.delete(jobId)
      else next.add(jobId)
      return next
    })
  }

  function toggleAll() {
    setSelected((prev) => (prev.size === items.length ? new Set() : new Set(items.map((job) => job.job_id))))
  }

  async function runBulk(action: BulkAction) {
    const eligible = items.filter((job) => selected.has(job.job_id) && isEligible(action, job.status))
    if (eligible.length === 0) return
    setBulkErrors([])
    setBulkProgress({ action, done: 0, total: eligible.length })
    const fn = BULK_ACTION_FNS[action]
    const errors: string[] = []
    for (const job of eligible) {
      try {
        await fn(job.job_id)
      } catch (err) {
        errors.push(`job ${job.job_id}: ${err instanceof Error ? err.message : String(err)}`)
      }
      setBulkProgress((prev) => (prev ? { ...prev, done: prev.done + 1 } : prev))
    }
    setBulkProgress(null)
    setBulkErrors(errors)
    setSelected(new Set())
    onChanged()
  }

  const selectedJobs = items.filter((job) => selected.has(job.job_id))

  return (
    <div className="px-6 py-4">
      <div className="mb-3 flex flex-wrap items-center gap-3">
        {instances.length > 1 && (
          <select
            aria-label="Instance"
            value={selectedInstance ?? ''}
            onChange={(e) => onInstanceChange(e.target.value || undefined)}
            className="rounded border border-slate-700 bg-slate-800 px-2 py-1 text-sm text-slate-200"
          >
            <option value="">All instances</option>
            {instances.map((instance) => (
              <option key={instance.name} value={instance.name}>
                {instance.name}
              </option>
            ))}
          </select>
        )}
        <input
          type="text"
          value={filterText}
          onChange={(e) => setFilterText(e.target.value)}
          placeholder="Filter by path or series id…"
          className="min-w-56 flex-1 rounded border border-slate-700 bg-slate-800 px-2 py-1 text-sm text-slate-200 placeholder:text-slate-500"
        />
      </div>

      {/* Fixed-height slot, always rendered — its contents (below) appear
       * only when something is selected, but the slot itself never does,
       * so selecting/deselecting rows causes zero vertical layout shift. */}
      <div
        role="group"
        aria-label="Bulk actions"
        className={`mb-3 flex h-10 flex-wrap items-center gap-3 rounded-lg px-3 text-sm text-slate-200 ${
          selected.size > 0 ? 'glow-live bg-indigo-500/10 py-2' : ''
        }`}
      >
        {selected.size > 0 && (
          <>
            <span>{selected.size} selected</span>
            {(['markCorrect', 'trashRegrab', 'ignoreMismatch', 'reidentify', 'park', 'unpark'] as const).map((action) => {
              const eligibleCount = selectedJobs.filter((job) => isEligible(action, job.status)).length
              const iconKey = BULK_ACTION_ICON[action]
              const Icon = iconKey ? ACTION_ICON[iconKey] : null
              return (
                <button
                  key={action}
                  type="button"
                  disabled={eligibleCount === 0 || bulkProgress !== null}
                  onClick={() => void runBulk(action)}
                  className="inline-flex items-center gap-1 rounded border border-slate-700 bg-slate-800 px-2 py-1 text-xs text-slate-200 hover:bg-slate-700 disabled:cursor-not-allowed disabled:opacity-40"
                >
                  {Icon && <Icon aria-hidden="true" className="h-3.5 w-3.5" />}
                  {BULK_ACTION_LABELS[action]} ({eligibleCount})
                </button>
              )
            })}
            {bulkProgress && (
              <span className="text-xs text-slate-400">
                {BULK_ACTION_LABELS[bulkProgress.action]}ing {bulkProgress.done}/{bulkProgress.total}…
              </span>
            )}
          </>
        )}
      </div>
      {bulkErrors.length > 0 && (
        <div className="mb-3 rounded-lg border border-red-500/30 bg-red-500/10 px-3 py-2 text-sm text-red-400">
          {bulkErrors.map((message) => (
            <p key={message}>{message}</p>
          ))}
        </div>
      )}

      <table className="w-full border-separate border-spacing-y-1 text-left text-sm">
        <thead>
          <tr className="text-xs uppercase tracking-wide text-slate-500">
            <th className="px-3 py-1" />
            {/* Spans exactly the Series+Episode(s) pair below — the
             * Sonarr-CLAIMED identity (item 17/18). */}
            <th className="px-3 py-1" colSpan={2}>
              Labelled episode
            </th>
            <th className="px-3 py-1" colSpan={5} />
          </tr>
          <tr className="text-xs uppercase tracking-wide text-slate-500">
            <th className="px-3 py-2">
              <input
                type="checkbox"
                aria-label="Select all"
                checked={items.length > 0 && selected.size === items.length}
                disabled={items.length === 0}
                onChange={toggleAll}
                onClick={(e) => e.stopPropagation()}
                className="h-4 w-4 cursor-pointer accent-indigo-500 disabled:cursor-not-allowed disabled:opacity-40"
              />
            </th>
            <SortableTh field="series" label="Series" sortField={sortField} sortDir={sortDir} onSortChange={onSortChange} />
            <SortableTh field="episode" label="Episode(s)" sortField={sortField} sortDir={sortDir} onSortChange={onSortChange} />
            <SortableTh field="file" label="File" sortField={sortField} sortDir={sortDir} onSortChange={onSortChange} />
            <SortableTh field="instance" label="Instance" sortField={sortField} sortDir={sortDir} onSortChange={onSortChange} />
            <SortableTh field="confidence" label="Confidence" sortField={sortField} sortDir={sortDir} onSortChange={onSortChange} />
            <SortableTh field="updated_at" label="Updated" sortField={sortField} sortDir={sortDir} onSortChange={onSortChange} />
            <th className="px-3 py-2">Actions</th>
          </tr>
        </thead>
        <tbody>
          {items.map((job) => {
            const score = job.verdict?.s_claimed ?? null
            return (
              <tr
                key={job.job_id}
                onClick={() => onInspect(job.job_id)}
                className="cursor-pointer rounded-lg bg-slate-800/60 hover:bg-slate-800"
              >
                <td className="rounded-l-lg px-3 py-2" onClick={(e) => e.stopPropagation()}>
                  <input
                    type="checkbox"
                    aria-label={`Select job ${job.job_id}`}
                    checked={selected.has(job.job_id)}
                    onChange={() => toggleRow(job.job_id)}
                    onClick={(e) => e.stopPropagation()}
                    className="h-4 w-4 cursor-pointer accent-indigo-500"
                  />
                </td>
                <td className="px-3 py-2 text-slate-200">{job.file.series_title ?? `Series ${job.file.series_id}`}</td>
                <td className="px-3 py-2 text-slate-400">
                  {job.file.episode_label ? (
                    job.file.episode_tvdb_ids?.[0] != null ? (
                      <a
                        href={`https://thetvdb.com/dereferrer/episode/${job.file.episode_tvdb_ids[0]}`}
                        target="_blank"
                        rel="noreferrer"
                        onClick={(e) => e.stopPropagation()}
                        className="underline decoration-dotted decoration-slate-600 underline-offset-2 hover:text-indigo-300 hover:decoration-indigo-400"
                      >
                        {job.file.episode_label}
                      </a>
                    ) : (
                      job.file.episode_label
                    )
                  ) : (
                    job.file.episode_ids.join(', ')
                  )}
                </td>
                <td className="px-3 py-2 text-slate-400">{pathBasename(job.file.sonarr_path)}</td>
                <td className="px-3 py-2 text-slate-400">{job.instance ?? '—'}</td>
                <td className="px-3 py-2">
                  <span
                    className={`rounded border px-1.5 py-0.5 text-xs font-medium ${scoreBandClass(score)}`}
                  >
                    {formatPercent(score)}
                  </span>
                </td>
                <td className="px-3 py-2 text-slate-500">{relativeTime(job.updated_at)}</td>
                <td className="rounded-r-lg px-3 py-2">
                  <RowActions job={job} onChanged={onChanged} />
                </td>
              </tr>
            )
          })}
        </tbody>
      </table>
      {items.length === 0 && <p className="px-3 py-6 text-sm text-slate-500">No jobs in this queue.</p>}

      <div className="mt-3 flex flex-wrap items-center justify-center gap-2 text-sm text-slate-400">
        <button
          type="button"
          disabled={pageIndex <= 1}
          onClick={() => onPageChange(1)}
          className="rounded-lg border border-slate-700 px-3 py-1 disabled:opacity-40"
        >
          « First
        </button>
        <button
          type="button"
          disabled={pageIndex <= 1}
          onClick={() => onPageChange(pageIndex - 1)}
          className="rounded-lg border border-slate-700 px-3 py-1 disabled:opacity-40"
        >
          ‹ Prev
        </button>
        <span className="flex items-center gap-1 px-1">
          <span>{rangeStart}–</span>
          <select
            aria-label="Records per page"
            value={pageSize}
            onChange={(e) => onPageSizeChange(Number(e.target.value))}
            className="rounded border border-slate-700 bg-slate-800 px-2 py-1 text-slate-200"
          >
            {PAGE_SIZE_OPTIONS.map((size) => (
              <option key={size} value={size}>
                {size}
              </option>
            ))}
          </select>
          <span>of {total}</span>
        </span>
        <button
          type="button"
          disabled={!hasNext}
          onClick={() => onPageChange(pageIndex + 1)}
          className="rounded-lg border border-slate-700 px-3 py-1 disabled:opacity-40"
        >
          Next ›
        </button>
        <button
          type="button"
          disabled={!hasNext}
          onClick={() => onPageChange(lastPage)}
          className="rounded-lg border border-slate-700 px-3 py-1 disabled:opacity-40"
        >
          Last »
        </button>
      </div>
    </div>
  )
}

export default QueueTable
