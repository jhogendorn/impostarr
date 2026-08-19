// Shared colour tokens for action controls (backlog item 8: icon actions
// are colour-matched across the inspect panel's action bar, the queue
// table's per-row icon buttons, and the bulk bar). Extracted from
// ActionBar so IconButton/QueueTable can reuse the exact same classes
// rather than re-deriving matching colours.
export type ActionTone = 'confirm' | 'destructive' | 'remap' | 'neutral'

export const TONE_CLASSES: Record<ActionTone, string> = {
  confirm: 'border-emerald-600/50 bg-emerald-500/10 text-emerald-300 hover:bg-emerald-500/20',
  destructive: 'border-red-600/50 bg-red-500/10 text-red-300 hover:bg-red-500/20',
  remap: 'border-indigo-600/50 bg-indigo-500/10 text-indigo-300 hover:bg-indigo-500/20',
  neutral: 'border-slate-700 bg-slate-800 text-slate-200 hover:bg-slate-700',
}
