// Settings "How IRIS says things" panel helpers (R3-10b). Pure, so the node tests cover them.

export const MAX_SPOKEN = 80

// Owner-typed respelling ("bay-siss"): control characters out, whitespace folded, capped like the hub does.
export function cleanSpoken(v) {
  return String(v ?? '')
    .replace(/[\u0000-\u001f\u007f-\u009f]+/g, ' ')
    .split(/\s+/)
    .filter(Boolean)
    .join(' ')
    .slice(0, MAX_SPOKEN)
}

// -> { ok: true, body } | { ok: false, error }. An empty `spoken` clears the override.
export function pronunciationBody(written, spoken) {
  const w = String(written ?? '').trim()
  if (w.length < 2 || w.length > 80) return { ok: false, error: 'Type the word as it is written (2 to 80 characters).' }
  return { ok: true, body: { written: w, spoken: cleanSpoken(spoken) } }
}

// Rows for the panel: every lexicon entry, entries that already have a spoken form first.
export function pronunciationRows(entries) {
  const list = Array.isArray(entries) ? entries : []
  return list
    .filter((e) => e && typeof e.written === 'string')
    .map((e) => ({ written: e.written, spoken: typeof e.spoken === 'string' ? e.spoken : '', source: e.source || 'manual' }))
    .sort((a, b) => Number(Boolean(b.spoken)) - Number(Boolean(a.spoken)) || a.written.localeCompare(b.written))
}
