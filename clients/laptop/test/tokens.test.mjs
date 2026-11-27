// r7 U1: the colour table in index.css is asserted at WCAG AA (computed, not remembered), and the type scale
// in tailwind.config.js matches the doc. Reads the CSS text, so it fails the moment a token drifts.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const css = fs.readFileSync(path.join(ROOT, 'src/index.css'), 'utf8')
const cfg = fs.readFileSync(path.join(ROOT, 'tailwind.config.js'), 'utf8')

function block(selectorRe) {
  const m = css.match(selectorRe)
  assert.ok(m, `block ${selectorRe} not found`)
  let i = m.index + m[0].length, depth = 1
  const start = i
  while (depth && i < css.length) { if (css[i] === '{') depth++; else if (css[i] === '}') depth--; i++ }
  return css.slice(start, i - 1)
}
function vars(b) {
  const out = {}
  for (const m of b.matchAll(/--([a-z0-9-]+):\s*(\d{1,3})\s+(\d{1,3})\s+(\d{1,3})\s*;/g)) out[m[1]] = [+m[2], +m[3], +m[4]]
  return out
}
const dark = vars(block(/:root\s*\{/))
const light = { ...dark, ...vars(block(/:root\[data-theme='light'\]\s*\{/)) }

const lum = ([r, g, b]) => {
  const f = (c) => { c /= 255; return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4 }
  return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b)
}
export const ratio = (a, b) => { const [x, y] = [lum(a), lum(b)].sort((p, q) => q - p); return (x + 0.05) / (y + 0.05) }

const TEXT = ['tx', 'tx-2', 'tx-3']
const HUES = ['accent-rgb', 'attn', 'danger', 'ok', 'listen', 'ice']
const SURFACES = ['ink-0', 'ink-1', 'ink-2', 'ink-3']

for (const [name, t] of [['dark', dark], ['light', light]]) {
  test(`r7 colour table is AA in ${name}`, () => {
    for (const fg of [...TEXT, ...HUES]) {
      for (const bg of SURFACES) {
        const r = ratio(t[fg], t[bg])
        assert.ok(r >= 4.5, `${name}: ${fg} on ${bg} is ${r.toFixed(2)}:1 (< 4.5)`)
      }
    }
    for (const bg of ['ink-alert', 'ink-danger']) {
      for (const fg of [...TEXT, 'attn', 'danger']) {
        const r = ratio(t[fg], t[bg])
        assert.ok(r >= 4.5, `${name}: ${fg} on ${bg} is ${r.toFixed(2)}:1 (< 4.5)`)
      }
    }
  })
}

test('light theme: white on accent (primary button) is AA', () => {
  assert.ok(ratio([255, 255, 255], light['accent-rgb']) >= 4.5)
})

test('state tokens resolve to the hue vars; violet and coral-as-attention are gone', () => {
  assert.match(css, /--st-thinking:\s*var\(--ice\)/)
  assert.match(css, /--st-attention:\s*var\(--attn\)/)
  assert.doesNotMatch(css, /167 139 250|106 70 210/, 'violet must not come back')
  // Attention (amber) and failure (red) are different colours in both themes.
  for (const t of [dark, light]) assert.notDeepEqual(t.attn, t.danger)
})

test('type scale matches the r7 doc and Instrument Serif is retired', () => {
  const want = { micro: ['12px', '16px'], small: ['13px', '18px'], body: ['14px', '21px'], lead: ['16px', '24px'], title: ['20px', '26px'], display: ['28px', '32px'], voice: ['34px', '42px'] }
  for (const [k, [s, l]] of Object.entries(want)) {
    assert.match(cfg, new RegExp(`\\b${k}: \\['${s}', \\{ lineHeight: '${l}'`), `${k} should be ${s}/${l}`)
  }
  assert.doesNotMatch(cfg, /"Instrument Serif"/)
  const main = fs.readFileSync(path.join(ROOT, 'src/main.jsx'), 'utf8')
  assert.doesNotMatch(main, /instrument-serif/)
})
