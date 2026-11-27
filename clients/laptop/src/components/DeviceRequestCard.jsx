import { useState } from 'react'
import { actions } from '../lib/store'
import { sanitizeForDisplay } from '../lib/util'

// "New device wants access: <name> code ABCD-EFGH [Approve] [Deny]".
// The code must match what the new device shows; approving hands it a 30-day, revocable grant.
export default function DeviceRequestCard({ r }) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)
  const [typed, setTyped] = useState('')
  const admin = String(r.scope || '').split(/\s+/).includes('admin')

  const decide = async (approve) => {
    setBusy(true)
    setError(null)
    const res = await actions.decideDevice(r.user_code, approve, admin && typed.trim() === 'ADMIN')
    if (!res.ok && res.status !== 404) setError(res.error || 'Could not reach the hub')
    setBusy(false)
  }

  return (
    <section role="alertdialog" aria-label="New device wants access" className="rise w-full rounded-card border border-st-idle/30 bg-ink-2 p-4 shadow-[0_12px_32px_-12px_rgba(0,0,0,0.7)]">
      <div className="flex items-center gap-2 text-small">
        <span className="h-1.5 w-1.5 rounded-full bg-st-idle sheen" />
        <span className="font-medium text-st-idle">New device wants access</span>
        <span className="ml-auto rounded-full bg-st-idle/12 px-2 py-0.5 text-micro text-st-idle">{sanitizeForDisplay(r.kind)}</span>
      </div>
      <p className="mt-2.5 text-lead text-tx [overflow-wrap:anywhere]">{sanitizeForDisplay(r.device_name)}</p>
      <div className="mt-2 flex items-center gap-3">
        <span className="font-mono text-code tracking-[0.16em] text-tx" aria-label={`Code ${r.user_code}`}>
          {r.user_code}
        </span>
        <span className="text-micro text-tx-3">from {sanitizeForDisplay(r.ip || 'unknown')} · access: {sanitizeForDisplay(r.scope)}</span>
      </div>
      <p className="mt-1.5 text-micro text-tx-3">Only approve if this code is showing on a device you are setting up.</p>
      {admin && (
        <div className="mt-2 rounded-card border border-st-fail/40 bg-st-fail/10 p-2.5 text-small text-st-fail" role="note">
          <strong className="tracking-wider">ADMINISTRATOR ACCESS</strong>: this device asks to change every setting and approve other devices. The name it chose is not verified.
          <label className="mt-2 block text-micro text-tx-2" htmlFor={`admin-${r.user_code}`}>To approve it, type ADMIN</label>
          <input id={`admin-${r.user_code}`} value={typed} onChange={(e) => setTyped(e.target.value)} autoComplete="off" placeholder="ADMIN" className="mt-1 w-full rounded-card border border-[var(--line-strong)] bg-ink-1 px-2 py-1 font-mono text-code text-tx" />
        </div>
      )}
      {error && <p className="mt-2 text-small text-st-fail">{sanitizeForDisplay(error)}</p>}
      <div className="mt-3 flex justify-end gap-2">
        <button disabled={busy} onClick={() => decide(false)} className="press rounded-full border border-[var(--line-strong)] px-4 py-1.5 text-small text-tx-2 hover:text-tx hover:border-wash/30 disabled:opacity-50">
          Deny
        </button>
        <button disabled={busy || (admin && typed.trim() !== 'ADMIN')} onClick={() => decide(true)} className="press rounded-full bg-tx px-4 py-1.5 text-small font-medium text-ink-0 hover:opacity-90 disabled:opacity-50">
          Approve
        </button>
      </div>
    </section>
  )
}
