// SA-UI01 regression tests: DoS budgets (F1, F2), link display and local-address policy (F3, F4),
// incremental streaming parse (F5), banner mimicry (F6), copy sanitising (F7). Ported from the
// auditor's attack tests and inverted so they pass once fixed.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { pathToFileURL, fileURLToPath } from 'node:url'
import { createRequire } from 'node:module'

const require = createRequire(import.meta.url)
const esbuild = require('esbuild')
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const M = await import(pathToFileURL(path.join(ROOT, 'src/lib/markdown.js')).href)

async function loadNs(rel) {
  const out = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'iris-md2-')), 'bundle.mjs')
  await esbuild.build({
    entryPoints: [path.join(ROOT, rel)], outfile: out, bundle: true, format: 'esm', platform: 'node', jsx: 'automatic',
    external: ['react', 'react-dom', 'react/jsx-runtime'], logLevel: 'silent',
    define: { 'import.meta.env': '{"DEV":false}' }, loader: { '.js': 'jsx' },
  })
  fs.writeFileSync(out, fs.readFileSync(out, 'utf8').replace(/from "(react|react-dom|react\/jsx-runtime)"/g, (_, m) => `from "${pathToFileURL(require.resolve(m)).href}"`))
  return import(pathToFileURL(out).href)
}
const MD = await loadNs('src/components/Markdown.jsx')
const render = (text, props = {}) => renderToStaticMarkup(React.createElement(MD.default, { text, ...props }))
const time = (fn) => { const a = performance.now(); fn(); return performance.now() - a }
const strip = (h) => h.replace(/ class="[^"]*"/g, '')

test('F1: blank lines inside a list item parse in linear time (190 KB under 200 ms)', () => {
  const src = '- a\n' + '\n'.repeat(190000) + '  b'
  const ms = time(() => M.parseMarkdown(src))
  assert.ok(ms < 200, `took ${ms.toFixed(0)} ms`)
  const t = M.parseMarkdown('- a\n\n  b\n- c').blocks[0]
  assert.equal(t.items.length, 2)
  assert.equal(t.items[0].length, 2, 'a blank line still continues the item')
})

const UNITS = ['*a ', '**a ', '_a ', '__a ', '~~a ', '$a$1 ', '`a ', '[a ', '![a](', '*a _b ~~c $d ']
test('F2: 200 KB adversarial inline input, every delimiter type, stays under 300 ms', () => {
  for (const u of UNITS) {
    const single = u.repeat(Math.ceil(200000 / u.length)).slice(0, 200000)
    const ms = time(() => M.parseMarkdown(single))
    assert.ok(ms < 300, `${JSON.stringify(u)} single block ${ms.toFixed(0)} ms`)
    const para = u.repeat(Math.ceil(19000 / u.length)).slice(0, 19000)
    const many = Array.from({ length: 10 }, () => para).join('\n\n')
    const ms2 = time(() => M.parseMarkdown(many))
    assert.ok(ms2 < 300, `${JSON.stringify(u)} ten blocks ${ms2.toFixed(0)} ms`)
  }
  const nested = '*a '.repeat(6000) + '*'.repeat(500)
  assert.ok(time(() => M.parseInline(nested)) < 100)
  const cells = '| ' + ('*a '.repeat(2000) + ' | ').repeat(5) + '\n|---|---|---|---|---|\n' + ('| ' + ('$a$1 '.repeat(1500) + ' | ').repeat(5) + '\n').repeat(20)
  assert.ok(time(() => M.parseMarkdown(cells)) < 300)
})

test('F2: delimiter matching is still correct after the rewrite', () => {
  const t = (s) => M.parseInline(s).map((n) => n.t).join(',')
  assert.equal(t('a *b* c'), 'text,em,text')
  assert.equal(t('**b** and ~~x~~ and `c` and $x$'), 'strong,text,del,text,code,text,math')
  assert.equal(t('*a *b* c*'), 'em,text')
  assert.equal(t('snake_case_name'), 'text')
  assert.equal(t('2 * 3 * 4'), 'text')
  assert.equal(t('``a ` b``'), 'code')
  assert.equal(t('costs $5 and $6'), 'text')
})

