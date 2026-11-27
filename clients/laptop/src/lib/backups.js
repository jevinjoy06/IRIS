// V1-15: pure helpers for the Restore screen (node-testable). The hub does the work; this only words things plainly
// and refuses to enable the button until the owner has typed the confirmation word.
export const PHRASE = 'restore'
export const RETENTION_CHOICES = [
  { value: 3, label: '3 backups' },
  { value: 7, label: '7 backups (default)' },
  { value: 14, label: '14 backups' },
  { value: 30, label: '30 backups' },
  { value: 0, label: 'Keep every backup (uses more disk space)' },
]

export function sizeText(bytes) {
  const n = Number(bytes)
  if (!Number.isFinite(n) || n < 0) return 'unknown size'
  if (n < 1024 * 1024) return `${Math.max(1, Math.round(n / 1024))} KB`
  return `${(n / (1024 * 1024)).toFixed(n < 10 * 1024 * 1024 ? 1 : 0)} MB`
}

export function dateText(epochSeconds, locale) {
  const t = Number(epochSeconds)
  if (!Number.isFinite(t) || t <= 0) return 'unknown date'
  return new Date(t * 1000).toLocaleString(locale, { dateStyle: 'medium', timeStyle: 'short' })
}

export function keysText(b) {
  return b?.contains_keys ? 'Includes the hub’s keys' : 'No keys (conversations and memory only)'
}

export function confirmOk(typed) {
  return String(typed || '').trim().toLowerCase() === PHRASE
}

// Whether a restore can be started now and, when not, why (plain words).
export function restoreState(data) {
  if (!data) return { can: false, why: 'Checking what the hub has…' }
  if (data.pending) return { can: false, why: 'A restore is already waiting for the hub supervisor.' }
  if (!data.supervised) return { can: false, why: 'The hub is not running under its supervisor, so it cannot restart itself safely. Stop it and run: python -m hub backup --restore <name>' }
  if (!Array.isArray(data.backups) || data.backups.length === 0) return { can: false, why: 'There are no backups to restore yet.' }
  return { can: true, why: '' }
}

export function resultText(r) {
  if (!r) return null
  return r.ok ? `The last restore finished (${r.backup || 'a backup'}).` : `The last restore did not finish: ${r.error || 'unknown reason'}. Your data was left as it was.`
}
