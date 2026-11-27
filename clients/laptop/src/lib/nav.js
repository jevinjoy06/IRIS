// Command Center information architecture (r7 section 2, tidied in the menu cleanup: docs/ui/menu-cleanup.md).
//
// Six daily places and a pinned Settings entry are always visible. Everything else sits under ONE collapsed "More" (small
// headings), and the admin/labs places sit under a separate "Advanced" that does not exist until a grant or Labs turns it on.
// A *place* can cover several of today's flat *view ids* as tabs. Persisted `view` values, palette targets and
// `actions.goto(view)` keep working unchanged: placeOf(viewId) says which place (and tab) an old id lives in.
// To add a view: see "How to add a new view" in docs/ui/menu-cleanup.md. The command palette lists every place and tab.
//
import { isHiddenByLabs } from './labs.js'

// Interim note: a place's tab bodies are today's views. Later chunks (Needs you, Scheduled, Home, School, Permissions)
// replace those bodies; this table is the one place that changes.

/** @typedef {{ view: string, label: string }} Tab */
/** @typedef {{ id: string, label: string, icon: string, group: 'primary'|'more'|'advanced'|'bottom', section?: string, view: string, tabs?: Tab[],
 *   gate?: 'admin'|'courses'|'mail'|'workshop', scrollTo?: string, aliases?: string[], title?: string }} Place */

/** @type {Place[]} */
export const PLACES = [
  { id: 'today', label: 'Today', icon: 'sun', group: 'primary', view: 'today', aliases: ['proactive', 'noticed'],
    tabs: [{ view: 'today', label: 'Today' }, { view: 'proactive', label: 'What IRIS noticed' }] },
  { id: 'ask', label: 'Ask', icon: 'chat', group: 'primary', view: 'conversations', aliases: ['conversations', 'chat', 'history'] },
  { id: 'needs', label: 'Needs you', icon: 'bell', group: 'primary', view: 'needs', aliases: ['approvals', 'decisions', 'waiting'] },
  { id: 'tasks', label: 'Tasks', icon: 'tasks', group: 'primary', view: 'tasks', aliases: ['goals'],
    tabs: [{ view: 'tasks', label: 'Tasks' }, { view: 'goals', label: 'Goals' }] },
  { id: 'memory', label: 'Memory', icon: 'memory', group: 'primary', view: 'memory', aliases: ['inbox', 'captured', 'privacy', 'forget'],
    tabs: [{ view: 'memory', label: 'What IRIS knows' }, { view: 'inbox', label: 'Captured' }, { view: 'privacy', label: 'Privacy' }] },
  { id: 'connections', label: 'Connections', icon: 'plug', group: 'primary', view: 'connections', aliases: ['accounts', 'services', 'mcp'] },

  { id: 'scheduled', label: 'Scheduled', icon: 'bolt', group: 'more', section: 'Automations', view: 'scheduled', aliases: ['scheduled', 'scenes', 'skills', 'routines', 'watches', 'automations', 'alarms', 'upcoming'],
    tabs: [{ view: 'scheduled', label: 'Upcoming' }, { view: 'scenes', label: 'Routines' }, { view: 'skills', label: 'Skills' }, { view: 'watches', label: 'Watches' }, { view: 'automations', label: 'Automations' }] },
  { id: 'home', label: 'Home & devices', icon: 'devices', group: 'more', section: 'Automations', view: 'devices', aliases: ['devices', 'health', 'machines', 'rooms'],
    tabs: [{ view: 'devices', label: 'Devices' }, { view: 'health', label: 'Health' }] },
  { id: 'live', label: 'Live', icon: 'signal', group: 'more', section: 'Feeds and school', view: 'live', aliases: ['streams', 'livefeeds'],
    tabs: [{ view: 'live', label: 'Live' }, { view: 'livefeeds', label: 'Live feeds' }] },
  { id: 'school', label: 'School', icon: 'book', group: 'more', section: 'Feeds and school', view: 'assignments', gate: 'courses', aliases: ['assignments', 'courses', 'cards', 'flashcards'],
    tabs: [{ view: 'assignments', label: 'Assignments' }, { view: 'courses', label: 'Courses' }, { view: 'cards', label: 'Flashcards' }] },
  { id: 'mail', label: 'Mail', icon: 'send', group: 'more', section: 'Feeds and school', view: 'mail', gate: 'mail', aliases: ['email', 'inbox'] },
  { id: 'permissions', label: 'Permissions', icon: 'lock', group: 'more', section: 'Safety', view: 'settings', scrollTo: 'Autonomy', aliases: ['autonomy', 'rules', 'independence'] },

  { id: 'workshop', label: 'Tool Workshop', icon: 'tool', group: 'advanced', section: 'labs', view: 'workshop', gate: 'workshop', aliases: ['forge', 'tools', 'toolforge'] },
  { id: 'hub-health', label: 'Health', icon: 'alert', group: 'advanced', section: 'hub', view: 'system', gate: 'admin', aliases: ['system', 'telemetry', 'incidents'] },
  { id: 'hub-models', label: 'Models & access', icon: 'models', group: 'advanced', section: 'hub', view: 'models', gate: 'admin', aliases: ['models', 'log', 'activity', 'access', 'pairing'],
    tabs: [{ view: 'models', label: 'Models' }, { view: 'log', label: 'Activity' }] },

  { id: 'settings', label: 'Settings', icon: 'settings', group: 'bottom', view: 'settings', aliases: ['about', 'help', 'support', 'labs', 'voice', 'appearance', 'theme'],
    tabs: [{ view: 'settings', label: 'Settings' }, { view: 'help', label: 'Help' }, { view: 'about', label: 'About' }] },
]

