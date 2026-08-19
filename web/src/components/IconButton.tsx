import type { LucideIcon } from 'lucide-react'
import type { ActionTone } from '../lib/actionTones'
import { TONE_CLASSES } from '../lib/actionTones'
import Tooltip from './Tooltip'

interface IconButtonProps {
  label: string
  icon: LucideIcon
  tone: ActionTone
  onClick: () => void
  disabled?: boolean
}

// h-8 w-8 keeps the hit area well clear of a "collapsed" target regardless
// of row height; focus-visible ring is the non-negotiable per backlog item
// 8 for icon-only controls.
const ICON_BUTTON_CLASS =
  'inline-flex h-8 w-8 shrink-0 cursor-pointer items-center justify-center rounded-lg border disabled:cursor-not-allowed disabled:opacity-40 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-offset-2 focus-visible:ring-offset-slate-900 focus-visible:ring-white'

/** Icon-only action button (backlog item 8): aria-label, a visible
 * hover/focus tooltip, and a focus ring are all required, not optional —
 * icon-only controls are exactly where discoverability regressions hide.
 * Used for per-row actions in the queue table. */
function IconButton({ label, icon: Icon, tone, onClick, disabled }: IconButtonProps) {
  return (
    <Tooltip label={label}>
      <button
        type="button"
        aria-label={label}
        disabled={disabled}
        onClick={onClick}
        className={`${ICON_BUTTON_CLASS} ${TONE_CLASSES[tone]}`}
      >
        <Icon aria-hidden="true" className="h-4 w-4" />
      </button>
    </Tooltip>
  )
}

export default IconButton
