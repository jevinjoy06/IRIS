// Labs: the app-side half of hub/labs.py (V1-01). The hub owns the truth (GET /api/labs); this file only decides which
// views to show. LABS_VIEWS must list exactly the client_views of hub/labs.py MANIFEST (test/labs.test.mjs checks the
// pairing against a fixture generated from the manifest, and tests/test_labs.py checks the hub side).
//
// Pure: no React, no fetch.

// view id (CommandCenter NAV id, or "section:<name>" for a Settings section) -> labs feature id
export const LABS_VIEWS = {
  live: 'live_ingest',
  scenes: 'homes',
  courses: 'study',
  assignments: 'study',
  cards: 'study',
  'section:mcp': 'mcp',
  workshop: 'tool_forge',
}

// Not showing a view is never an error: unknown state (still loading) hides, an older hub without /api/labs shows
// everything (that hub has no labs concept, so nothing was ever hidden).
export function labsState(res) {
  if (!res) return { enabled: false, features: [], known: false }
  if (res.missing) return { enabled: true, features: [], known: false }
  const d = res.data
  if (!d || typeof d !== 'object') return { enabled: false, features: [], known: false }
  return { enabled: d.enabled === true, features: Array.isArray(d.features) ? d.features : [], known: true }
}

export function isHiddenByLabs(id, enabled) {
  return !enabled && Object.prototype.hasOwnProperty.call(LABS_VIEWS, id)
}

export function visibleNav(nav, enabled) {
  return nav.filter((n) => !isHiddenByLabs(n[0], enabled))
}

// A view that is hidden is not routable: fall back to the first visible one.
export function resolveView(nav, view, enabled) {
  const vis = visibleNav(nav, enabled)
  return vis.find((n) => n[0] === view) || vis[0]
}
