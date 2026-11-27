// NF-09: the client's local copy of the hub's alarms. A local timer, not an action replay: it keeps working with
// the hub down or the window hidden. The hub pushes a full snapshot (`alarm_sync`) on every change; we persist
// it, arm one timer per alarm, and when one fires we ring (onRing) every REPEAT_MS until it is dismissed or
// snoozed, holding a power-save blocker so the machine does not suspend mid-ring.
//
// Everything is injected (clock, timers, blocker, file) so it is testable without Electron.
const fs = require('fs')
const path = require('path')

const MAX_TIMER_MS = 2 ** 31 - 1 - 1000 // setTimeout overflows at 2^31-1 ms (~24.8 days); re-arm in chunks
const REPEAT_MS = 30_000
const MISSED_GRACE_MS = 15 * 60_000 // an alarm that came due while the app was closed still rings if this recent

function createAlarmManager({ now = Date.now, setTimer = setTimeout, clearTimer = clearTimeout, onRing = () => {}, powerBlocker = null, file = null } = {}) {
  const pending = new Map() // id -> { id, label, device, at(ms), local, timer }
  const ringing = new Map() // id -> { alarm, timer }
  let blockerId = null

  function persist() {
    if (!file) return
    try {
      fs.mkdirSync(path.dirname(file), { recursive: true })
      const list = [...pending.values()].map((a) => ({ id: a.id, label: a.label, device: a.device, fire_at: new Date(a.at).toISOString(), local: a.local }))
      fs.writeFileSync(file, JSON.stringify(list), 'utf8')
    } catch (err) {
      console.warn('[iris] could not save alarms:', err.message) // the in-memory timers still work
    }
  }

  function clean(raw) {
    if (!raw || typeof raw !== 'object') return null
    const id = Number(raw.id)
    const at = Date.parse(raw.fire_at)
    if (!Number.isInteger(id) || Number.isNaN(at)) return null
    return { id, label: String(raw.label || 'Alarm').slice(0, 200), device: String(raw.device || ''), at, local: Boolean(raw.local) }
  }

  function arm(a) {
    if (a.timer != null) clearTimer(a.timer)
    const wait = a.at - now()
    a.timer = setTimer(() => {
      a.timer = null
      if (a.at - now() > 1000) return arm(a) // woke early (chunked far-future timer): re-arm
      pending.delete(a.id)
      persist()
      ring(a)
    }, Math.max(0, Math.min(wait, MAX_TIMER_MS)))
  }

  function startBlocker() {
    if (powerBlocker && blockerId == null) blockerId = powerBlocker.start('prevent-app-suspension')
  }

  function stopBlockerIfIdle() {
    if (powerBlocker && blockerId != null && ringing.size === 0) {
      powerBlocker.stop(blockerId)
      blockerId = null
    }
  }

  function ring(a) {
    if (ringing.has(a.id)) return
    startBlocker()
    const entry = { alarm: a, timer: null }
    ringing.set(a.id, entry)
    const beat = () => {
      try {
        onRing({ id: a.id, label: a.label, device: a.device })
      } catch (err) {
        console.warn('[iris] alarm ring handler failed:', err.message)
      }
      entry.timer = setTimer(beat, REPEAT_MS) // loop until dismissed
    }
    beat()
  }

  function stopRinging(id) {
    const entry = ringing.get(id)
    if (!entry) return null
    if (entry.timer != null) clearTimer(entry.timer)
    ringing.delete(id)
    stopBlockerIfIdle()
    return entry.alarm
  }

  function sync(list) {
    if (!Array.isArray(list)) return
    const next = new Map()
    for (const raw of list) {
      const a = clean(raw)
      if (a && !ringing.has(a.id)) next.set(a.id, a)
    }
    for (const a of pending.values()) {
      if (a.timer != null) clearTimer(a.timer)
      if (a.local && !next.has(a.id)) next.set(a.id, a) // a local snooze survives until the hub says otherwise
    }
    pending.clear()
    for (const a of next.values()) {
      pending.set(a.id, a)
      arm(a)
    }
    persist()
  }

  function load() {
    if (!file) return
    let list
    try {
      list = JSON.parse(fs.readFileSync(file, 'utf8'))
    } catch {
      return // no file yet, or unreadable: start empty
    }
    if (!Array.isArray(list)) return
    for (const raw of list) {
      const a = clean(raw)
      if (!a || pending.has(a.id)) continue
      if (a.at <= now() && now() - a.at > MISSED_GRACE_MS) continue // stale: do not wake the owner for yesterday
      pending.set(a.id, a)
      arm(a)
    }
    persist()
  }

  function dismiss(id) {
    const a = stopRinging(id)
    return a ? { ok: true, id } : { ok: false, error: `alarm ${id} is not ringing` }
  }

  function snooze(id, minutes = 9) {
    const m = Number(minutes)
    if (!Number.isFinite(m) || m < 1 || m > 120) return { ok: false, error: 'snooze must be 1 to 120 minutes' }
    const a = stopRinging(id)
    if (!a) return { ok: false, error: `alarm ${id} is not ringing` }
    const snoozed = { ...a, at: now() + m * 60_000, local: true, timer: null }
    pending.set(id, snoozed)
    arm(snoozed)
    persist()
    return { ok: true, id, fire_at: new Date(snoozed.at).toISOString() }
  }

  return { sync, load, dismiss, snooze, ringing: () => [...ringing.values()].map((e) => ({ id: e.alarm.id, label: e.alarm.label })) }
}

module.exports = { createAlarmManager, MAX_TIMER_MS, REPEAT_MS, MISSED_GRACE_MS }
