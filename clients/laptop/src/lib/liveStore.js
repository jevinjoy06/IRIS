// Live view store: the wall (tiles on screen), the catalog, and the hub handshake.
// Nothing plays here: tiles only play while a LiveTile component is mounted (LiveView in the Command Center, the mini
// player in Ambient). No autoplay on launch: the wall starts empty and only the user (or a request they made) fills it.
import { useSyncExternalStore } from 'react'
import { hub, actions, getState as appState } from './store'
import { api } from './rest'
import { emptyWall, wallReducer, parseIntent, pickEntry } from './live'

let state = { wall: emptyWall(), catalog: [], origins: null, loaded: false, error: null, mounted: {} }
const listeners = new Set()
export const subscribeLive = (l) => {
  listeners.add(l)
  return () => listeners.delete(l)
}
export const useLive = (sel) => useSyncExternalStore(subscribeLive, () => sel(state))

// ---- the hub's live_view_active flag: true only while a tile component is actually mounted -------------------------
let beat = null
let lastKey = ''
function report(force = false) {
  const ids = Object.keys(state.mounted)
  const key = ids.join(',')
  if (!force && key === lastKey) return
  lastKey = key
  hub.send({ type: 'live_view_state', active: ids.length > 0, ids })
  try { window.irisLive?.setActive(ids.length > 0) } catch { /* not running in Electron */ }
  clearInterval(beat)
  beat = ids.length ? setInterval(() => report(true), 30000) : null // heartbeat only while something is on screen
}
function set(patch) {
  state = { ...state, ...(typeof patch === 'function' ? patch(state) : patch) }
  listeners.forEach((l) => l())
  report()
}
export const tileMounted = (id) => set((s) => ({ mounted: { ...s.mounted, [id]: true } }))
export const tileUnmounted = (id) => set((s) => {
  const m = { ...s.mounted }
  delete m[id]
  return { mounted: m }
})

// ---- catalog ----------------------------------------------------------------------------------------------------
export async function loadCatalog() {
  const r = await api('/api/livecams')
  if (r.ok && Array.isArray(r.data?.cams)) set({ catalog: r.data.cams, origins: r.data.origins || null, loaded: true, error: null })
  else set({ loaded: true, error: r.error || 'The live catalog is not available from this hub.' })
}

// ---- commands (picker, voice, text) -------------------------------------------------------------------------------
export function wallDispatch(action) {
  set((s) => ({ wall: wallReducer(s.wall, action) }))
}

export function liveCommand(cmd) {
  const { action, entry } = cmd
  if (action === 'close') return wallDispatch({ type: 'close' })
  if (action === 'next' || action === 'prev') return wallDispatch({ type: 'cycle', dir: action, list: state.catalog })
  if ((action === 'open' || action === 'add') && entry) {
    wallDispatch({ type: action, entry })
    if (appState().mode === 'command') actions.setView('live') // Ambient shows the docked mini player instead
  }
}

// A signal from the hub tool (the user asked IRIS to show something).
hub.on('live_view', (msg) => {
  if (!msg || typeof msg.action !== 'string') return
  liveCommand({ action: msg.action, entry: msg.entry && typeof msg.entry === 'object' ? msg.entry : null })
})
hub.on('__open', () => report(true))

// Local text intent so 'show me X' works from the input box. Returns true when handled (so it is not sent on).
export async function handleLiveText(text) {
  const intent = parseIntent(text)
  if (!intent) return false
  if (intent.action === 'open' || intent.action === 'add') {
    if (!state.loaded) await loadCatalog()
    const entry = pickEntry(intent.query, state.catalog)
    if (!entry) return false // let the model answer; it can list what exists
    liveCommand({ action: intent.action, entry })
    return true
  }
  liveCommand({ action: intent.action })
  return true
}

// onSend for the input boxes: a live-view phrase is handled here, everything else goes to IRIS as usual.
export async function sendWithLive(text, ...rest) {
  if (typeof text === 'string' && (await handleLiveText(text))) return undefined
  return actions.sendMessage(text, ...rest)
}
