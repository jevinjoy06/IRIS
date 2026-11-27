// UI polish round 3: pure helpers plus static checks that the PWA/touch baseline stays in place.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { pathToFileURL, fileURLToPath } from 'node:url'

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const read = (rel) => fs.readFileSync(path.join(ROOT, rel), 'utf8')
const { badgeText } = await import(pathToFileURL(path.join(ROOT, 'src/lib/util.js')).href)

test('badgeText caps huge counts and hides empty or bad values', () => {
  assert.equal(badgeText(0), '')
  assert.equal(badgeText(-3), '')
  assert.equal(badgeText(undefined), '')
  assert.equal(badgeText(NaN), '')
  assert.equal(badgeText('7'), '7')
  assert.equal(badgeText(99), '99')
  assert.equal(badgeText(100), '99+')
  assert.equal(badgeText(1e9), '99+')
})

test('index.html is installable and safe-area aware without disabling zoom', () => {
  const html = read('index.html')
  assert.match(html, /viewport-fit=cover/)
  assert.doesNotMatch(html, /user-scalable=no|maximum-scale/)
  assert.match(html, /rel="manifest"/)
  assert.match(html, /theme-color[^>]*prefers-color-scheme: dark/)
  assert.match(html, /theme-color[^>]*prefers-color-scheme: light/)
  const m = JSON.parse(read('public/manifest.webmanifest'))
  assert.equal(m.display, 'standalone')
  assert.ok(m.name && m.start_url)
})

test('touch baseline: hover gated, tap flash off, 16px fields on coarse pointers', () => {
  assert.match(read('tailwind.config.js'), /hoverOnlyWhenSupported:\s*true/)
  const css = read('src/index.css')
  assert.match(css, /-webkit-tap-highlight-color:\s*transparent/)
  assert.match(css, /touch-action:\s*manipulation/)
  assert.match(css, /pointer: coarse\)[^}]*font-size:\s*16px/)
  assert.match(css, /@media \(prefers-reduced-motion: reduce\)[^]*\.pop/)
})