// View ids the app has always accepted (persisted `view`, palette targets, deep links) plus the interim Needs you queue.
export const OLD_VIEW_IDS = [
  'today', 'tasks', 'goals', 'inbox', 'mail', 'conversations', 'devices', 'proactive', 'connections', 'live', 'livefeeds', 'scenes', 'skills',
  'assignments', 'courses', 'cards', 'memory', 'privacy', 'system', 'health', 'models', 'log', 'settings', 'help', 'about', 'needs', 'scheduled', 'watches', 'automations', 'workshop',
]

const ctxDefaults = { admin: false, hasCourses: false, hasMail: false, workshop: false, labs: true }

/** Labs (V1-01): views whose feature is off are neither listed nor routable. A place keeps its visible tabs; if all are hidden it goes. */
export function withLabs(place, labsEnabled) {
  const views = place.tabs ? place.tabs.map((t) => t.view) : [place.view]
  const keep = views.filter((v) => !isHiddenByLabs(v, labsEnabled))
  if (keep.length === 0) return null
  if (keep.length === views.length) return place
  const tabs = place.tabs.filter((t) => keep.includes(t.view))
  return { ...place, view: keep.includes(place.view) ? place.view : keep[0], tabs }
}

export function isVisible(place, ctx = {}) {
  const c = { ...ctxDefaults, ...ctx }
  if (!withLabs(place, c.labs)) return false
  if (place.gate === 'admin') return c.admin === true
  if (place.gate === 'courses') return c.hasCourses === true
  if (place.gate === 'mail') return c.hasMail === true
  if (place.gate === 'workshop') return c.workshop === true // Labs on AND the hub confirmed this device is the owner (see workshop/hooks.js)
  return true
}

/** Places grouped for the sidebar, hidden ones removed. `hubLabel` is "Hub · this PC" on the hub, else "Hub (remote)". */
export function groups(ctx = {}) {
  const labs = ctx.labs ?? true
  const vis = PLACES.filter((p) => isVisible(p, ctx)).map((p) => withLabs(p, labs))
  const by = (g) => vis.filter((p) => p.group === g)
  return {
    primary: by('primary'),
    more: by('more'),
    advanced: by('advanced'),
    bottom: by('bottom'),
    hubLabel: ctx.isHub ? 'Hub · this PC' : 'Hub (remote)',
  }
}

/** Heading for a section key. 'hub' is the dynamic hub label; 'labs' is the experimental group. */
export function sectionTitle(key, hubLabel) {
  return key === 'hub' ? hubLabel : key === 'labs' ? 'Labs' : key
}

/** A list of places split into titled sections (order of first appearance). */
export function sectionsOf(list, hubLabel) {
  const out = []
  for (const p of list) {
    const key = p.section || ''
    let sec = out.find((x) => x.key === key)
    if (!sec) { sec = { key, title: key ? sectionTitle(key, hubLabel) : '', items: [] }; out.push(sec) }
    sec.items.push(p)
  }
  return out
}

