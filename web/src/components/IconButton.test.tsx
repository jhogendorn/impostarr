import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { Check } from 'lucide-react'
import { describe, expect, it, vi } from 'vitest'
import IconButton from './IconButton'

describe('IconButton', () => {
  it('has an accessible name from aria-label (no visible text)', () => {
    render(<IconButton label="Mark Correct" icon={Check} tone="confirm" onClick={vi.fn()} />)

    const button = screen.getByRole('button', { name: 'Mark Correct' })
    expect(button).toHaveAttribute('aria-label', 'Mark Correct')
    expect(button.textContent).toBe('')
  })

  it('renders a visible tooltip with the same label', () => {
    render(<IconButton label="Mark Correct" icon={Check} tone="confirm" onClick={vi.fn()} />)

    expect(screen.getByRole('tooltip')).toHaveTextContent('Mark Correct')
  })

  it('carries a focus ring class and cursor-pointer', () => {
    render(<IconButton label="Mark Correct" icon={Check} tone="confirm" onClick={vi.fn()} />)

    const button = screen.getByRole('button', { name: 'Mark Correct' })
    expect(button).toHaveClass('cursor-pointer')
    expect(button).toHaveClass('focus-visible:ring-2')
  })

  it('applies the tone class (confirm -> emerald)', () => {
    render(<IconButton label="Mark Correct" icon={Check} tone="confirm" onClick={vi.fn()} />)

    expect(screen.getByRole('button', { name: 'Mark Correct' })).toHaveClass('border-emerald-600/50')
  })

  it('fires onClick and respects disabled', async () => {
    const user = userEvent.setup()
    const onClick = vi.fn()
    const { rerender } = render(<IconButton label="Mark Correct" icon={Check} tone="confirm" onClick={onClick} />)

    await user.click(screen.getByRole('button', { name: 'Mark Correct' }))
    expect(onClick).toHaveBeenCalledTimes(1)

    rerender(<IconButton label="Mark Correct" icon={Check} tone="confirm" onClick={onClick} disabled />)
    expect(screen.getByRole('button', { name: 'Mark Correct' })).toBeDisabled()
  })
})
