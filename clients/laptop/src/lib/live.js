// Live view: pure logic (no DOM, no network) shared by the player components and the node tests.
// HARD RULES (docs/LIVE-VIEW.md): view only. This code never draws a stream to a canvas and never captures, samples,
// records or analyses it; test/liveview_rules.test.mjs greps the player sources for the forbidden APIs.

export const MAX_TILES = 4
export const KINDS = ['hls', 'youtube-live', 'embed']
export const YOUTUBE_EMBED_ORIGIN = 'https://www.youtube-nocookie.com'
const YT_ID = /^[A-Za-z0-9_-]{11}$/

// What a catalog entry plays as, or null for anything we do not know (unknown kinds are refused, never guessed).
export function kindDispatch(entry) {
  if (!entry || typeof entry !== 'object') return null
  if (entry.kind === 'hls') return 'hls'
  if (entry.kind === 'youtube-live') return 'youtube'
  if (entry.kind === 'embed') return 'embed'
  return null
}

export function originOf(url) {
  try {
    const u = new URL(url)
    if (u.protocol !== 'https:' || u.username || u.password || u.port) return null
    return u.origin
  } catch {
    return null
  }
}

// The one origin a tile may contact (the hub computes the same value as `origin`; we re-derive it).
export function entryOrigin(entry) {
  if (kindDispatch(entry) === 'youtube') return YOUTUBE_EMBED_ORIGIN
  return originOf(entry?.url)
}

// A tile is playable only when the play URL is https on exactly the entry's own origin.
export function playable(entry) {
  const kind = kindDispatch(entry)
  if (!kind) return false
  const origin = entryOrigin(entry)
  if (!origin) return false
  if (kind === 'youtube') {
    const id = new URL(entry.url).searchParams.get('v')
    return YT_ID.test(id || '') && originOf(entry.play_url) === YOUTUBE_EMBED_ORIGIN
  }
  return originOf(entry.play_url || entry.url) === origin
}

// Only what an embedded player needs: no top-navigation, no popups, no forms, no downloads, no modals.
export const frameSandbox = () => 'allow-scripts allow-same-origin'
export const FRAME_ALLOW = 'autoplay; encrypted-media; fullscreen'
export const FRAME_REFERRER = 'strict-origin-when-cross-origin'

// postMessage commands for YouTube's player (enablejsapi=1). The target origin is always the YouTube embed origin.
export function youtubeCommand(action) {
  const map = { play: 'playVideo', pause: 'pauseVideo', mute: 'mute', unmute: 'unMute' }
  const func = map[action]
  return func ? JSON.stringify({ event: 'command', func, args: [] }) : null
}

// ---- tile layout -----------------------------------------------------------------------------------------------
export function layoutFor(n) {
  const k = Math.max(0, Math.min(MAX_TILES, n | 0))
  if (k <= 1) return { cols: 1, rows: 1, slots: 1 }
  if (k === 2) return { cols: 2, rows: 1, slots: 2 }
  return { cols: 2, rows: 2, slots: 4 }
}

// ---- wall state (reducer) --------------------------------------------------------------------------------------
// state: { tiles: [entry], focus: index, muted: {id:true}, paused: {id:true} }
export const emptyWall = () => ({ tiles: [], focus: 0, muted: {}, paused: {} })

export function wallReducer(state, action) {
  const { tiles } = state
  switch (action.type) {
    case 'open': // replace the wall with one tile
      return playable(action.entry) ? { ...emptyWall(), tiles: [action.entry] } : state
    case 'add': {
      if (!playable(action.entry)) return state
      const at = tiles.findIndex((t) => t.id === action.entry.id)
      if (at >= 0) return { ...state, focus: at }
      const next = tiles.length >= MAX_TILES ? [...tiles.slice(1), action.entry] : [...tiles, action.entry]
      // A wall starts muted: several soundtracks at once is never wanted.
      return { ...state, tiles: next, focus: next.length - 1, muted: next.length > 1 ? { ...state.muted, [action.entry.id]: true } : state.muted }
    }
    case 'remove': {
      const next = tiles.filter((t) => t.id !== action.id)
      return { ...state, tiles: next, focus: Math.min(state.focus, Math.max(0, next.length - 1)) }
    }
    case 'close':
      return emptyWall()
    case 'cycle': { // next/prev camera in the catalog order, replacing the focused tile
      const list = action.list || []
      if (!tiles.length || !list.length) return state
      const cur = tiles[state.focus] || tiles[0]
      const at = Math.max(0, list.findIndex((e) => e.id === cur.id))
      const step = action.dir === 'prev' ? -1 : 1
      for (let i = 1; i <= list.length; i += 1) {
        const cand = list[(((at + step * i) % list.length) + list.length) % list.length]
        if (!tiles.some((t) => t.id === cand.id) && playable(cand)) {
          return { ...state, tiles: tiles.map((t, j) => (j === state.focus ? cand : t)) }
        }
      }
      return state
    }
    case 'toggle': { // pause or mute for one tile
      const key = action.what === 'mute' ? 'muted' : 'paused'
      return { ...state, [key]: { ...state[key], [action.id]: !state[key][action.id] } }
    }
    default:
      return state
  }
}

