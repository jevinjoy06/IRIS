import { useCallback, useEffect, useRef, useState } from 'react'
import { api } from './rest'

// Fetch a REST path, optionally polling. Missing endpoints (404) surface as
// `missing: true` so views show an empty state rather than an error.
export function useApi(path, { poll = 0, enabled = true } = {}) {
  const [res, setRes] = useState({ data: null, missing: false, error: null, loading: true })
  const alive = useRef(true)
  const load = useCallback(async () => {
    const r = await api(path)
    if (!alive.current || r.error === 'aborted') return
    setRes({ data: r.data, status: r.status, missing: r.missing, error: r.ok || r.missing ? null : r.error, loading: false })
  }, [path])

  useEffect(() => {
    alive.current = true
    if (!enabled) return
    setRes((s) => ({ ...s, loading: true }))
    load()
    if (!poll) return () => { alive.current = false }
    const t = setInterval(load, poll)
    return () => {
      alive.current = false
      clearInterval(t)
    }
  }, [load, poll, enabled])

  return { ...res, reload: load }
}

// Accept either a bare array or { items|data|<key>: [] }.
export function asList(data, ...keys) {
  if (Array.isArray(data)) return data
  if (data && typeof data === 'object') {
    for (const k of [...keys, 'items', 'data', 'results']) if (Array.isArray(data[k])) return data[k]
  }
  return []
}
