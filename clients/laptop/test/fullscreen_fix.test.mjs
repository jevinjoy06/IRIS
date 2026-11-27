// Fullscreen fix (docs/ui/fullscreen-fix.md): the reply appears under the composer, the composer sits in the content
// column and grows, the sidebar identity is large, and Ambient bounds long replies.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { pathToFileURL, fileURLToPath } from 'node:url'
import { createRequire } from 'node:module'
import { latestExchange, nearBottom, ambientReplyMode, ambientOrbSize, READING_CHARS, PREVIOUS_TURNS } from '../src/lib/exchange.js'

const require = createRequire(import.meta.url)
const esbuild = require('esbuild')
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const read = (rel) => fs.readFileSync(path.join(ROOT, rel), 'utf8')

async function load(rel) {
  const out = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'iris-fs-')), 'bundle.mjs')
  await esbuild.build({
    entryPoints: [path.join(ROOT, rel)], outfile: out, bundle: true, format: 'esm', platform: 'node', jsx: 'automatic',
    external: ['react', 'react-dom', 'react/jsx-runtime'], logLevel: 'silent',
    define: { 'import.meta.env': '{"DEV":false}' }, loader: { '.js': 'jsx' },
  })
  fs.writeFileSync(out, fs.readFileSync(out, 'utf8').replace(/from "(react|react-dom|react\/jsx-runtime)"/g, (_, m) => `from "${pathToFileURL(require.resolve(m)).href}"`))
  return (await import(pathToFileURL(out).href)).default
}

const turn = (i, role, text) => ({ id: `t${i}`, role, text })

test('latestExchange: phases follow the hub state', () => {
  const thread = [turn(0, 'user', 'hi')]
  assert.equal(latestExchange({ thread, sending: true, replyText: '' }).phase, 'thinking')
  assert.equal(latestExchange({ thread, sending: true, streaming: true, replyText: 'Hel' }).phase, 'streaming')
  assert.equal(latestExchange({ thread, sending: false, streaming: false, replyText: 'Hello' }).phase, 'done')
  assert.equal(latestExchange({ thread, replyText: 'The model is unavailable', replyError: true }).phase, 'error')
  const ex = latestExchange({ thread, sending: true, replyText: '' })
  assert.equal(ex.user, 'hi')
  assert.equal(ex.reply, '')
})

test('latestExchange: a resumed thread alone is history, not an exchange', () => {
  const thread = [turn(0, 'user', 'old'), turn(1, 'assistant', 'older answer')]
  const ex = latestExchange({ thread, sending: false, streaming: false, replyText: '' })
  assert.equal(ex.active, false)
  assert.equal(ex.phase, 'none')
  assert.equal(latestExchange({}).active, false)
})

test('latestExchange: older turns stay available above the newest, capped', () => {
  const thread = []
  for (let i = 0; i < 20; i++) thread.push(turn(i, i % 2 ? 'assistant' : 'user', `m${i}`))
  thread.push(turn(20, 'user', 'newest'))
  const ex = latestExchange({ thread, sending: true, replyText: '' })
  assert.equal(ex.user, 'newest')
  assert.equal(ex.previous.length, PREVIOUS_TURNS)
  assert.equal(ex.previous.at(-1).text, 'm19')
})

test('nearBottom: pinned within the slack, free when scrolled up', () => {
  assert.equal(nearBottom({ scrollHeight: 1000, scrollTop: 600, clientHeight: 400 }), true)
  assert.equal(nearBottom({ scrollHeight: 1000, scrollTop: 560, clientHeight: 400 }), true) // 40 px away
  assert.equal(nearBottom({ scrollHeight: 1000, scrollTop: 300, clientHeight: 400 }), false)
  assert.equal(nearBottom(null), true)
})

test('ambient rules: long replies go to the reading panel and stay there while streaming', () => {
  assert.equal(ambientReplyMode(''), 'none')
  assert.equal(ambientReplyMode('Done.'), 'caption')
  assert.equal(ambientReplyMode('x'.repeat(READING_CHARS)), 'caption')
  assert.equal(ambientReplyMode('x'.repeat(READING_CHARS + 1)), 'reading')
  assert.equal(ambientReplyMode('short', { sticky: true }), 'reading', 'no flip back to the big caption mid-stream')
  assert.equal(ambientReplyMode('', { sticky: true }), 'none')
})

test('ambient rules: reading shrinks the orb so text gets the room, never grows it', () => {
  assert.equal(ambientOrbSize(200, { reading: false }), 200)
  assert.equal(ambientOrbSize(200, { reading: true }), 72)
  assert.equal(ambientOrbSize(200, { reading: true, expanded: true }), 48)
  assert.equal(ambientOrbSize(60, { reading: true }), 60)
})