// ---- Content-Security-Policy for the player frames --------------------------------------------------------------
// Generated from the catalog (a copy of hub/livecams/catalog.json). Only https origins of catalog entries.
export function originsFromCatalog(entries) {
  const frame = new Set()
  const media = new Set()
  for (const e of Array.isArray(entries) ? entries : []) {
    if (!e || !KINDS.includes(e.kind)) continue
    const o = entryOrigin(e)
    if (!o) continue
    if (e.kind === 'hls') media.add(o)
    else frame.add(o)
  }
  return { frame: [...frame].sort(), media: [...media].sort() }
}

// Apply the catalog's origins to a page CSP: frame-src for embeds, media-src and connect-src for direct streams (hls.js
// fetches the manifest and segments). The page's other directives stay as they are.
export function buildCsp(baseCsp, origins) {
  const strip = (csp, name) => csp.replace(new RegExp(`(^|;)\\s*${name}\\s[^;]*`, 'g'), '$1').replace(/;\s*;/g, ';')
  let csp = strip(strip(String(baseCsp), 'frame-src'), 'media-src').trim().replace(/;$/, '')
  const frame = origins.frame.length ? origins.frame.join(' ') : "'none'"
  const media = ['blob:', ...origins.media].join(' ')
  csp += `; frame-src ${frame}; media-src ${media}`
  return csp
}

// ---- intents ----------------------------------------------------------------------------------------------------
// Local, deterministic text intents: 'show me X', 'add X to the wall', 'close the live view', 'next cam'.
export function parseIntent(text) {
  const t = String(text || '').trim().toLowerCase().replace(/[.!?]+$/, '')
  if (!t || t.length > 120) return null
  if (/^(close|hide|stop|exit)( the)? (live( view| feed| cam| cams)?|wall|stream|camera|cam)$/.test(t)) return { action: 'close' }
  if (/^(next|another)( cam| camera| view| stream)?$/.test(t)) return { action: 'next' }
  if (/^(previous|prev|last)( cam| camera| view| stream)$/.test(t)) return { action: 'prev' }
  let m = t.match(/^add (.+?)( to the wall| to the live view| to the grid)$/) || t.match(/^add (.+? (?:cam|camera|feed|stream))$/)
  if (m) return { action: 'add', query: m[1].trim() }
  m = t.match(/^(?:show|pull up|open|put on|bring up|let me see|can i see)(?: me)? (?:the )?(.+)$/)
  if (m && /\b(live|cam|cams|camera|cameras|feed|stream|webcam|webcams|iss|space station)\b/.test(m[1])) return { action: 'open', query: m[1].trim() }
  m = t.match(/^(?:live|watch)(?: view| cams?| feed)? (?:of |in |at |from )?(.+)$/)
  if (m && m[1].length > 1) return { action: 'open', query: m[1].trim() }
  return null
}

// Client-side pick for a text intent (same idea as hub/livecams.match, kept tiny): every word must hit.
const STOP = new Set(['live', 'cam', 'cams', 'camera', 'cameras', 'feed', 'stream', 'in', 'of', 'at', 'the', 'a', 'to', 'wall', 'view', 'webcam', 'webcams', 'from'])
const SYN = { nyc: 'new york', ny: 'new york', iss: 'international space station', dc: 'washington', philly: 'philadelphia' }
export function pickEntry(query, entries) {
  const words = String(query || '').toLowerCase().replace(/[^a-z0-9 ]+/g, ' ').split(/\s+/).filter((w) => w && !STOP.has(w))
  if (!words.length) return null
  for (const e of entries || []) {
    const hay = ` ${[e.name, e.place, e.region, ...(e.tags || [])].join(' ').toLowerCase().replace(/[^a-z0-9 ]+/g, ' ')} `
    // a word hits as itself or as its synonym ('nyc' -> 'new york')
    if (words.every((w) => hay.includes(` ${w}`) || (SYN[w] && hay.includes(` ${SYN[w]}`)))) return e
  }
  return null
}
