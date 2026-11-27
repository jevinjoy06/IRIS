// R2-07 L1: Ctrl+Shift+L "what am I looking at". Captures ONE window picture in memory and hands it to the renderer; the
// hub's screen_explain (L2) answers about it. Rules:
//   * Only on that keypress. Nothing runs in the background, nothing is polled.
//   * The window title is checked against the private-app list (same list as clients/laptop/context_sensor.py, pinned by
//     tests/test_lookhere_denylist.py) BEFORE any picture is read. A private window gives no picture at all.
//   * The picture is never written to disk; it lives in the event payload only until the renderer has used it.
//   * IRIS's own windows are never captured.
// Everything Electron-specific is injected so this is testable without a display.
const PRIVATE_APPS = require('./private_apps.json')

const ACCELERATOR = 'Control+Shift+L'
const COOLDOWN_MS = 1500
const MAX_B64 = 6_000_000      // same cap as hub/tools/screen_context.py MAX_IMAGE_B64
const THUMB = { width: 1280, height: 800 }

function isPrivate(title, extra = []) {
  const hay = String(title || '').toLowerCase()
  return [...PRIVATE_APPS, ...extra].some((p) => typeof p === 'string' && p.trim() && hay.includes(p.trim().toLowerCase()))
}

// The front-most real window: Electron lists windows in z-order on Windows; skip IRIS's own and untitled ones.
function pickSource(sources, ownIds = [], ownTitles = ['IRIS', 'IRIS quick capture']) {
  return (Array.isArray(sources) ? sources : []).find((s) => s && typeof s.name === 'string' && s.name.trim() && !ownIds.includes(s.id) && !ownTitles.includes(s.name.trim())) || null
}

function createLookHere({ globalShortcut, desktopCapturer, getOwnIds = () => [], onEvent, flash = () => {}, now = Date.now, accelerator = ACCELERATOR, extraPrivate = () => [], log = () => {}, liveActive = () => false }) {
  let last = 0
  let busy = false

  async function look() {
    if (busy || now() - last < COOLDOWN_MS) return { state: 'ignored' }
    busy = true
    last = now()
    try {
      // Live view: while a live tile is on screen IRIS never captures the screen (it must not 'see' a stream).
      if (liveActive()) return emit({ state: 'refused', message: 'A live view is on screen, so IRIS will not look at it. Close the live view first.' })
      let sources
      try {
        sources = await desktopCapturer.getSources({ types: ['window'], thumbnailSize: THUMB, fetchWindowIcons: false })
      } catch (e) {
        log(`look: could not list windows (${e?.code || e?.message || 'error'})`)
        return emit({ state: 'error', message: 'IRIS could not see your windows.' })
      }
      const src = pickSource(sources, getOwnIds())
      if (!src) return emit({ state: 'error', message: 'There is no other window to look at.' })
      // Denylist first, before the thumbnail is read or encoded: a private window yields no picture at all.
      if (isPrivate(src.name, extraPrivate())) return emit({ state: 'refused', message: 'That window looks private, so IRIS will not look at it.' })
      let image
      try {
        const buf = src.thumbnail && !src.thumbnail.isEmpty() ? src.thumbnail.toJPEG(80) : null
        image = buf ? buf.toString('base64') : null
      } catch {
        image = null
      }
      if (!image) return emit({ state: 'error', message: 'The window picture was empty.' })
      if (image.length > MAX_B64) return emit({ state: 'error', message: 'The window picture was too large.' })
      try { flash() } catch { /* a missing flash never blocks the capture */ }
      return emit({ state: 'captured', window: src.name.slice(0, 200), image_b64: image, ts: now() })
    } finally {
      busy = false
    }
  }

  function emit(ev) {
    try { onEvent(ev) } catch (e) { log(`look: event handler failed (${e?.message || 'error'})`) }
    return ev
  }

  function register() {
    const ok = globalShortcut.register(accelerator, () => { look().catch((e) => log(`look failed: ${e?.message || e}`)) })
    if (!ok) log(`${accelerator} is taken by another app; the look hotkey is disabled`)
    return ok
  }

  return { register, look, accelerator }
}

module.exports = { createLookHere, isPrivate, pickSource, ACCELERATOR, PRIVATE_APPS, MAX_B64 }
