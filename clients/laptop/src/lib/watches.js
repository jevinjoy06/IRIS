// Watches (notify-on-change): pure helpers for the Watches tab. Page text is third-party data: it is only ever shown
// through plainText() inside a Fenced block, never as markdown or links.
import { plainText } from './autonomy.js'

const STATUS = {
  active: ['Active', 'ok'], paused: ['Paused', 'plain'], proposed: ['Proposed', 'warn'], error: ['Error', 'warn'],
  expired: ['Expired', 'plain'],
}
const KIND = { web: 'Web page', feed: 'Feed', file: 'File', folder: 'Folder' }

export function watchStatus(status) {
  const [label, tone] = STATUS[status] || [String(status || 'Unknown'), 'plain']
  return { label, tone }
}

// "12 min ago" style, tolerant of junk and clock skew.
export function ago(iso, now = Date.now()) {
  const t = Date.parse(iso || '')
  if (!Number.isFinite(t)) return 'never'
  const s = Math.max(0, Math.round((now - t) / 1000))
  if (s < 60) return 'just now'
  if (s < 3600) return `${Math.floor(s / 60)} min ago`
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`
  return `${Math.floor(s / 86400)} d ago`
}

export function watchView(w, now = Date.now()) {
  const st = watchStatus(w?.status)
  return {
    id: w?.id, label: plainText(w?.label || '(unnamed)', 80), kind: KIND[w?.kind] || 'Watch',
    target: plainText(w?.target_display || '', 120), statusLabel: st.label, tone: st.tone,
    proposed: w?.status === 'proposed', paused: w?.status === 'paused', canPause: ['active', 'error'].includes(w?.status),
    canResume: ['paused', 'error'].includes(w?.status), lastCheck: ago(w?.last_check_at, now),
    lastChange: w?.last_change_at ? ago(w.last_change_at, now) : 'none yet',
    notify: w?.notify || 'card', error: w?.last_error ? plainText(w.last_error, 160) : '',
  }
}

// A drafted (proposed) watch is enabled only by typing its exact label.
export const canEnable = (w, typed) => !!w && w.status === 'proposed' && typeof typed === 'string' && typed === w.label

export function changeCounts(c) {
  if (!c) return ''
  if (!c.added && !c.removed) return 'changed'
  return `${c.added || 0} added, ${c.removed || 0} removed`
}

export function newWatchBody({ kind, target, label, every }) {
  const body = { kind, target: String(target || '').trim() }
  if (label && String(label).trim()) body.label = String(label).trim().slice(0, 40)
  if (every) body.every = every
  return body
}
