// Menu cleanup (docs/ui/menu-cleanup.md): the sidebar is six daily places + Settings, one collapsed More, and an Advanced
// group that only exists for an admin grant or Labs. These tests pin the item set per feature state, the Tab order, the
// aria structure and that nothing became unreachable.
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import { PLACES, OLD_VIEW_IDS, groups, navLayout, navEntries, paletteItems, placeOf, normalizeView } from '../src/lib/nav.js'

const ALL = { admin: true, hasCourses: true, hasMail: true, workshop: true, labs: true, isHub: true }
const ids = (l) => l.map((p) => p.id)
const flat = (layout) => [
  ...layout.primary,
  ...layout.more.sections.flatMap((s) => s.items),
  ...layout.advanced.sections.flatMap((s) => s.items),
  ...layout.bottom,
]
const OPEN = { more: true, advanced: true }
const src = (f) => fs.readFileSync(new URL(f, import.meta.url), 'utf8')

test('item set per feature state (everything expanded)', () => {
  const at = (ctx) => ids(flat(navLayout(ctx, null, OPEN)))
  const base = ['today', 'ask', 'needs', 'tasks', 'memory', 'connections', 'scheduled', 'home', 'live', 'permissions', 'settings']
  assert.deepEqual(at({}), base, 'defaults: no School, Mail, Advanced')
  assert.deepEqual(at({ admin: true }), [...base.slice(0, -1), 'hub-health', 'hub-models', 'settings'])
  assert.deepEqual(at({ workshop: true, labs: true }).filter((i) => i === 'workshop'), ['workshop'])
  assert.ok(!at({ workshop: true, labs: false }).includes('workshop'), 'Labs off beats a hub yes')
  assert.equal(at(ALL).length, PLACES.length, 'everything on lists every place exactly once')
})

test('Labs off: non-Labs items are exactly the same list and Advanced draws nothing', () => {
  const off = navLayout({ labs: false }, null, OPEN)
  const on = navLayout({ labs: true }, null, OPEN)
  assert.equal(off.advanced.total, 0)
  assert.deepEqual(off.advanced.sections, [])
  assert.deepEqual(ids(flat(off)).filter((i) => i !== 'workshop'), ids(flat(on)).filter((i) => i !== 'workshop'))
  // The Workshop never changes the six daily places, More or Settings: it can only add to Advanced.
  const w = navLayout({ labs: true, workshop: true }, null, OPEN)
  assert.deepEqual(ids(w.primary), ids(on.primary))
  assert.deepEqual(ids(w.more.sections.flatMap((s) => s.items)), ids(on.more.sections.flatMap((s) => s.items)))
  assert.deepEqual(ids(w.bottom), ids(on.bottom))
})

test('collapsed by default: only the daily places and Settings are listed; the current place stays visible', () => {
  const closed = navLayout(ALL, null, {})
  assert.deepEqual(ids(flat(closed)), ['today', 'ask', 'needs', 'tasks', 'memory', 'connections', 'settings'])
  assert.ok(closed.more.total > 0 && closed.advanced.total > 0, 'the disclosures exist, collapsed')
  const inMore = navLayout(ALL, 'scheduled', {})
  assert.deepEqual(ids(inMore.more.sections.flatMap((s) => s.items)), ['scheduled'])
  const inAdv = navLayout(ALL, 'hub-models', {})
  assert.deepEqual(ids(inAdv.advanced.sections.flatMap((s) => s.items)), ['hub-models'])
  // A place whose data went away is still listed while you are in it.
  assert.deepEqual(ids(navLayout({}, 'school', {}).more.sections.flatMap((s) => s.items)), ['school'])
})

test('short primary nav: at most 6 daily places + Settings; sections have plain headings', () => {
  const g = groups(ALL)
  assert.ok(g.primary.length <= 6)
  assert.equal(g.bottom.length, 1)
  const l = navLayout(ALL, null, OPEN)
  assert.deepEqual(l.more.sections.map((s) => s.title), ['Automations', 'Feeds and school', 'Safety'])
  assert.deepEqual(l.advanced.sections.map((s) => s.title), ['Labs', 'Hub · this PC'])
  for (const t of [...l.more.sections, ...l.advanced.sections].map((s) => s.title)) assert.ok(t.length <= 20, t)
})

