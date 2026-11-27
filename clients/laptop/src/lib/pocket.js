// Pocket mode (synthesis R6 P07b): the phone layout of the IRIS client. Pure helpers; the view is views/PocketView.jsx.
//
// The phone is a PWA served by the hub (/app/). It opens straight to "Needs you". Approving from a phone is the same
// decision as on the desktop (the hub enforces scopes and single-use args hashes); the phone layout only adds friction
// where a thumb is clumsy: an always-confirm approval is a 1 s HOLD, and a home-security approval is not offered at all.

import { isAlwaysConfirm } from './refresh.js'

export const POCKET_MAX_WIDTH = 640 // px: at or under this, a browser window (not Electron) uses the phone layout
export const HOLD_MS = 1000
export const POCKET_TABS = ['needs', 'done', 'today', 'ask']
export const TAB_LABEL = { needs: 'Needs you', done: 'Done', today: 'Today', ask: 'Ask' }

// The phone layout is for a narrow viewport in a browser/PWA. The Electron app keeps its own layouts at any size.
export function isPocketLayout({ width, electron }) {
  return !electron && Number.isFinite(width) && width > 0 && width <= POCKET_MAX_WIDTH
}

// Home security is a physical-world action: v1 never approves it from a phone (decision D4). The desktop shows it.
export const phoneCanApprove = (a) => !!a && a.domain !== 'home_security'

// Always-confirm approvals need a 1 s hold; everything else is a normal tap.
export const needsHold = (a) => isAlwaysConfirm(a)

// Hold-to-approve as a pure state machine so it can be tested without a DOM: press at t0, release or cancel any time.
// `fired` is true once, at the first poll >= HOLD_MS after a press that has not been released.
export function holdState({ pressedAt, now, fired = false }) {
  if (pressedAt == null) return { progress: 0, ready: false, fire: false }
  const elapsed = Math.max(0, now - pressedAt)
  const ready = elapsed >= HOLD_MS
  return { progress: Math.min(1, elapsed / HOLD_MS), ready, fire: ready && !fired }
}

// The "Needs you" badge: live confirmations on screen + pending approvals.
export const needsCount = ({ confirmations = 0, approvals = 0 }) => Math.max(0, confirmations | 0) + Math.max(0, approvals | 0)

// "Done": recent finished tasks, newest first, one line each. Titles/summaries are model/third-party text: plain text only.
export function doneItems(tasks, limit = 20) {
  const clean = (v, n) => (typeof v === 'string' ? v.replace(/[\u0000-\u001f\u007f<>]/g, ' ').trim().slice(0, n) : '')
  return (Array.isArray(tasks) ? tasks : [])
    .filter((t) => t && t.status && t.status !== 'running')
    .slice(0, limit)
    .map((t) => ({ id: String(t.id), title: clean(t.title, 120) || 'Task', ok: t.status === 'done', summary: clean(t.summary, 200), at: t.finishedAt || '' }))
}