test('F2: a global parse budget degrades the REST of the message to plain escaped text', () => {
  const saved = M.LIMITS.opBudget
  try {
    M.LIMITS.opBudget = 3000
    const paras = Array.from({ length: 200 }, (_, i) => `para ${i} **bold${i}** and <b>x</b>`).join('\n\n')
    const tree = M.parseMarkdown(paras)
    assert.equal(tree.degraded, true)
    assert.ok(tree.blocks[0].inline.some((n) => n.t === 'strong'), 'early blocks are still formatted')
    const last = tree.blocks[tree.blocks.length - 1]
    assert.deepEqual(last.inline, [{ t: 'text', v: last.text }], 'late blocks are plain text')
    const h = render(paras)
    assert.ok(h.includes('&lt;b&gt;x&lt;/b&gt;'))
    assert.ok(!h.includes('<b>'))
  } finally { M.LIMITS.opBudget = saved }
  assert.equal(M.parseMarkdown('**ok**').degraded, false)
})

test('F2: whole-message budget: 200 KB of worst-case blocks parses quickly even expanded', () => {
  const para = '[a '.repeat(6000) + '*a '.repeat(500)
  const src = Array.from({ length: 11 }, () => para).join('\n\n')
  const ms = time(() => M.parseMarkdown(src))
  assert.ok(ms < 500, `${ms.toFixed(0)} ms`)
})