test('keyboard (Tab) order is the visual order: daily, More, Advanced, Settings', () => {
  const order = flat(navLayout(ALL, null, OPEN))
  const rank = { primary: 0, more: 1, advanced: 2, bottom: 3 }
  const ranks = order.map((p) => rank[p.group])
  assert.deepEqual(ranks, [...ranks].sort((a, b) => a - b))
})

test('aria: nav landmark, lists, disclosure buttons with aria-expanded/controls, one current page, arrow keys, reduced motion', () => {
  const cc = src('../src/components/CommandCenter.jsx')
  assert.match(cc, /<nav[^>]*aria-label="Command Center"/)
  assert.match(cc, /aria-current=\{current \? 'page' : undefined\}/)
  assert.match(cc, /aria-expanded=\{open\}/)
  assert.match(cc, /aria-controls=\{part\.id\}/)
  assert.match(cc, /<ul className="space-y-0\.5">/)
  assert.match(cc, /role="group"/)
  assert.match(cc, /onKeyDown=\{navKeys\}/)
  for (const k of ['ArrowDown', 'ArrowUp', 'Home', 'End']) assert.ok(cc.includes(`'${k}'`), k)
  assert.match(cc, /motion-reduce:transition-none/)
  assert.doesNotMatch(cc, /disabled=\{current\.group/, 'disclosure buttons are never disabled')
  assert.equal((cc.match(/bg-attn px-1\.5/g) || []).length, 1, 'the only filled badge is Needs you')
  assert.doesNotMatch(cc, /badgeKind === 'running'/, 'no count on Tasks: badges only where actionable')
})

test('every previously reachable view is still reachable from the sidebar (place or tab) or the palette', () => {
  const entries = navEntries(ALL)
  const pal = paletteItems(ALL)
  for (const v of OLD_VIEW_IDS) {
    assert.ok(entries.some((e) => e.view === v), `${v} has a palette/nav entry`)
    assert.ok(pal.some((i) => i.run.view === v), `${v} is a palette result`)
    assert.equal(placeOf(v).tab, v, `${v} resolves to a place and tab`)
    assert.equal(normalizeView(v, true), v, `${v} still routes`)
  }
  // And every place is directly in the sidebar once More and Advanced are open.
  const listed = new Set(ids(flat(navLayout(ALL, null, OPEN))))
  for (const p of PLACES) assert.ok(listed.has(p.id), `${p.id} listed`)
})

test('palette lists what the sidebar hides, with old names as keywords', () => {
  const titles = paletteItems(ALL).map((i) => i.title)
  for (const t of ['Scheduled', 'Home & devices', 'Permissions', 'Live', 'Tool Workshop', 'Models & access']) assert.ok(titles.includes(t), t)
  assert.ok(!paletteItems({}).some((i) => i.run.view === 'workshop'), 'still gated: not listed without access')
})

test('worst-case labels: short enough for the 232px sidebar, truncating, Settings pinned outside the scroll area', () => {
  for (const l of PLACES.map((p) => p.label)) assert.ok(l.length <= 18, `${l} fits one line`)
  const cc = src('../src/components/CommandCenter.jsx')
  assert.match(cc, /min-w-0 flex-1 truncate/, 'long labels truncate instead of widening the sidebar')
  assert.match(cc, /<ul className="space-y-0\.5 border-t/, 'Settings is pinned outside the scroll area')
})

test('Settings page is grouped into collapsible sections without dropping a setting', () => {
  const sv = src('../src/views/SettingsView.jsx')
  for (const t of ['General', 'Connection and access', 'Permissions', 'Advanced']) assert.match(sv, new RegExp(`<Group title="${t}"`))
  for (const t of ['Quiet mode', 'Theme', 'Text size', 'Hub', 'Access', '<AccessPanel', '<ConnectionsSummary', '<AutonomyPanel', '<LexiconPanel', '<LabsSection', '<McpSection']) assert.ok(sv.includes(t), t)
  assert.match(sv, /closest\('details'\)/, 'a palette jump into a closed group opens it')
})
