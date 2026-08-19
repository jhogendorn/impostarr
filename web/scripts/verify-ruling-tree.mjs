/**
 * Live layout verification for RulingTreeSection (plan Task 6).
 *
 * Prereqs: backend reachable through the Vite dev proxy (see
 * docs/local-deployment.md), dev server running, and a job whose verdict
 * carries a ruling. Usage:
 *
 *   node scripts/verify-ruling-tree.mjs [appUrl] [jobId]
 *
 * Defaults: http://localhost:5199, job 9. Asserts with numbers (per
 * CLAUDE.md "Working on the UI"): shared-grid column alignment across
 * bands, edge geometry anchored to the real node boxes, cursor affordance,
 * click-driven preview change, a real hover background paint (caught the
 * `display: contents` dead-hover bug jsdom couldn't see), and no horizontal
 * overflow. Screenshots to scripts/out/ruling-tree.png.
 */
import { chromium } from 'playwright'
import { mkdirSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const APP_URL = process.argv[2] ?? 'http://localhost:5199'
const JOB_ID = Number(process.argv[3] ?? 9)
const OUT_DIR = join(dirname(fileURLToPath(import.meta.url)), 'out')

const failures = []
function check(name, ok, detail) {
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}${detail ? ` — ${detail}` : ''}`)
  if (!ok) failures.push(name)
}

const browser = await chromium.launch()
const page = await browser.newPage({ viewport: { width: 1600, height: 1000 } })

// The queue row for the job opens the inspect modal on click; find which
// queue tab holds it from the API, then click the row.
const detail = await (await page.request.get(`${APP_URL}/api/v1/jobs/${JOB_ID}`)).json()
if (!detail.report_tree) {
  console.error(`job ${JOB_ID} has no report_tree — pick a job with a court verdict`)
  process.exit(2)
}
const status = detail.job.status
await page.goto(APP_URL)
await page.getByRole('tab', { name: new RegExp(`^${status}\\b`, 'i') }).first().click()
const row = page.locator('tr', { hasText: detail.file.sonarr_path.split('/').pop().slice(0, 40) }).first()
await row.click()
const section = page.locator('section', { has: page.getByRole('heading', { name: 'Ruling', exact: true }) })
await section.waitFor({ timeout: 10_000 })
// Edges render on a post-mount effect; give layout one frame + settle.
await page.waitForTimeout(300)

// ---- 1. Column alignment: every band's cells line up with the header ----
const alignment = await section.evaluate((sec) => {
  const container = sec.querySelector(':scope > div.relative')
  const header = container.querySelector(':scope > div.grid')
  const headerCells = [...header.children].map((el) => el.getBoundingClientRect().left)
  const bands = [...container.querySelectorAll(':scope > [data-node-path]')]
  const rows = []
  for (const band of bands) {
    const path = band.dataset.nodePath
    const cells = { 1: null, 6: null, 7: null, 8: null, 9: null }
    for (const child of band.children) {
      const col = child.style.gridColumn
      if (col in cells) cells[col] = child.getBoundingClientRect().left
    }
    const deltas = []
    if (cells[1] !== null) deltas.push({ col: 1, delta: cells[1] - headerCells[0] })
    for (const col of [6, 7, 8, 9]) if (cells[col] !== null) deltas.push({ col, delta: cells[col] - headerCells[col - 1] })
    // candidate sub-rows: cells are the children of each display:contents row
    const sub = [...band.children].find((c) => c.style.gridColumn === '2 / 6' && c.style.display === 'grid')
    if (sub) {
      for (const candRow of sub.children) {
        ;[...candRow.children].forEach((cell, i) => {
          deltas.push({ col: 2 + i, delta: cell.getBoundingClientRect().left - headerCells[1 + i] })
        })
      }
    }
    rows.push({ path, deltas })
  }
  return rows
})
let worst = 0
for (const { path, deltas } of alignment) {
  for (const { col, delta } of deltas) {
    worst = Math.max(worst, Math.abs(delta))
    if (Math.abs(delta) > 1) check(`column ${col} aligned in ${path}`, false, `off by ${delta.toFixed(2)}px`)
  }
}
check('all band columns align with header (±1px)', worst <= 1, `worst delta ${worst.toFixed(2)}px over ${alignment.length} bands`)

// ---- 2. Edge geometry vs real box rects ----
const geo = await section.evaluate((sec) => {
  const container = sec.querySelector(':scope > div.relative')
  const cRect = container.getBoundingClientRect()
  const boxes = {}
  for (const band of container.querySelectorAll('[data-node-path]')) {
    const span = band.querySelector(':scope > div > span')
    const r = span.getBoundingClientRect()
    boxes[band.dataset.nodePath] = { left: r.left - cRect.left, right: r.right - cRect.left, top: r.top - cRect.top, bottom: r.bottom - cRect.top }
  }
  const svg = sec.querySelector('[data-testid="ruling-tree-edges"]')
  const paths = [...svg.querySelectorAll('path')].map((p) => p.getAttribute('d'))
  const polys = [...svg.querySelectorAll('polygon')].map((p) => p.getAttribute('points'))
  return { boxes, paths, polys, svgW: Number(svg.getAttribute('width')), svgH: Number(svg.getAttribute('height')), cW: cRect.width, cH: cRect.height }
})
const flatPaths = Object.keys(geo.boxes)
check('one edge per non-root node', geo.paths.length === flatPaths.length - 1, `${geo.paths.length} paths, ${flatPaths.length} nodes`)
check('svg sized to container', Math.abs(geo.svgW - geo.cW) <= 1 && Math.abs(geo.svgH - geo.cH) <= 1, `svg ${geo.svgW}x${geo.svgH} vs container ${geo.cW.toFixed(0)}x${geo.cH.toFixed(0)}`)
// parse: d = "M tx,ty L tx,cy L cx-7,cy" ; points end at (cx, cy)
geo.paths.forEach((d, i) => {
  const nums = d.match(/-?[\d.]+/g).map(Number)
  const [tx, ty, , cy2, endX] = [nums[0], nums[1], nums[2], nums[3], nums[4]]
  const tipX = Number(geo.polys[i].match(/-?[\d.]+/g)[2])
  const tipY = Number(geo.polys[i].match(/-?[\d.]+/g)[3])
  const parent = Object.values(geo.boxes).find((b) => Math.abs(b.bottom - ty) < 1 && tx >= b.left && tx <= b.right)
  const child = Object.values(geo.boxes).find((b) => Math.abs(b.left - tipX) < 1 && tipY >= b.top && tipY <= b.bottom)
  check(`edge ${i}: trunk leaves a parent box bottom`, Boolean(parent), `trunk (${tx.toFixed(1)}, ${ty.toFixed(1)})`)
  check(`edge ${i}: arrowhead tips a child box left edge`, Boolean(child), `tip (${tipX.toFixed(1)}, ${tipY.toFixed(1)})`)
  check(`edge ${i}: horizontal run ends 7px short of tip`, Math.abs(endX - (tipX - 7)) < 0.5 && Math.abs(cy2 - tipY) < 0.5, `end x ${endX.toFixed(1)} vs tip ${tipX.toFixed(1)}`)
})

// ---- 3. cursor affordance ----
// The row itself is `display: contents` (no box, so its own computed
// cursor is never what the user sees) — the affordance lives on each of
// its four cell children instead, so that's what's asserted here.
const cursors = await section.evaluate((sec) => {
  const rows = [...sec.querySelectorAll('[role="button"]')]
  const cellCursors = rows.flatMap((row) => [...row.children].map((cell) => getComputedStyle(cell).cursor))
  return { rowCount: rows.length, cellCursors }
})
check(
  'every cell of every clickable candidate row has cursor: pointer',
  cursors.rowCount > 0 && cursors.cellCursors.length > 0 && cursors.cellCursors.every((c) => c === 'pointer'),
  `${cursors.rowCount} rows, ${cursors.cellCursors.length} cells, cursors: ${[...new Set(cursors.cellCursors)].join(',')}`,
)

// ---- 4. clicking a non-claimed row changes the Content Identity preview ----
const rhs = page.locator('h3', { hasText: 'Content Identity' }).locator('xpath=ancestor::div[1]/following-sibling::div[1]')
const before = (await rhs.innerText()).trim()
const nonClaimed = section.locator('[role="button"]', { hasNot: page.locator('text=(claimed)') })
const nonClaimedCount = await nonClaimed.count()
let clicked = false
for (let i = 0; i < nonClaimedCount; i++) {
  const text = await nonClaimed.nth(i).innerText()
  if (!before.includes(text.split('—')[0].trim().slice(0, 6))) {
    await nonClaimed.nth(i).click()
    clicked = true
    break
  }
}
await page.waitForTimeout(200)
const after = (await rhs.innerText()).trim()
check('clicking a non-claimed candidate row changes the preview', clicked && before !== after, `before "${before.slice(0, 40)}" → after "${after.slice(0, 40)}"`)

// ---- 5. no horizontal overflow in the modal scroll container ----
const overflow = await section.evaluate((sec) => {
  let el = sec
  while (el && getComputedStyle(el).overflowY !== 'auto' && getComputedStyle(el).overflowY !== 'scroll') el = el.parentElement
  const target = el ?? document.documentElement
  return { scrollWidth: target.scrollWidth, clientWidth: target.clientWidth }
})
check('no horizontal overflow', overflow.scrollWidth <= overflow.clientWidth, `scrollWidth ${overflow.scrollWidth} vs clientWidth ${overflow.clientWidth}`)

// ---- 6. hovering a clickable row actually paints a background ----
// The row itself is `display: contents` (no box, so playwright can't hover
// it directly) — hover its first cell instead, then read every cell's
// computed background-color to prove the whole row highlights as one unit,
// not just the hovered cell. Regression check for the group/row pattern.
const clickableRow = section.locator('[role="button"]').first()
await clickableRow.waitFor()
const firstCell = clickableRow.locator(':scope > div').first()
// Check 4 (above) leaves the real pointer parked over whatever candidate
// row it clicked — reset it to a neutral corner first so "before" is a
// genuine unhovered baseline, not a stale hover from the previous check.
await page.mouse.move(0, 0)
await page.waitForTimeout(50)
const bgBefore = await clickableRow.evaluate((row) => [...row.children].map((c) => getComputedStyle(c).backgroundColor))
await firstCell.hover()
await page.waitForTimeout(50)
const bgAfter = await clickableRow.evaluate((row) => [...row.children].map((c) => getComputedStyle(c).backgroundColor))
await page.mouse.move(0, 0) // move away so later checks/screenshot aren't affected
console.log(`hover bg: before [${bgBefore.join(', ')}] → after [${bgAfter.join(', ')}]`)
check(
  'hovering a clickable row cell paints a background on every cell in the row',
  bgAfter.length === bgBefore.length && bgAfter.every((c, i) => c !== bgBefore[i]),
  `before [${bgBefore.join(', ')}] → after [${bgAfter.join(', ')}]`,
)

// ---- 7. screenshot ----
mkdirSync(OUT_DIR, { recursive: true })
await section.screenshot({ path: join(OUT_DIR, 'ruling-tree.png') })
console.log(`screenshot: ${join(OUT_DIR, 'ruling-tree.png')}`)

await browser.close()
if (failures.length) {
  console.error(`\n${failures.length} check(s) failed`)
  process.exit(1)
}
console.log('\nall checks passed')