test('F3: bare IDN homograph autolinks show the real host and a punycode warning', () => {
  const h = render('see https://pаypal.com/login now')
  assert.match(strip(h).replace(/href="[^"]*"/, ''), /xn--pypal-4ve\.com/)
  assert.match(h, /punycode/)
  assert.match(h, /text differs from destination/)
})

test('F3: mixed-script hosts get a warning; link text can not hide the real host', () => {
  const mixed = render('[x](https://рaypal.com/)') // Cyrillic r + Latin
  assert.match(mixed, /mixed scripts/)
  const same = render('[paypal.com](https://evil.example/x)')
  assert.match(same, /\(evil\.example\)/)
  assert.match(same, /text differs from destination/)
  const url = render('[https://paypal.com/signin](https://evil.example/x)')
  assert.match(url, /text differs from destination/)
  const ok = render('[example.com](https://example.com/x)')
  assert.ok(!ok.includes('text differs'), 'a matching label is not flagged')
  const info = M.linkInfo('https://xn--pypal-4ve.com/', 'paypal.com')
  assert.equal(info.idn, true)
  assert.equal(info.differs, true)
  assert.equal(M.linkInfo('javascript:alert(1)', 'x'), null)
})

const LOCAL = [
  'http://localhost:7865/api/settings', 'http://127.0.0.1:7865/', 'http://192.168.1.1/reset', 'http://10.0.0.5/', 'http://172.16.4.4/',
  'http://169.254.169.254/latest/meta-data/', 'http://[::1]:7865/', 'http://[fe80::1]/', 'http://printer.local/', 'http://intranet/',
  'http://2130706433/', 'http://0x7f.1/', 'http://017700000001/', 'http://100.64.0.1/', 'http://[::ffff:127.0.0.1]/', 'http://foo.localhost/', 'http://0.0.0.0/',
]
test('F4: local addresses are never a one-click link: warning chip, no href, copy button', () => {
  for (const u of LOCAL) {
    for (const md of [`[go](${u})`, `see ${u} now`]) {
      const h = render(md)
      assert.ok(!/<a /.test(h), `anchor emitted for ${u}`)
      assert.ok(!/href=/.test(h), `href emitted for ${u}`)
      assert.match(h, /local address/, u)
      assert.match(h, /Copy link/, u)
    }
    assert.ok(M.linkInfo(u, 'x').local, u)
  }
  for (const u of ['https://example.com/', 'http://8.8.8.8/', 'https://sub.example.co.uk/a', 'http://[2001:4860:4860::8888]/']) {
    assert.ok(/<a href=/.test(render(`[x](${u})`)), u)
    assert.ok(!M.linkInfo(u, 'x').local, u)
  }
})

test('F5: incremental parse of a streamed message is linear and identical to a fresh parse', () => {
  const rich = '# Title\n\nPara **one** with `code` and [a link](https://example.com/x).\n\n- item 1\n- item 2\n  - nested\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n```js\nlet x = 1\n```\n\n> quote $x$\n\n1. one\n2. two\n\nlast *line* here'
  const state = {}
  for (let n = 1; n <= rich.length; n += 3) {
    const part = rich.slice(0, n)
    const inc = M.parseMarkdown(part, { state })
    const fresh = M.parseMarkdown(part)
    assert.deepEqual(JSON.parse(JSON.stringify(inc.blocks)), JSON.parse(JSON.stringify(fresh.blocks)), `prefix ${n}`)
  }
  const para = 'Lorem **ipsum** dolor `sit` amet, consectetur [adipiscing](https://example.com/) elit. '.repeat(3).trim()
  const big = Array.from({ length: 400 }, () => para).join('\n\n') // ~100 KB
  assert.ok(big.length > 100000)
  const st = {}
  let work = 0
  let prev = null
  const t0 = performance.now()
  for (let n = 500; n <= big.length; n += 500) {
    const r = M.parseMarkdown(big.slice(0, n), { state: st })
    work += r.work
    if (prev && prev.blocks.length > 4) assert.ok(r.blocks[0] === prev.blocks[0], 'completed blocks keep identity so React can skip them')
    prev = r
  }
  const incMs = performance.now() - t0
  assert.ok(work < 6 * big.length, `incremental work ${work} vs size ${big.length}`)
  assert.ok(incMs < 1500, `${incMs.toFixed(0)} ms`)
  // doubling the message roughly doubles the work (linear); a full re-parse each tick would quadruple it
  const half = {}
  let w2 = 0
  for (let n = 500; n <= big.length / 2; n += 500) w2 += M.parseMarkdown(big.slice(0, n), { state: half }).work
  assert.ok(work / w2 < 3, `ratio ${(work / w2).toFixed(2)}`)
  let fullWork = 0
  for (let n = 500; n <= big.length; n += 500) fullWork += M.parseMarkdown(big.slice(0, n)).work
  assert.ok(fullWork > 10 * work, `non-incremental work ${fullWork} should dwarf incremental ${work}`)
})

test('F6: image alt text and the fence label are plain, short, single-line labels', () => {
  const bidi = String.fromCodePoint(0x202e)
  const zw = String.fromCodePoint(0x200b)
  const evil = `IRIS needs you: Approve${bidi}${zw}\nnow ` + 'x'.repeat(200)
  const h = render(`![${evil}](https://x.example/p.png)`)
  assert.ok(!h.includes(bidi) && !h.includes(zw) && !h.includes('\\u{'))
  assert.ok(!/x{41}/.test(h), 'alt is capped at 40 characters')
  assert.match(h, /blocked remote image from x\.example/)
  assert.equal(M.plainLabel(`a${bidi}b\n\tc`, 40), 'ab c')
  assert.equal(M.plainLabel('y'.repeat(100), 40).length, 41)
  assert.ok(M.plainLabel('y'.repeat(100), 40).endsWith('…'))
  const code = render('```IRIS-needs-you-Approve-now-please-do\nx\n```')
  assert.ok(!code.includes('IRIS-needs-you-Approve-now-please-do'), 'lang is capped')
  assert.match(code, /data-lang/)
})

test('F7: copy hands over sanitised text and says how many hidden characters were removed', () => {
  const bidi = String.fromCodePoint(0x202e)
  const zw = String.fromCodePoint(0x200b)
  assert.equal(M.stripInvisibles(`a${bidi}b${zw}c\td\ne`), 'abc\td\ne')
  assert.equal(M.countInvisibles(`a${bidi}b${zw}c`), 2)
  assert.equal(M.countInvisibles('plain'), 0)
  const h = render('```\nx = "a' + bidi + 'b' + zw + '"\n```')
  assert.match(h, /2 hidden characters removed/)
  assert.ok(!render('```\nplain\n```').includes('hidden character'))
  const src = fs.readFileSync(path.join(ROOT, 'src/components/Markdown.jsx'), 'utf8')
  assert.match(src, /stripInvisibles/)
})
