'use strict'
// R3-02b: a global "presence key" chord. One press sends ONE `presence_approve` signal to the renderer, which
// forwards it to the hub. The hub decides (single pending card, ordinary risk, fresh physical input, rate limit);
// this module only owns the chord: strict validation, a 5 s local rate limit, and no card id (a press cannot
// name a card). Default chord Control+Alt+Enter; set config `presence_chord` to "" to switch it off.

const DEFAULT_CHORD = 'Control+Alt+Enter'
const MIN_INTERVAL_MS = 5000
const MODIFIERS = new Set(['Control', 'Ctrl', 'Alt', 'Shift', 'Super', 'Meta', 'Command', 'Cmd', 'CommandOrControl', 'CmdOrCtrl'])

// A usable chord has at least two modifiers and exactly one plain key, so a stray single key can never approve.
function validateChord(chord) {
  if (typeof chord !== 'string' || chord.length > 40) return false
  const parts = chord.split('+').map((p) => p.trim())
  if (parts.some((p) => !p)) return false
  const mods = parts.filter((p) => MODIFIERS.has(p))
  const keys = parts.filter((p) => !MODIFIERS.has(p))
  return mods.length >= 2 && keys.length === 1 && /^[A-Za-z0-9]$|^(Enter|Return|Space|Tab|F\d{1,2})$/.test(keys[0])
}

function resolveChord(configured) {
  if (configured === undefined || configured === null) return DEFAULT_CHORD
  if (configured === '' || configured === false) return null // explicitly off
  return validateChord(configured) ? configured : DEFAULT_CHORD
}

// register({globalShortcut, chord, send, now}) -> { ok, chord }. `send()` is called at most once per 5 s.
function registerPresenceKey({ globalShortcut, chord, send, now = Date.now }) {
  const accel = resolveChord(chord)
  if (!accel) return { ok: false, chord: null, reason: 'disabled' }
  let last = -Infinity
  let ok = false
  try {
    ok = globalShortcut.register(accel, () => {
      const t = now()
      if (t - last < MIN_INTERVAL_MS) return
      last = t
      send()
    })
  } catch (err) {
    return { ok: false, chord: accel, reason: String(err && err.message ? err.message : err) }
  }
  return { ok: Boolean(ok), chord: accel, reason: ok ? null : 'taken' }
}

module.exports = { registerPresenceKey, validateChord, resolveChord, DEFAULT_CHORD, MIN_INTERVAL_MS }
