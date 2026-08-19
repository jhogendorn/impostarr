import { cloneElement, useId, type ReactElement } from 'react'

interface TooltipProps {
  label: string
  children: ReactElement<{ 'aria-describedby'?: string }>
}

/** Visible hover/focus tooltip for icon-only buttons (backlog item 8:
 * "icon-only buttons require aria-label, a visible tooltip on hover/focus,
 * and a focus ring — non-negotiable"). Pure CSS (`group-hover`/
 * `group-focus-within`) so it fires on both mouse hover and keyboard focus
 * without extra state, and works even while the wrapped button is
 * `disabled` (hover targets the wrapping span, not the button itself). */
function Tooltip({ label, children }: TooltipProps) {
  const id = useId()
  return (
    <span className="group relative inline-flex">
      {cloneElement(children, { 'aria-describedby': id })}
      <span
        id={id}
        role="tooltip"
        className="pointer-events-none absolute -top-8 left-1/2 z-10 -translate-x-1/2 whitespace-nowrap rounded bg-slate-950 px-2 py-1 text-xs text-slate-100 opacity-0 shadow-lg transition-opacity duration-100 group-hover:opacity-100 group-focus-within:opacity-100"
      >
        {label}
      </span>
    </span>
  )
}

export default Tooltip