/**
 * Everything the sidebar draws, in tab order. `currentId` is the place you are in: it is always listed (even if its data went
 * away) and, when its group is collapsed, it stays visible on its own so you can see where you are. `open` = { more, advanced }.
 */
export function navLayout(ctx = {}, currentId = null, open = {}) {
  const g = groups(ctx)
  const cur = currentId ? PLACES.find((p) => p.id === currentId) : null
  const withCur = (list, grp) => (cur && cur.group === grp && !list.some((p) => p.id === cur.id) ? [...list, cur] : list)
  const more = withCur(g.more, 'more')
  const advanced = withCur(g.advanced, 'advanced')
  const shown = (list, isOpen) => (isOpen ? list : list.filter((p) => cur && p.id === cur.id))
  const part = (id, label, list, isOpen) => ({ id, label, total: list.length, open: !!isOpen, sections: list.length ? sectionsOf(shown(list, isOpen), g.hubLabel) : [] })
  return {
    primary: g.primary,
    more: part('nav-more', 'More', more, open.more),
    advanced: part('nav-advanced', 'Advanced', advanced, open.advanced),
    bottom: g.bottom,
    hubLabel: g.hubLabel,
  }
}

/** Which place (and tab) a view id lives in. Unknown ids fall back to Today. Permissions shares Settings' view: Settings wins. */
export function placeOf(viewId) {
  for (const p of PLACES) {
    if (p.id === 'permissions') continue
    if (p.view === viewId || (p.tabs || []).some((t) => t.view === viewId)) return { place: p, tab: viewId }
  }
  return { place: PLACES[0], tab: PLACES[0].view }
}

/** Every old id maps to a place; a persisted id that is not a known view becomes the first place's view. */
export function normalizeView(viewId, labsEnabled = true) {
  if (!OLD_VIEW_IDS.includes(viewId)) return 'today'
  if (!isHiddenByLabs(viewId, labsEnabled)) return viewId
  // A hidden view is not routable: land on the first visible tab of its place, else Today.
  const p = withLabs(placeOf(viewId).place, labsEnabled)
  return p ? p.view : 'today'
}

/** Palette rows: every place and every tab is a result; old names are keywords so "Proactive", "Log" still find them. */
export function navEntries(ctx = {}) {
  const out = []
  for (const p0 of PLACES.filter((x) => isVisible(x, ctx))) {
    const p = withLabs(p0, ctx.labs ?? true)
    out.push({ id: p.id, label: p.label, view: p.view, scrollTo: p.scrollTo, aliases: p.aliases || [] })
    for (const t of (p.tabs || []).slice(1)) out.push({ id: `${p.id}:${t.view}`, label: `${p.label} › ${t.label}`, view: t.view, aliases: [t.view] })
  }
  return out
}

/** Palette items (group "Go to") for navEntries; old names ride along as keywords. */
export function paletteItems(ctx = {}) {
  return navEntries(ctx).map((e) => ({
    id: `go:${e.id}`, group: 'Go to', title: e.label, hint: `Open ${e.label}`, keywords: e.aliases.join(' '),
    run: { view: e.view, scrollTo: e.scrollTo },
  }))
}

/** Which gated places have content, from the probe results (each argument is a hub JSON body or null). */
export function presence({ courses, assignments, cards, mailBuckets } = {}) {
  const len = (v, k) => (Array.isArray(v) ? v.length : Array.isArray(v?.[k]) ? v[k].length : 0)
  return {
    hasCourses: len(courses, 'courses') + len(assignments, 'assignments') + len(cards, 'cards') + len(cards, 'drafts') + len(cards, 'decks') > 0,
    hasMail: Number(mailBuckets) > 0,
  }
}

/** One amber line for the approval bar: "IRIS is waiting for you: <what> (+N more)". `what` is the hub's reason, never raw JSON. */
export function waitingLine(confirmations = [], deviceRequests = []) {
  const n = confirmations.length + deviceRequests.length
  if (!n) return null
  const first = confirmations[0]
  const raw = first ? (first.kind === 'plan' ? 'A plan to approve' : first.sentence || first.reason || 'A decision') : 'A device wants to connect'
  const what = String(raw).trim().replace(/\s+/g, ' ')
  return { count: n, what: what.length > 90 ? `${what.slice(0, 89)}…` : what }
}
