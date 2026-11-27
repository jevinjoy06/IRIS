// "What should IRIS call you?" Mirrors the hub's owner_name rule (hub/settings.py): 1-30 letters, spaces,
// apostrophes, hyphens or periods, starting with a letter. The hub re-checks it; this only gives instant feedback.
export const OWNER_NAME_MAX = 30
const OK = /^\p{L}[\p{L} '.\-]*$/u

// -> { ok, value, error }. An empty name is valid (it clears the setting).
export function cleanOwnerName(raw) {
  const value = String(raw ?? '').replace(/\s+/g, ' ').trim()
  if (!value) return { ok: true, value: '', error: '' }
  if (value.length > OWNER_NAME_MAX) return { ok: false, value, error: `Keep it under ${OWNER_NAME_MAX + 1} characters.` }
  if (!OK.test(value)) return { ok: false, value, error: 'Use letters, spaces, apostrophes, hyphens or periods only.' }
  return { ok: true, value, error: '' }
}
