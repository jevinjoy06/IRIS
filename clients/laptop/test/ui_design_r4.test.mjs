// UI design round 4: motion that earns its place, composite-only meters, phone layout of the Tasks header.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const read = (rel) => fs.readFileSync(path.join(ROOT, rel), 'utf8')
const css = read('src/index.css')

test('keyboard-initiated and nav-switch surfaces do not animate', () => {
  assert.doesNotMatch(read('src/components/Palette.jsx'), /\bpop\b|\brise\b|fadein/)
  assert.doesNotMatch(read('src/components/InputBar.jsx'), /className="rise /)
  for (const v of fs.readdirSync(path.join(ROOT, 'src/views')).filter((f) => /View\.jsx$/.test(f))) {
    const src = read(`src/views/${v}`)
    // Only the root element of a view is on the navigation path; nested fades (e.g. Log row detail) are fine.
    const root = src.match(/return \(\s*<div className="([^"]*)"/)
    if (root) assert.doesNotMatch(root[1], /fadein/, `${v} root must not fade on every nav switch`)
  }
})

test('Meter animates transform, never width', () => {
  const parts = read('src/views/parts.jsx')
  assert.match(parts, /scaleX\(/)
  assert.doesNotMatch(parts, /transition-\[width\]/)
  assert.match(css, /\.meter-fill\s*\{[^}]*transition:\s*transform/)
})

test('orb wash is a registered colour so state changes crossfade; reduced motion keeps a short 200 ms crossfade (r7 U10)', () => {
  assert.match(css, /@property --orb-wash\s*\{[^}]*syntax:\s*'<color>'/)
  assert.match(css, /\.orb-wash\s*\{[^}]*transition:\s*--orb-wash/)
  assert.match(css, /prefers-reduced-motion: reduce\)\s*\{[^@]*\.orb-wash\s*\{[^}]*transition-duration:\s*200ms/)
  assert.match(read('src/components/Ambient.jsx'), /'--orb-wash':\s*HUE_COLOR\[orb\]/)
})

test('inline (compact) confirm cards carry no clipped drop shadow', () => {
  assert.match(read('src/components/ApprovalParts.jsx'), /compact \? 'p-3' : 'p-4 shadow-raise'/)
  for (const f of ['ConfirmCard', 'BatchConfirmCard']) assert.match(read(`src/components/${f}.jsx`), /CARD_CLASS\(compact\)/)
})

test('phone: Tasks filter row is one scrollable line and the header controls start at the left', () => {
  const t = read('src/views/TasksView.jsx')
  assert.match(t, /max-md:flex-nowrap max-md:overflow-x-auto/)
  assert.match(read('src/views/parts.jsx'), /max-md:ml-0 max-md:w-full max-md:justify-start/)
  assert.match(read('src/components/StatusStrip.jsx'), /max-sm:hidden/)
})
