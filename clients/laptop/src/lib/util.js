// The confirmation prompt is the one safety gate risky hub actions go through,
// so it must not be spoofable: zero-width characters, bidi overrides ("Trojan
// Source") and other invisible/format characters can make displayed text read
// differently from the bytes actually being approved. Allowlist printable
// ASCII and escape everything else to a visible \u{XXXX} marker. Scoped to the
// confirmation dialog only; do not reuse for general text.
const NON_PRINTABLE_ASCII = /[^\x20-\x7E]/g
export function sanitizeForDisplay(str) {
  if (typeof str !== 'string') return str
  return str.replace(
    NON_PRINTABLE_ASCII,
    (ch) => `\\u{${ch.codePointAt(0).toString(16).toUpperCase().padStart(4, '0')}}`
  )
}

export const STATE_LABEL = {
  idle: 'Ready',
  listening: 'Listening',
  thinking: 'Thinking',
  acting: 'Working on it',
  speaking: 'Speaking',
  attention: 'Needs you',
  disconnected: 'Offline',
}

export const STATE_COLOR = {
  idle: 'rgb(var(--st-idle))',
  listening: 'rgb(var(--st-listening))',
  thinking: 'rgb(var(--st-thinking))',
  acting: 'rgb(var(--st-working))',
  speaking: 'rgb(var(--st-speaking))',
  attention: 'rgb(var(--st-attention))',
  disconnected: 'rgb(var(--tx-3))',
}

export function fmtDuration(ms) {
  if (ms == null || Number.isNaN(ms)) return ''
  if (ms < 950) return `${Math.max(0, Math.round(ms))}ms`
  const s = ms / 1000
  if (s < 60) return `${s.toFixed(s < 10 ? 1 : 0)}s`
  const m = Math.floor(s / 60)
  return `${m}m ${Math.round(s % 60)}s`
}

export function fmtIdle(sec) {
  if (sec == null) return '—'
  if (sec < 5) return 'active'
  if (sec < 60) return `idle ${Math.round(sec)}s`
  if (sec < 3600) return `idle ${Math.floor(sec / 60)}m`
  return `idle ${Math.floor(sec / 3600)}h`
}

export function fmtAgo(ts) {
  const t = typeof ts === 'number' ? ts : Date.parse(ts)
  if (!t) return ''
  const d = Math.max(0, (Date.now() - t) / 1000)
  if (d < 10) return 'just now'
  if (d < 60) return `${Math.floor(d)}s ago`
  if (d < 3600) return `${Math.floor(d / 60)}m ago`
  if (d < 86400) return `${Math.floor(d / 3600)}h ago`
  return `${Math.floor(d / 86400)}d ago`
}

export function fmtClock(ts) {
  const t = typeof ts === 'number' ? ts : Date.parse(ts)
  if (!t) return ''
  return new Date(t).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false })
}

// General-purpose display sanitizer for lists, titles and cards (NOT the approval
// gate, which keeps the strict ASCII allowlist above). Keeps real text in any
// script, emoji and typographic punctuation; makes only the spoofable characters
// visible: C0/C1 controls (except tab/newline), zero-width and bidi format
// characters, the BOM, and lone surrogates.
// eslint-disable-next-line no-control-regex
const SPOOFABLE = /[\u0000-\u0008\u000B-\u001F\u007F-\u009F­؜᠎​-‏‪-‮⁠-⁯﻿￹-￻]|[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/g
export function sanitizeText(str) {
  if (typeof str !== 'string') return str
  return str.replace(SPOOFABLE, (ch) => `\\u{${ch.charCodeAt(0).toString(16).toUpperCase().padStart(4, '0')}}`)
}

// Page-at-a-time rendering for long lists.
export const PAGE_SIZE = 60
export function pageSlice(items, n = PAGE_SIZE) {
  const list = Array.isArray(items) ? items : []
  const count = Math.max(0, n)
  return { shown: list.slice(0, count), rest: Math.max(0, list.length - count) }
}

export const RISK_COPY = {
  destructive: 'Destructive',
  outbound: 'Sends as you',
  spend: 'Spends money',
}

// Hand a string to the browser as a download (md/json exports). Never throws.
export function saveFile(name, text, mime = 'text/plain') {
  try {
    const url = URL.createObjectURL(new Blob([text], { type: mime }))
    const a = document.createElement('a')
    a.href = url
    a.download = name
    document.body.appendChild(a)
    a.click()
    a.remove()
    setTimeout(() => URL.revokeObjectURL(url), 1000)
    return true
  } catch {
    return false
  }
}

// Count badge text that cannot outgrow its pill: 0/garbage -> '', 1..99 as is, 100+ -> '99+'.
export function badgeText(n) {
  const v = Math.floor(Number(n))
  if (!Number.isFinite(v) || v <= 0) return ''
  return v > 99 ? '99+' : String(v)
}

const unit = (n, one, many) => `${n} ${n === 1 ? one : many}`
/**
 * A span of time in owner words: minutes under an hour, hours under 2 days, days under 2 weeks, then weeks.
 * `more: true` gives "23 more hours". Junk or a span under a minute gives '' (callers pick their own fallback).
 */
export function humanDuration(ms, { more = false } = {}) {
  const t = Number(ms)
  if (!Number.isFinite(t) || t < 1000) return ''
  const m = more ? ' more' : ''
  const min = Math.max(1, Math.ceil(t / 60000))
  if (t < 3600000) return `${min}${m} ${min === 1 ? 'minute' : 'minutes'}`
  const h = Math.floor(t / 3600000)
  if (h < 48) return `${h}${m} ${h === 1 ? 'hour' : 'hours'}`
  const d = Math.floor(h / 24)
  if (d < 14) return `${d}${m} days`
  const w = Math.floor(d / 7)
  return `${w}${m} weeks`
}
