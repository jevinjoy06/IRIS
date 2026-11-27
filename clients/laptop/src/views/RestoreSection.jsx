import { useEffect, useRef, useState } from 'react'
import { api } from '../lib/rest'
import { useApi } from '../lib/useApi'
import { PHRASE, RETENTION_CHOICES, confirmOk, dateText, keysText, resultText, restoreState, sizeText } from '../lib/backups'
import { BTN, BTN_SOLID } from './parts'

// V1-15: list the hub's backups and restore one. The owner must type the word; the hub validates everything again,
// never restores while serving (its supervisor stops it, swaps the file, restarts it) and keeps the replaced data.
export default function RestoreSection() {
  const list = useApi('/api/backups', { poll: 15000 })
  const [pick, setPick] = useState(null)
  const [typed, setTyped] = useState('')
  const [state, setState] = useState({ busy: false, msg: null, error: null })
  const input = useRef(null)
  useEffect(() => {
    if (pick) input.current?.focus()
  }, [pick])
  if (list.missing || (!list.loading && !list.data)) return null
  const d = list.data
  const st = restoreState(d)
  const go = async () => {
    setState({ busy: true, msg: null, error: null })
    const r = await api('/api/backups/restore', { method: 'POST', body: { name: pick.name, confirm: typed } })
    setPick(null)
    setTyped('')
    if (r.ok) setState({ busy: false, msg: r.data?.message || 'Restore requested; the hub restarts in a few seconds.', error: null })
    else setState({ busy: false, msg: null, error: r.data?.detail || r.error || 'The restore was not accepted.' })
    list.reload?.()
  }
  const keep = async (e) => {
    const r = await api('/api/settings', { method: 'PATCH', body: { retention_backups: Number(e.target.value) } })
    if (!r.ok) setState({ busy: false, msg: null, error: r.data?.detail || r.error || 'Could not change how many backups are kept.' })
    list.reload?.()
  }
  return (
    <section className="mt-8" aria-labelledby="about-restore">
      <h3 id="about-restore" className="mb-2 text-small text-tx-3">Restore a backup</h3>
      <p className="max-w-prose text-small text-tx-3">Restoring puts IRIS’s memory back to how it was when the backup was made. Anything newer is set aside (not deleted) and the hub restarts.</p>
      <label className="mt-3 flex items-center gap-3 text-small text-tx-2">
        Backups kept
        <select className="rounded border border-[var(--line)] bg-transparent px-2 py-1" value={d?.retention ?? 7} onChange={keep} data-testid="retention-select">
          {RETENTION_CHOICES.map((c) => <option key={c.value} value={c.value}>{c.label}</option>)}
        </select>
      </label>
      {!st.can && <p className="mt-2 text-small text-tx-3">{st.why}</p>}
      <ul className="mt-3 space-y-2">
        {(d?.backups || []).map((b) => (
          <li key={b.name} className="flex flex-wrap items-baseline gap-x-4 gap-y-1 border-t border-[var(--line)] py-2 text-body" data-testid="backup-row">
            <span className="text-tx">{dateText(b.created)}</span>
            <span className="text-small text-tx-3">{b.kind} · {sizeText(b.size)} · {keysText(b)}</span>
            <button className={`${BTN} ml-auto`} disabled={!st.can || state.busy} onClick={() => { setPick(b); setTyped('') }}>Restore…</button>
          </li>
        ))}
      </ul>
      {pick && (
        <div role="dialog" aria-modal="true" aria-labelledby="restore-confirm" className="mt-3 max-w-prose rounded border border-[var(--line)] p-3">
          <p id="restore-confirm" className="text-body text-tx">Restore the backup from {dateText(pick.created)}? IRIS will restart.</p>
          <label className="mt-2 block text-small text-tx-2">
            Type <b>{PHRASE}</b> to confirm
            <input ref={input} className="mt-1 block w-full rounded border border-[var(--line)] bg-transparent px-2 py-1" value={typed} onChange={(e) => setTyped(e.target.value)} autoComplete="off" spellCheck="false" data-testid="restore-typed" />
          </label>
          <div className="mt-3 flex gap-2">
            <button className={BTN_SOLID} disabled={!confirmOk(typed) || state.busy} onClick={go} data-testid="restore-go">Restore and restart</button>
            <button className={BTN} onClick={() => { setPick(null); setTyped('') }}>Cancel</button>
          </div>
        </div>
      )}
      {state.msg && <p className="mt-2 text-small text-tx-2" role="status">{state.msg}</p>}
      {state.error && <p className="mt-2 text-small text-st-fail" role="alert">{state.error}</p>}
      {resultText(d?.last_result) && <p className="mt-2 text-small text-tx-2">{resultText(d.last_result)}</p>}
    </section>
  )
}
