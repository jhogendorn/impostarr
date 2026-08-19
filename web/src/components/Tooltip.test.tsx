import { render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import Tooltip from './Tooltip'

describe('Tooltip', () => {
  it('renders the label in a role="tooltip" element wired to the child via aria-describedby', () => {
    render(
      <Tooltip label="Reidentify">
        <button type="button">icon</button>
      </Tooltip>,
    )

    const tooltip = screen.getByRole('tooltip')
    expect(tooltip).toHaveTextContent('Reidentify')

    const button = screen.getByRole('button')
    expect(button).toHaveAttribute('aria-describedby', tooltip.id)
  })

  it('is invisible by default (opacity-0) and becomes visible on hover/focus via CSS classes', () => {
    render(
      <Tooltip label="Dismiss">
        <button type="button">icon</button>
      </Tooltip>,
    )

    const tooltip = screen.getByRole('tooltip')
    expect(tooltip).toHaveClass('opacity-0')
    expect(tooltip).toHaveClass('group-hover:opacity-100')
    expect(tooltip).toHaveClass('group-focus-within:opacity-100')
  })
})
