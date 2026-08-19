import '@testing-library/jest-dom/vitest'
import { cleanup } from '@testing-library/react'
import { afterEach } from 'vitest'

// vitest.config.ts doesn't set `test.globals: true`, so @testing-library/react
// can't auto-detect a test framework to hook its automatic cleanup into —
// without this, DOM from one test leaks into the next.
afterEach(() => {
  cleanup()
})

// jsdom has no ResizeObserver; components that measure layout (e.g.
// RulingTreeSection's edge layer) need a no-op stand-in so they can mount.
if (typeof globalThis.ResizeObserver === 'undefined') {
  globalThis.ResizeObserver = class {
    observe() {}
    unobserve() {}
    disconnect() {}
  }
}
