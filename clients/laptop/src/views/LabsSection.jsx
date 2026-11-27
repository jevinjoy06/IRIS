import { useState } from 'react'
import { api } from '../lib/rest'
import { useApi } from '../lib/useApi'
import { labsState } from '../lib/labs'
import { Switch } from './parts'

// Settings > Labs: the one switch for unfinished features. Off by default; trusted users never need it.
export function useLabs() {
  const res = useApi('/api/labs', { poll: 15000 })
  return { ...labsState(res), reload: res.reload, loading: res.loading }
}

export default function LabsSection() {
  const labs = useLabs()
  const [err, setErr] = useState('')
  const [busy, setBusy] = useState(false)
  if (!labs.known) return null // an older hub has no Labs: nothing to switch

  const set = async (v) => {
    setBusy(true)
    setErr('')
    const r = await api('/api/settings', { method: 'PATCH', body: { labs_enabled: v } })
    setBusy(false)
    if (!r.ok) setErr(r.status === 403 ? 'Only the owner can change this.' : r.error || 'Could not change Labs.')
    labs.reload()
  }

  return (
    <section data-setting="Labs" className="mt-6 border-t border-[var(--line)] pt-5" aria-labelledby="labs-title">
      <div className="flex items-center gap-4">
        <div className="min-w-0 flex-1">
          <h3 id="labs-title" className="text-lead text-tx">Labs</h3>
          <p className="mt-1 max-w-[56ch] text-small leading-relaxed text-tx-3">
            Early features that are not finished. They may change or break, and are not covered by support. Turning Labs on shows them; each one still has its own switch.
          </p>
        </div>
        <Switch on={labs.enabled} disabled={busy} label="Show Labs features" onChange={set} />
      </div>
      {err && <p role="alert" className="mt-3 text-small text-st-fail">{err}</p>}
      {labs.enabled && (
        <ul className="mt-4 space-y-2" aria-label="Labs features">
          {labs.features.map((f) => (
            <li key={f.id} className="text-small">
              <span className="text-tx">{f.label}</span>
              <span className="ml-2 text-tx-3">{f.blurb}</span>
            </li>
          ))}
        </ul>
      )}
    </section>
  )
}