test('LatestExchange renders the reply, the question, an Open conversation button and a way to hide it', async () => {
  const LatestExchange = await load('src/components/LatestExchange.jsx')
  const model = { ex: { active: true, phase: 'streaming', user: 'Summarise <b>the</b> deck', reply: 'First **point** and a long https://example.com/a/very/long/path', previous: [turn(0, 'assistant', 'earlier answer')] }, hidden: false, dismiss() {}, task: null, busy: true }
  const out = renderToStaticMarkup(React.createElement(LatestExchange, { model }))
  assert.match(out, /aria-label="Latest exchange"/)
  assert.match(out, /data-phase="streaming"/)
  assert.match(out, /Summarise &lt;b&gt;the&lt;\/b&gt; deck/, 'user text is escaped')
  assert.match(out, /<strong>point<\/strong>/)
  assert.match(out, /Open conversation/)
  assert.match(out, /aria-label="Hide latest exchange"/)
  assert.match(out, /earlier answer/)
  assert.match(out, /aria-busy="true"/)
})

test('LatestExchange: thinking shows the typing indicator, errors are readable and announced', async () => {
  const LatestExchange = await load('src/components/LatestExchange.jsx')
  const base = { hidden: false, dismiss() {}, task: null }
  const thinking = renderToStaticMarkup(React.createElement(LatestExchange, { model: { ...base, busy: true, ex: { active: true, phase: 'thinking', user: 'q', reply: '', previous: [] } } }))
  assert.match(thinking, /data-testid="typing-indicator"/)
  assert.match(thinking, /Thinking/)
  const failed = renderToStaticMarkup(React.createElement(LatestExchange, { model: { ...base, busy: false, ex: { active: true, phase: 'error', user: 'q', reply: 'The model is unavailable right now.', previous: [] } } }))
  assert.match(failed, /role="alert"/)
  assert.match(failed, /The model is unavailable right now\./)
  assert.match(failed, /Could not finish/)
})

test('CommandCenter: composer shares the content column, cards and the exchange sit above it, panel hides on dismiss', () => {
  const cc = read('src/components/CommandCenter.jsx')
  assert.match(cc, /data-testid="composer-column"/)
  assert.match(cc, /max-w-col space-y-3 px-8/, 'composer aligned with the 960 px content column and its 32 px gutter')
  assert.match(cc, /<LatestExchange model=\{exchange\}/)
  assert.match(cc, /useLatestExchange\(\)/)
  assert.ok(cc.indexOf('<LatestExchange') < cc.indexOf('{bar}'), 'her reply sits above the composer')
  assert.ok(cc.indexOf('Needs your attention') < cc.indexOf('<LatestExchange'), 'approval cards sit above the exchange, right at the composer')
  assert.match(cc, /!exchange\.hidden/)
  assert.match(cc, /data-testid="sidebar-orb"/)
  assert.match(cc, /<OrbHero orbState=\{orb\} size=\{64\}/)
  assert.match(cc, /STATE_LABEL\[orb\]/)
})

test('LatestExchange: bounded, scrolls inside itself, follows the newest text, reduced motion respected', () => {
  const src = read('src/components/LatestExchange.jsx')
  assert.match(src, /max-h-\[min\(36dvh,20rem\)\]/)
  assert.match(src, /overflow-y-auto/)
  assert.match(src, /useStickyScroll\(/)
  assert.match(src, /motion-reduce:scroll-auto/)
  assert.match(src, /motion-reduce:animate-none/)
  assert.match(src, /setView\('conversations'\)/)
})

test('InputBar: grows with the text, hint row only where asked, keeps the 44 px touch targets and the idle name', () => {
  const src = read('src/components/InputBar.jsx')
  assert.match(src, /COMPOSER_MAX_PX/)
  assert.match(src, /el\.style\.height = `\$\{Math\.min\(el\.scrollHeight, COMPOSER_MAX_PX\)\}px`/)
  assert.match(src, /hints = false/)
  assert.match(src, /Speak, or just start typing/)
  assert.match(src, /Connecting to hub…/)
  assert.match(src, /focus-within:ring-2/, 'visible focus ring on the whole composer')
  assert.match(src, /pointer:coarse\)\]:min-h-11/)
  assert.match(src, /isComposing/, 'Enter while composing (IME) does not send')
})

test('Ambient: long replies use the bounded reading panel; the big caption steps down and is never cut at 4 lines', () => {
  const amb = read('src/components/Ambient.jsx')
  assert.match(amb, /<AmbientReply /)
  assert.match(amb, /ambientReplyMode\(replyText/)
  assert.match(amb, /w-full flex-1[^`]*reading \? 'min-h-0 justify-start/, 'the text region is bounded by the layout, not by its content')
  const reply = read('src/components/AmbientReply.jsx')
  for (const re of [/min-h-0 flex-1 overflow-y-auto/, /scroll-smooth/, /motion-reduce:scroll-auto/, /\[overflow-wrap:anywhere\]/, /Show more/, /Show less/, /Open in Ask/, /aria-expanded=\{expanded\}/, /role="alert"/, /overflow-hidden/]) assert.match(reply, re)
  const cap = read('src/components/Caption.jsx')
  assert.doesNotMatch(cap, /line-clamp-4/)
  assert.match(cap, /VOICE_CHARS/)
  for (const f of ['src/components/AmbientReply.jsx', 'src/components/LatestExchange.jsx', 'src/components/useStickyScroll.js']) {
    assert.doesNotMatch(read(f), /dangerouslySetInnerHTML|innerHTML|\bhref=|style=\{\{/, f)
  }
})
