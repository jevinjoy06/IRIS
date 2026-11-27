// Tool Workshop (Labs tool_forge) UI. Same harness as components.test.mjs: esbuild bundles the JSX, react-dom/server renders
// static markup (effects do not run, so every state the dialog can be in is also reachable through props), pure logic in
// src/lib/workshop.js is tested directly, and the REST wrapper is exercised against a stubbed fetch.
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
const W = await import(pathToFileURL(path.join(ROOT, 'src/lib/workshop.js')).href)
const NAV = await import(pathToFileURL(path.join(ROOT, 'src/lib/nav.js')).href)

async function loadNs(rel) {
  const out = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'iris-ws-')), 'bundle.mjs')
  await esbuild.build({
    entryPoints: [path.join(ROOT, rel)], outfile: out, bundle: true, format: 'esm', platform: 'node', jsx: 'automatic',
    external: ['react', 'react-dom', 'react/jsx-runtime'], logLevel: 'silent',
    define: { 'import.meta.env': '{"DEV":false}' }, loader: { '.js': 'jsx' },
  })
  fs.writeFileSync(out, fs.readFileSync(out, 'utf8').replace(/from "(react|react-dom|react\/jsx-runtime)"/g, (_, m) => `from "${pathToFileURL(require.resolve(m)).href}"`))
  return import(pathToFileURL(out).href)
}
const html = (C, props) => renderToStaticMarkup(React.createElement(C, props))

const BIDI = String.fromCodePoint(0x202e)
const ZW = String.fromCodePoint(0x200b)
const HOSTILE = [
  '<img src=x onerror=alert(1)>',
  '<script>alert(1)</script>',
  '[click me](https://evil.example/steal) **bold**',
  `txt${BIDI}gnp.exe`,
  `zero${ZW}width`,
]
const BIG = 'A'.repeat(10 * 1024)
const HASH = 'abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789'

const manifest = (over = {}) => ({
  name: 'tidy_downloads', title: HOSTILE[0], description: HOSTILE[2], egress: 'local',
  permissions: { tools: ['file_search', HOSTILE[1]], paths_read: ['~/Downloads'], paths_write: [], hosts: [], commands: [] },
  limits: { wall_s: 10, broker_calls: 3, calls_per_day: 20 },
  provenance: { author: 'iris', session_taint: 'web', imported_from: '' },
  ...over,
})
const detail = (over = {}) => ({
  name: 'tidy_downloads', title: HOSTILE[0], tier: 'quarantined', hash: HASH, effective_risk: ['destructive'], summary: HOSTILE[2], plain_summary: `Sorts files ${HOSTILE[3]}`,
  integrity_ok: true, tier_by: 'system', tier_reason: '', created_at: 1, versions: [{ hash: HASH, tier: 'quarantined', created_at: 1 }, { hash: 'f'.repeat(64), tier: 'draft', created_at: 2 }],
  manifest: manifest(), code: `print("hi")\n${HOSTILE[0]}\n# ${BIDI}evil\n# ${ZW}hidden\n${BIG}`, tests: 'assert True',
  what_it_can_touch: [HOSTILE[0], 'It uses no other IRIS tools.'], diff: { against: 'a'.repeat(64), code: `+${HOSTILE[1]}\n-old`, manifest: '', truncated: false },
  test_report: { passed: true, quality_ok: true, cases_run: 7, mutants_killed: 9, mutants_total: 10, summary: HOSTILE[0], reasons: [HOSTILE[2]] },
  provenance_banner: `Written by iris. ${HOSTILE[0]}`, next_rung: 'approved_per_call', ...over,
})
const card = (over = {}) => ({ card: 'nonce123', shown_at: 1000, hash: HASH, to: 'approved_per_call', from: 'quarantined', min_wait_s: 5, expires_in_s: 600, type_to_confirm: `tidy_downloads ${HASH.slice(0, 6)}`, title: HOSTILE[0], ...over })

