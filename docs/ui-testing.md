
## Moved from CLAUDE.md (2026-10-20)

<!-- from ws/impostarr/CLAUDE.md lines 234-259 -->

## Working on the UI

Component tests pass while the rendered page is broken — this has happened
repeatedly (collapsed grid columns, dead-looking sort headers, raw database
ids in cells, a wrapper div silently defeating a width). jsdom does not run
CSS layout, so a passing vitest suite is not evidence that anything looks or
works right.

Before claiming any UI change is done:

- Run it against real data (see `docs/local-deployment.md` for the
  port-forward + dev-proxy recipe) and screenshot it with Playwright.
- **Assert layout with numbers**, not eyeballs: `getBoundingClientRect` /
  `getComputedStyle` for widths, ratios, alignment, gaps, and
  `cursor: pointer` on anything clickable. Report the measurements.
- Exercise the interaction, not just the render: click the header and assert
  both the request *and* that the rows reordered; click the checkbox and
  assert the DOM state changed.
- Check the cells contain human-meaningful values. `Series 4` / `699` passed
  every structural test for four rounds while being useless to a human.

**Copy is data, not prose to re-author.** Button labels and explanation
strings are specified; reuse the exact strings rather than rewriting them in
a new voice each time, and never reference layout position in copy ("the
button below") — it goes stale the moment anything moves.

