import { Check, ChevronsRight, Moon, RotateCw, Trash2, X, type LucideIcon } from 'lucide-react'
import type { ActionTone } from './actionTones'

/** The one-icon-per-action mapping from docs/BACKLOG.md item 8. Keys match
 * the `hoverKey` strings ActionBar already uses for its action buttons, so
 * both ActionBar and QueueTable can look up an action's icon/tone/label
 * from the same source instead of re-authoring the copy. */
export type ActionKey = 'reidentify' | 'markCorrect' | 'trashRegrab' | 'dismiss' | 'ignoreMismatch' | 'applyRemap'

export const ACTION_ICON: Record<ActionKey, LucideIcon> = {
  reidentify: RotateCw,
  markCorrect: Check,
  trashRegrab: Trash2,
  dismiss: X,
  ignoreMismatch: Moon,
  applyRemap: ChevronsRight,
}

export const ACTION_TONE: Record<ActionKey, ActionTone> = {
  reidentify: 'neutral',
  markCorrect: 'confirm',
  trashRegrab: 'destructive',
  dismiss: 'neutral',
  ignoreMismatch: 'neutral',
  applyRemap: 'remap',
}

// Copy is data (CLAUDE.md) — these are the exact existing action strings
// from ActionBar, reused verbatim as aria-labels/tooltips wherever the
// action appears icon-only.
export const ACTION_LABEL: Record<ActionKey, string> = {
  reidentify: 'Reidentify',
  markCorrect: 'Mark Correct',
  trashRegrab: 'Trash and Regrab',
  dismiss: 'Dismiss',
  ignoreMismatch: 'Ignore Mismatch',
  applyRemap: 'Apply Remap',
}