function inert(out, where) {
  assert.doesNotMatch(out, /<img/i, `${where}: <img`)
  assert.doesNotMatch(out, /<script/i, `${where}: <script`)
  const bare = out.replace(/="[^"]*"/g, '=""') // attribute values are quoted text; only real attribute NAMES matter
  assert.doesNotMatch(bare, /<[a-z][^>]*\sonerror\s*=/i, `${where}: onerror attribute`)
  assert.doesNotMatch(out, /href="https:\/\/evil/i, `${where}: markdown link became a link`)
  assert.doesNotMatch(out, /<a[\s>]/i, `${where}: anchor`)
  assert.equal(out.includes(BIDI), false, `${where}: raw bidi override`)
  assert.equal(out.includes(ZW), false, `${where}: raw zero-width space`)
}

// ---------------------------------------------------------------------------------------------------------------- gating
test('nav: Tool Workshop is in Advanced only for the owner with Labs on; default layout is unchanged', () => {
  const ids = (l) => l.map((p) => p.id)
  const adv = (ctx) => ids(NAV.groups(ctx).advanced)
  assert.deepEqual(adv({}), [], 'default: no Advanced group at all')
  assert.deepEqual(ids(NAV.navLayout({}).advanced.sections), [], 'default: Advanced draws nothing')
  assert.ok(!adv({ labs: true, workshop: false }).includes('workshop'))
  assert.ok(adv({ labs: true, workshop: true }).includes('workshop'))
  assert.ok(!adv({ labs: false, workshop: true }).includes('workshop'), 'Labs off hides it even if the hub said yes')
  assert.equal(NAV.normalizeView('workshop', false), 'today', 'not routable with Labs off')
  assert.equal(NAV.normalizeView('workshop', true), 'workshop')
  assert.ok(!NAV.paletteItems({ admin: true, labs: true }).some((i) => i.run.view === 'workshop'), 'palette does not list it without access')
})

test('workshopAllowed: Labs on AND the owner-only status answered 200', () => {
  assert.equal(W.workshopAllowed(true, { ok: true, status: 200 }), true)
  assert.equal(W.workshopAllowed(false, { ok: true }), false)
  assert.equal(W.workshopAllowed(true, { ok: false, status: 403 }), false, 'not the owner')
  assert.equal(W.workshopAllowed(true, { ok: false, missing: true, status: 404 }), false, 'forge off')
  assert.equal(W.workshopAllowed(true, null), false)
})

test('view renders nothing when hidden; notice is always present otherwise; forge-off shows the empty state', async () => {
  const { WorkshopShell } = await loadNs('src/views/WorkshopView.jsx')
  assert.equal(html(WorkshopShell, { state: 'hidden' }), '')
  for (const state of ['loading', 'off', 'error', 'ready']) {
    const out = html(WorkshopShell, { state, tools: [], proposals: [], children: React.createElement('p', null, 'body') })
    assert.ok(out.includes(W.NOTICE), `${state}: dry-run notice`)
  }
  const off = html(WorkshopShell, { state: 'off', tools: [], proposals: [] })
  assert.match(off, /The Workshop is off/)
  assert.doesNotMatch(off, /<p>body/)
  assert.equal(W.forgeOff({ enabled: false }), true)
  assert.equal(W.forgeOff({ enabled: true, labs: true, kill: { killed: true } }), true, 'kill switch')
  assert.equal(W.forgeOff({ enabled: true, labs: true, kill: { killed: false } }), false)
})

// ---------------------------------------------------------------------------------------------------------------- text
test('visibleChars: bidi, zero-width and control characters become visible escapes; code view keeps line breaks', () => {
  assert.equal(W.visibleChars(`a${BIDI}b`), 'a\\u202eb')
  assert.equal(W.visibleChars(`a${ZW}b`), 'a\\u200bb')
  assert.equal(W.visibleChars('a\u0007b'), 'a\\u0007b')
  assert.equal(W.visibleChars(String.fromCodePoint(0xe0041)), '\\u{e0041}')
  assert.equal(W.visibleChars('a\nb\tc', { keepBreaks: true }), 'a\nb\tc')
  assert.equal(W.visibleChars('a\nb'), 'a\\u000ab')
  assert.equal(W.oneLine(`  x \n  y${BIDI} `), 'x y\\u202e')
  assert.ok(W.oneLine(BIG, 100).length <= 103)
  const c = W.codeLines(`l1\nl2${BIDI}\n`, 1)
  assert.equal(c.lines.length, 1)
  assert.equal(c.total, 3)
  assert.equal(c.hidden, 1)
})

test('API strings are inert text everywhere: list, detail, approval form, proposals, import', async () => {
  const ToolList = (await loadNs('src/workshop/ToolList.jsx')).default
  const ToolDetail = (await loadNs('src/workshop/ToolDetail.jsx')).default
  const { ApprovalForm } = await loadNs('src/workshop/ApprovalDialog.jsx')
  const Proposals = (await loadNs('src/workshop/Proposals.jsx')).default
  const ImportPanel = (await loadNs('src/workshop/ImportPanel.jsx')).default

  const row = { name: HOSTILE[3], tier: 'quarantined', hash: HASH, effective_risk: ['outbound'], summary: `${HOSTILE[0]} ${HOSTILE[2]} ${BIG}`, title: HOSTILE[0] }
  const list = html(ToolList, { tools: [row, { ...row, name: 'x', summary: HOSTILE.join(' ') }], onOpen: () => {} })
  inert(list, 'list')
  assert.match(list, /&lt;img/, 'the markup is shown as text')
  assert.ok(list.length < 4000, '10 KB string is capped in the list')
  assert.match(list, /\\u202e/, 'bidi override visible as an escape')

  const out = html(ToolDetail, { name: 'tidy_downloads', initial: { ok: true, status: 200, data: detail() } })
  inert(out, 'detail')
  assert.match(out, /\\u202e/)
  assert.match(out, /\\u200b/)
  assert.match(out, /hidden or direction-changing character/, 'code view warns')
  assert.ok(out.length < 60000, '10 KB code line is bounded (first page + show more)')
  assert.match(out, /Show more|lines shown/)

  const form = html(ApprovalForm, { name: HOSTILE[3], detail: detail(), card: card(), remainingS: 2, typed: '', onTyped() {}, onConfirm() {}, onCancel() {} })
  inert(form, 'approval form')

  const props = html(Proposals, { proposals: [{ id: 'fp_0123456789ab', status: 'pending', sentence: `${HOSTILE.join(' ')} ${BIG}` }] })
  inert(props, 'proposals')
  assert.ok(props.length < 4000)

  inert(html(ImportPanel, {}), 'import')
  const o = W.importOutcome({ ok: false, status: 422, data: { ok: false, code: 'bad', reason: HOSTILE.join(' ') } })
  assert.doesNotMatch(o.detail, new RegExp(`[${BIDI}${ZW}]`))
})

test('detail page: plain summary, tier badge, risk, provenance banner, created-by label, report, code, diff, no raw title heading', async () => {
  const ToolDetail = (await loadNs('src/workshop/ToolDetail.jsx')).default
  const out = html(ToolDetail, { name: 'tidy_downloads', initial: { ok: true, status: 200, data: detail() } })
  assert.match(out, /data-tier="quarantined"/)
  assert.match(out, /Ready for you to check/)
  assert.match(out, /Can change or delete things/)
  assert.match(out, /Created by IRIS/)
  assert.match(out, /Written while IRIS was reading outside content/)
  assert.match(out, /reading a web page while it wrote this tool/)
  assert.match(out, /Not written on this hub|Written by iris/)
  assert.match(out, /Its own checks pass/)
  assert.match(out, /7 test cases ran\. 9 of 10 deliberate breakages caught \(90%\)/)
  assert.match(out, /Code \(read only\)/)
  assert.match(out, /Code changes/)
  assert.match(out, /Explain this/)
  assert.match(out, /file_search/, 'declared tool hops')
  assert.match(out, /Sorts files/, 'plain summary')
  const h3 = out.match(/<h3 id="tool-title"[^>]*>(.*?)<\/h3>/)[1]
  assert.match(h3, /tidy_downloads/, 'the heading is the hub-checked name')
  assert.doesNotMatch(h3, /img/, 'model-written title is never the heading')
  assert.match(out, /aria-label="Code, read only,/)
  // owner actions for a quarantined tool
  assert.match(out, /Review and approve/)
  assert.match(out, /Send back/)
  assert.match(out, /Retire/)
  assert.match(out, /Export/)
  // a tampered version is not approvable
  const bad = html(ToolDetail, { name: 'tidy_downloads', initial: { ok: true, status: 200, data: detail({ integrity_ok: false, manifest: null, code: '', next_rung: 'approved_per_call' }) } })
  assert.match(bad, /Failed its safety check/)
})

test('no taint banner when the tool was written in a clean session', () => {
  assert.equal(W.taintBanner(detail({ manifest: manifest({ provenance: { author: 'iris', session_taint: 'none' } }) })), null)
  for (const t of ['web', 'file', 'voice', 'session']) assert.match(W.taintBanner(detail({ manifest: manifest({ provenance: { session_taint: t } }) })), /Read the code yourself/)
})

test('tier and risk explain text exists for every tier and risk', () => {
  for (const t of ['draft', 'quarantined', 'approved_per_call', 'approved_for_task', 'trusted', 'suspended', 'retired', 'rejected']) {
    assert.ok(W.TIERS[t].label && W.TIERS[t].explain && W.TIERS[t].mark, t)
  }
  assert.match(W.tierInfo('weird').explain, /switched off/)
  for (const r of ['destructive', 'outbound', 'spend']) assert.match(W.riskList([r])[0].explain, /dry-run/)
})

// ---------------------------------------------------------------------------------------------------------------- approval
test('countdown comes from the hub clock, not from this device clock', () => {
  const realNow = Date.now
  try {
    for (const skew of [0, 3600_000, -3600_000]) {
      Date.now = () => realNow() + skew
      assert.equal(W.cardClock(card({ shown_at: 5000, server_now: 5001 }), 0).remainingS, 4)
      assert.equal(W.cardClock(card({ shown_at: 5000, server_now: 5001 }), 2000).remainingS, 2)
      assert.equal(W.cardClock(card({ shown_at: 5000, server_now: 5001 }), 4000).remainingS, 0)
    }
  } finally { Date.now = realNow }
  // no server_now: assume it was just shown (never shorter than the hub's wait)
  assert.equal(W.cardClock(card({ shown_at: 5000 }), 0).remainingS, 5)
  assert.equal(W.cardClock(card({ shown_at: 5000 }), 1200).remainingS, 4)
  // a card that has been open longer than its life is expired
  assert.equal(W.cardClock(card({ shown_at: 5000, server_now: 5000, expires_in_s: 600 }), 601_000).expired, true)
})

test('confirm is enabled only when BOTH the wait is over and the exact text is typed', () => {
  const phrase = `tidy_downloads ${HASH.slice(0, 6)}`
  const ok = { remainingS: 0, typed: phrase, phrase }
  assert.equal(W.confirmState(ok).enabled, true)
  assert.equal(W.confirmState({ ...ok, remainingS: 1 }).enabled, false, 'text right, wait not over')
  assert.equal(W.confirmState({ ...ok, typed: '' }).enabled, false, 'wait over, nothing typed')
  assert.equal(W.confirmState({ ...ok, typed: 'tidy_downloads abcdeX' }).enabled, false, 'wrong text')
  assert.equal(W.confirmState({ ...ok, typed: `${phrase}x` }).enabled, false)
  assert.equal(W.confirmState({ ...ok, typed: 'tidy_downloads' }).enabled, false, 'name without code')
  assert.equal(W.confirmState({ ...ok, typed: `tidy_downloads ${HASH.slice(0, 6)}` }).enabled, false, 'no-break space is not a space')
  assert.equal(W.confirmState({ ...ok, typed: `  ${phrase.toUpperCase()}  ` }).enabled, true, 'same trim and case rule as the hub')
  assert.equal(W.confirmState({ ...ok, busy: true }).enabled, false)
  assert.equal(W.confirmState({ ...ok, expired: true }).enabled, false)
  assert.equal(W.confirmState({ ...ok, burned: true }).enabled, false)
  assert.equal(W.confirmState({ remainingS: 0, typed: phrase, phrase: '' }).enabled, false, 'no phrase from the hub: never enabled')
})

test('approval form: button disabled until the wait is over and the text matches; shows the exact text, hash prefix, risk, hops, banner', async () => {
  const { ApprovalForm } = await loadNs('src/workshop/ApprovalDialog.jsx')
  const phrase = `tidy_downloads ${HASH.slice(0, 6)}`
  const base = { name: 'tidy_downloads', detail: detail(), card: card(), onTyped() {}, onConfirm() {}, onCancel() {} }
  const btn = (out) => out.match(/<button[^>]*data-testid="confirm"[^>]*>/)[0]
  const wait = html(ApprovalForm, { ...base, remainingS: 3, typed: phrase })
  assert.match(btn(wait), /disabled=""/)
  assert.match(wait, /in 3 seconds/)
  assert.match(wait, /Wait 3 more seconds/)
  const wrong = html(ApprovalForm, { ...base, remainingS: 0, typed: 'tidy_downloads zzzzzz' })
  assert.match(btn(wrong), /disabled=""/)
  assert.match(wrong, /Type the exact text shown above/)
  const ready = html(ApprovalForm, { ...base, remainingS: 0, typed: phrase })
  assert.doesNotMatch(btn(ready), /\sdisabled=""/)
  assert.match(ready, /You can confirm now/)
  // contents of the card
  assert.ok(ready.includes(`data-testid="phrase"`))
  assert.match(ready, new RegExp(`>${phrase}<`), 'exact text to type is shown')
  assert.match(ready, /abcdef/, 'hash prefix')
  assert.match(ready, /Can change or delete things/)
  assert.match(ready, /file_search/)
  assert.match(ready, /Written while IRIS was reading outside content/)
  assert.match(ready, /role="dialog"|id="forge-approve-title"/)
  assert.match(ready, /tabindex="-1"/, 'heading can take focus')
  // wrong-attempt count and a voided card
  const w2 = html(ApprovalForm, { ...base, remainingS: 0, typed: 'x', wrong: 2 })
  assert.match(w2, /2 of 3 wrong/)
  const burned = html(ApprovalForm, { ...base, remainingS: 0, typed: phrase, burned: true })
  assert.match(btn(burned), /disabled=""/)
  assert.match(burned, /card is void/)
})

test('every error status is mapped to a plain-language message', () => {
  const cases = [
    [{ status: 403, data: { code: 'title_mismatch' } }, /not the confirmation text/],
    [{ status: 403, data: {} }, /Only the owner/],
    [{ status: 403, data: { code: 'card_expired' } }, /expired/],
    [{ status: 404, missing: true, data: null }, /not available/],
    [{ status: 404, data: { code: 'unknown_version' } }, /no longer exists/],
    [{ status: 409, data: { code: 'stale_hash' } }, /changed/],
    [{ status: 409, data: { code: 'above_max_tier' } }, /settings/],
    [{ status: 409, data: { code: 'confirm_required' } }, /new version/],
    [{ status: 409, data: {} }, /different state/],
    [{ status: 413, data: {} }, /too big/],
    [{ status: 422, data: {} }, /refused/],
    [{ status: 425, data: { code: 'too_early', retry_after_s: 2.2 } }, /\(3s\)/],
    [{ status: 429, data: { code: 'rate_limited' } }, /Too many tries/],
    [{ status: 401, data: null }, /not signed in/],
    [{ status: 500, data: null }, /Nothing was changed/],
    [{ status: 504, data: null }, /too long/],
    [{ status: 0, data: null }, /Could not reach the hub/],
  ]
  for (const [res, re] of cases) {
    const f = W.failure(res)
    assert.match(f.message, re, JSON.stringify(res))
    assert.doesNotMatch(f.message, /\bHTTP\b|\b(40\d|50\d)\b/, 'no bare status numbers in owner text')
  }
  assert.equal(W.failure({ status: 425, data: { retry_after_s: 2.2 } }).retryAfterS, 2.2)
  assert.equal(W.failure({ status: 403, data: { code: 'title_mismatch', reason: `bad ${BIDI}` } }).detail.includes(BIDI), false)
})

// ---------------------------------------------------------------------------------------------------------------- REST + flows
function stubFetch(handler) {
  const calls = []
  const prev = globalThis.fetch
  globalThis.fetch = async (url, init = {}) => {
    const body = init.body ? JSON.parse(init.body) : undefined
    calls.push({ url: String(url), method: init.method || 'GET', body })
    const { status = 200, json = {} } = await handler(String(url), init.method || 'GET', body)
    return { ok: status >= 200 && status < 300, status, json: async () => json, headers: new Map() }
  }
  return { calls, restore: () => { globalThis.fetch = prev } }
}

test('approve posts exactly what the hub expects; 425 and wrong text come back with codes', async () => {
  const { forge } = await loadNs('src/workshop/forgeApi.js')
  const s = stubFetch(() => ({ status: 403, json: { ok: false, refused: true, code: 'title_mismatch', reason: 'type it' } }))
  try {
    const r = await forge.approve('tidy_downloads', { hash: HASH, to: 'approved_per_call', typed_confirm: 'x', shown_at: 1000, card: 'nonce123' })
    assert.equal(r.status, 403)
    assert.equal(W.failure(r).code, 'title_mismatch')
    assert.equal(s.calls[0].method, 'POST')
    assert.match(s.calls[0].url, /\/api\/forge\/tools\/tidy_downloads\/approve$/)
    assert.deepEqual(Object.keys(s.calls[0].body).sort(), ['card', 'hash', 'shown_at', 'to', 'typed_confirm'])
    await forge.card('tidy_downloads', HASH, 'approved_per_call')
    assert.equal(s.calls[1].method, 'POST')
    assert.match(s.calls[1].url, /\/api\/forge\/tools\/tidy_downloads\/card$/)
    assert.deepEqual(s.calls[1].body, { hash: HASH, to: 'approved_per_call' })
  } finally { s.restore() }
})

test('import: a name collision asks for the ADD VERSION text, and only the exact text is sent with consent', async () => {
  const { forge } = await loadNs('src/workshop/forgeApi.js')
  const phrase = 'ADD VERSION tidy_downloads'
  const s = stubFetch((url, m, body) => (!body.allow_new_version
    ? { status: 422, json: { ok: false, status: 'refused', code: 'name_collision', name: 'tidy_downloads', reason: 'exists' } }
    : body.add_version_confirm === phrase
      ? { status: 200, json: { ok: true, status: 'imported', code: 'ok', name: 'tidy_downloads', hash: HASH, tier: 'quarantined', exporter: 'laptop', provenance: 'import', warnings: [] } }
      : { status: 409, json: { ok: false, status: 'refused', code: 'confirm_required', name: 'tidy_downloads', type_to_confirm: phrase, reason: 'adds a version' } }))
  try {
    const plain = W.importOutcome(await forge.importBundle('QUJD'))
    assert.equal(plain.kind, 'collision', 'a collision is offered, never added silently')
    const first = W.importOutcome(await forge.importBundle('QUJD', { allowNewVersion: true, addVersionConfirm: '' }))
    assert.equal(first.kind, 'confirm')
    assert.equal(first.phrase, phrase)
    const wrongText = W.importOutcome(await forge.importBundle('QUJD', { allowNewVersion: true, addVersionConfirm: 'add version tidy_downloads' }))
    assert.equal(wrongText.kind, 'confirm', 'wrong text is refused by the hub')
    assert.equal(W.phraseMatches('add version tidy_downloads', phrase, { caseSensitive: true }), false, 'strict for ADD VERSION')
    assert.equal(W.phraseMatches(`  ${phrase}  `, phrase, { caseSensitive: true }), true)
    const second = W.importOutcome(await forge.importBundle('QUJD', { allowNewVersion: true, addVersionConfirm: phrase }))
    assert.equal(second.kind, 'ok')
    assert.match(second.text, /Ready for you to check/)
    assert.equal(s.calls[3].body.add_version_confirm, phrase)
    assert.equal(s.calls[3].body.bundle_b64, 'QUJD')
    assert.deepEqual(Object.keys(s.calls[3].body).sort(), ['add_version_confirm', 'allow_new_version', 'bundle_b64'], 'never sends keys, tier or risk')
  } finally { s.restore() }
  assert.equal(W.pinnedKeyStatus({ ok: false, data: { code: 'untrusted_key' } }).tone, 'fail')
  assert.equal(W.importOutcome({ ok: false, status: 422, data: { code: 'untrusted_key', reason: 'no' } }).kind, 'error')
  assert.equal(W.toBase64(new Uint8Array([65, 66, 67])), 'QUJD')
})

test('import panel renders the pinned-key note and the starts-as-check rule', async () => {
  const ImportPanel = (await loadNs('src/workshop/ImportPanel.jsx')).default
  const out = html(ImportPanel, {})
  assert.match(out, /key you pinned/)
  assert.match(out, /Ready for you to check/)
  assert.match(out, /type="file"/)
})

test('proposals: accept, decline and dismiss use the decide route; accept only queues', async () => {
  const { forge } = await loadNs('src/workshop/forgeApi.js')
  const Proposals = (await loadNs('src/workshop/Proposals.jsx')).default
  const out = html(Proposals, { proposals: [{ id: 'fp_0123456789ab', status: 'pending', sentence: 'You sort downloads often.' }] })
  assert.match(out, /Yes, write it/)
  assert.match(out, /Not now/)
  assert.match(out, /Dismiss/)
  assert.match(out, /only puts the writing in a queue/)
  assert.match(out, /aria-label="Accept: You sort downloads often\."/)
  assert.equal(html(Proposals, { proposals: [] }), '')
  const s = stubFetch(() => ({ status: 200, json: { ok: true, status: 'accepted' } }))
  try {
    for (const d of ['accepted', 'declined', 'dismissed']) await forge.decide('fp_0123456789ab', d)
    assert.deepEqual(s.calls.map((c) => c.body.decision), ['accepted', 'declined', 'dismissed'])
    assert.ok(s.calls.every((c) => c.method === 'POST' && /\/api\/forge\/proposals\/fp_0123456789ab\/decide$/.test(c.url)))
  } finally { s.restore() }
})

test('reject, retire, demote and export use the owner routes with the exact version', async () => {
  const { forge } = await loadNs('src/workshop/forgeApi.js')
  const s = stubFetch(() => ({ status: 200, json: { ok: true } }))
  try {
    await forge.reject('t', HASH); await forge.retire('t', HASH); await forge.demote('t', HASH, 'quarantined')
    assert.deepEqual(s.calls.map((c) => c.url.split('/api/forge')[1]), ['/tools/t/reject', '/tools/t/retire', '/tools/t/demote'])
    assert.deepEqual(s.calls[2].body, { hash: HASH, to: 'quarantined' })
    assert.deepEqual(s.calls[0].body, { hash: HASH })                      // no reason: the field is absent, not empty
    await forge.reject('t', HASH, '  too broad  '); await forge.demote('t', HASH, 'quarantined', 'x'.repeat(500))
    assert.deepEqual(s.calls[3].body, { hash: HASH, reason: 'too broad' })
    assert.equal(s.calls[4].body.reason.length, 200)
  } finally { s.restore() }
  const A = W.actionsFor ? W.actionsFor : (await loadNs('src/workshop/ToolDetail.jsx')).actionsFor
  assert.equal(A('draft', 'quarantined').approve, true)
  assert.equal(A('trusted', null).approve, false)
  assert.deepEqual(A('trusted', null).demote, ['approved_for_task', 'approved_per_call', 'quarantined', 'suspended'])
  assert.equal(A('retired', 'quarantined').retire, false)
})

// ---------------------------------------------------------------------------------------------------------------- needs you
test('Needs you: quarantined tools and pending proposals become items that open the Workshop; nothing else does', async () => {
  const items = W.forgeNeeds(
    [{ name: 'tidy_downloads', tier: 'quarantined', title: HOSTILE[0] }, { name: 'x', tier: 'trusted' }, { name: 'y', tier: 'draft' }],
    [{ id: 'fp_0123456789ab', status: 'pending', sentence: HOSTILE[3] }, { id: 'fp_1', status: 'accepted', sentence: 's' }],
  )
  assert.deepEqual(items.map((i) => i.kind), ['forge_review', 'forge_proposal'])
  assert.equal(items[0].text, 'tidy_downloads is ready for you to check')
  assert.equal(items[0].name, 'tidy_downloads')
  assert.ok(!items.some((i) => i.text.includes(BIDI)))
  assert.deepEqual(W.forgeNeeds(null, undefined), [])
  const { ForgeGroup } = await loadNs('src/views/NeedsYouView.jsx')
  const out = html(ForgeGroup, { items })
  assert.match(out, /Tool Workshop/)
  assert.match(out, /Open and review/)
  assert.match(out, /tidy_downloads is ready for you to check/)
  assert.doesNotMatch(out, /Approve/, 'never an inline Approve button')
  inert(out, 'needs-you')
  const src = fs.readFileSync(path.join(ROOT, 'src/views/NeedsYouView.jsx'), 'utf8')
  assert.match(src, /useForgeNeeds\(ws\.allowed/, 'gated on the same access check as the nav')
})

// ---------------------------------------------------------------------------------------------------------------- source rules
test('no raw-HTML path or hub-controlled link in the Workshop files', () => {
  const files = ['src/views/WorkshopView.jsx', 'src/lib/workshop.js', ...fs.readdirSync(path.join(ROOT, 'src/workshop')).map((f) => `src/workshop/${f}`)]
  assert.ok(files.length >= 9)
  for (const f of files) {
    const src = fs.readFileSync(path.join(ROOT, f), 'utf8')
    assert.doesNotMatch(src, /dangerouslySetInnerHTML/, f)
    assert.doesNotMatch(src, /\.innerHTML|\.outerHTML|insertAdjacentHTML|document\.write|\beval\(|new Function\(/, f)
    assert.doesNotMatch(src, /\bhref=\{/, `${f}: no dynamic links`)
    assert.doesNotMatch(src, /window\.open|location\.href\s*=/, f)
  }
  const nv = fs.readFileSync(path.join(ROOT, 'src/views/NeedsYouView.jsx'), 'utf8')
  assert.doesNotMatch(nv, /dangerouslySetInnerHTML/)
})

test('accessibility basics: dialog semantics, reduced motion, labelled controls', () => {
  const dlg = fs.readFileSync(path.join(ROOT, 'src/workshop/ApprovalDialog.jsx'), 'utf8')
  assert.match(dlg, /role="dialog"/)
  assert.match(dlg, /aria-modal="true"/)
  assert.match(dlg, /aria-labelledby="forge-approve-title"/)
  assert.match(dlg, /e\.key === 'Escape'/)
  assert.match(dlg, /e\.key !== 'Tab'/, 'focus is trapped')
  assert.match(dlg, /opener\.current\?\.focus/, 'focus returns to the opener')
  for (const f of fs.readdirSync(path.join(ROOT, 'src/workshop'))) {
    const src = fs.readFileSync(path.join(ROOT, 'src/workshop', f), 'utf8')
    assert.doesNotMatch(src, /\banimate-|transition-|\bspin\b|animation/, `${f}: no motion to reduce`)
  }
})
