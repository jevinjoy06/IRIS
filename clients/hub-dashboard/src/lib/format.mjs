// Display helpers that tolerate hub data of any shape (null, NaN, huge, non-Latin, enormous strings).
export function num(v, digits = 1, fallback = '—') {
  if (v === null || v === undefined || v === '') return fallback
  const n = Number(v)
  return Number.isFinite(n) ? n.toFixed(digits) : fallback
}

// 1234 -> "1.2k"; 1.5e12 -> "1.5T"; never wider than ~6 chars.
export function compactCount(v) {
  if (v === null || v === undefined || v === '') return '—'
  const n = Number(v)
  if (!Number.isFinite(n)) return '—'
  const abs = Math.abs(n)
  for (const [lim, suf] of [[1e12, 'T'], [1e9, 'B'], [1e6, 'M'], [1e3, 'k']]) {
    if (abs >= lim) return `${(n / lim).toFixed(abs / lim >= 100 ? 0 : 1).replace(/\.0$/, '')}${suf}`
  }
  return String(Math.trunc(n))
}

export function plural(n, one, many = `${one}s`) {
  return `${compactCount(n)} ${Number(n) === 1 ? one : many}`
}

// Facts endpoint must return an array; an error body ({detail}) used to crash .filter().
export function asFactList(data) {
  if (!Array.isArray(data)) throw new Error('the hub did not return a list of facts')
  return data.filter(f => f && typeof f === 'object').map((f, i) => ({
    id: f.id ?? `row-${i}`,
    tier: ['core', 'relevant', 'archive'].includes(f.tier) ? f.tier : 'archive',
    importance: f.importance ?? '—',
    content: typeof f.content === 'string' ? f.content : String(f.content ?? ''),
  }))
}
