import { useState } from 'react'
import { api } from '../lib/rest'
import { authHeaders } from '../lib/auth'
import { httpBase } from '../lib/config'
import { useApi } from '../lib/useApi'
import { ViewHeader, Col, Empty, ErrorNote, Chip, BTN, BTN_SOLID, FIELD } from './parts'

const WIPE_PHRASE = 'WIPE IRIS'
const FORGET = [['10 minutes', 10], ['Hour', 60], ['Day', 1440]]

const when = (ts) => (ts ? new Date(ts * 1000).toLocaleString() : 'none')
const kb = (n) => (n < 1024 ? `${n} B` : `${(n / 1024).toFixed(1)} KB`)

function Section({ title, note, children }) {
  return (
    <section className="mb-6 rounded-card border border-[var(--line)] bg-ink-2 p-4">
      <h2 className="text-lead text-tx">{title}</h2>
      {note && <p className="mt-0.5 max-w-prose text-small text-tx-3">{note}</p>}
      <div className="mt-3">{children}</div>
    </section>
  )
}

// Privacy center (NF-26): what IRIS holds, what left this machine, when the mic woke, and the owner's levers.
// Needs the admin scope; a plain client token sees the 403 explanation from the hub.
export default function PrivacyView() {
  const inv = useApi('/api/privacy/inventory', { poll: 15000 })
  const led = useApi('/api/privacy/egress?limit=50', { poll: 15000 })
  const mic = useApi('/api/privacy/mic?limit=30', { poll: 15000 })
  const [msg, setMsg] = useState(null)
  const [busy, setBusy] = useState(false)
  const [typed, setTyped] = useState('')
  const [backup, setBackup] = useState(true)

  const act = async (fn) => {
    setBusy(true)
    setMsg(null)
    try {
      await fn()
    } finally {
      setBusy(false)
      inv.reload?.()
      led.reload?.()
    }
  }

  const forget = (minutes) => act(async () => {
    const r = await api('/api/privacy/forget', { method: 'POST', body: { minutes } })
    setMsg(r.ok ? { ok: true, text: `Forgot ${r.data.turns} messages, ${r.data.facts} facts and ${r.data.activity} activity entries.` } : { ok: false, text: r.error })
  })

  const exportAll = () => act(async () => {
    try {
      const res = await fetch(httpBase() + '/api/privacy/export', { method: 'POST', headers: await authHeaders() })
      if (!res.ok) throw new Error(`HTTP ${res.status}`)
      const url = URL.createObjectURL(await res.blob())
      const a = document.createElement('a')
      a.href = url
      a.download = 'iris-export.zip'
      a.click()
      URL.revokeObjectURL(url)
      setMsg({ ok: true, text: 'Export downloaded. Settings and credentials are not included.' })
    } catch (e) {
      setMsg({ ok: false, text: `Export failed: ${e.message}` })
    }
  })

  const wipe = () => act(async () => {
    const r = await api('/api/privacy/wipe', { method: 'POST', body: { confirm: typed, backup } })
    setMsg(r.ok ? { ok: true, text: r.data.backup ? 'Wiped. A backup was saved first.' : 'Wiped, without a backup.' } : { ok: false, text: r.error })
    if (r.ok) setTyped('')
  })

  if (inv.missing) return <Col><ViewHeader title="Privacy" /><Empty title="This hub has no privacy center yet" body="Update the hub to use it." /></Col>
  const stores = (inv.data?.stores || []).filter((s) => !s.config_only)
  const connectors = inv.data?.connectors || []

  return (
    <Col>
      <ViewHeader title="Privacy" note="What IRIS knows, what left this machine, and what you can take back. Everything here is stored on the hub only." />
      {inv.error && <ErrorNote>{inv.error}</ErrorNote>}
      {msg && <p role="status" className={`mb-4 text-body ${msg.ok ? 'text-tx-2' : 'text-st-fail'}`}>{msg.text}</p>}

      <Section title="What IRIS holds" note="Counts and ages only; the content stays in Memory and the Log.">
        {stores.length === 0 ? <p className="text-small text-tx-3">Nothing stored yet.</p> : (
          <table className="w-full text-left text-small text-tx-2">
            <thead className="text-tx-3"><tr><th>Store</th><th>Items</th><th>Oldest</th><th>Kept</th></tr></thead>
            <tbody>{stores.map((s) => <tr key={s.store}><td>{s.label}</td><td>{s.rows}</td><td>{when(s.oldest_ts)}</td><td>{s.retention}</td></tr>)}</tbody>
          </table>
        )}
      </Section>

      <Section title="Connected accounts" note="Manage or switch them off on the Connections screen.">
        {connectors.length === 0 ? <p className="text-small text-tx-3">No connectors.</p> : connectors.map((c) => (
          <p key={c.id} className="text-small text-tx-2">{c.name} {c.enabled ? <Chip tone="info">on</Chip> : <Chip>off</Chip>} {c.scopes_granted.length} scopes. {c.egress}</p>
        ))}
      </Section>

      <Section title="What left this machine" note={inv.data?.local_only ? 'Local-only mode is on: nothing is sent.' : 'Domains only, never the page or the query.'}>
        {(led.data?.summary || []).length === 0 ? <p className="text-small text-tx-3">No outbound requests recorded.</p> : (
          <table className="w-full text-left text-small text-tx-2">
            <thead className="text-tx-3"><tr><th>Domain</th><th>Tool</th><th>Calls</th><th>Data</th><th>Last</th></tr></thead>
            <tbody>{led.data.summary.map((e) => <tr key={`${e.domain}|${e.tool}`}><td>{e.domain}</td><td>{e.tool}</td><td>{e.calls}</td><td>{kb(e.bytes)}</td><td>{when(e.last_ts)}</td></tr>)}</tbody>
          </table>
        )}
      </Section>

      <Section title="Microphone" note="When the wake word fired. No audio and no words are kept.">
        {(mic.data?.events || []).length === 0 ? <p className="text-small text-tx-3">No wake events recorded.</p> : (
          <ul className="space-y-1 text-small text-tx-2">
            {mic.data.events.map((e, i) => <li key={i}>{when(e.ts)} on {e.device || 'unknown device'}{e.off_record ? ' (off the record)' : `, ${e.transcript_len} characters${e.turn_ran ? ', answered' : ', no request'}`}</li>)}
          </ul>
        )}
      </Section>

      <Section title="Take it back" note="Forgetting removes messages, the facts learned from them and activity in that window. The ledger and mic log stay as a record.">
        <div className="flex flex-wrap gap-2">
          {FORGET.map(([label, m]) => <button key={m} className={BTN} disabled={busy} onClick={() => forget(m)}>Forget last {label.toLowerCase()}</button>)}
          <button className={BTN} disabled={busy} onClick={exportAll}>Export everything</button>
        </div>
        <div className="mt-5 border-t border-[var(--line)] pt-4">
          <p className="text-body text-tx">Wipe all data</p>
          <p className="mt-0.5 max-w-prose text-small text-tx-3">Empties memory, conversations, activity, study data and the logs above. Settings and connections stay. Type {WIPE_PHRASE} to enable it.</p>
          <label className="mt-2 flex items-center gap-2 text-small text-tx-2"><input type="checkbox" checked={backup} onChange={(e) => setBackup(e.target.checked)} /> Save a backup first</label>
          <div className="mt-2 flex gap-2">
            <input className={FIELD} aria-label="Type the confirmation phrase" value={typed} onChange={(e) => setTyped(e.target.value)} placeholder={WIPE_PHRASE} />
            <button className={BTN_SOLID} disabled={busy || typed !== WIPE_PHRASE} onClick={wipe}>Wipe</button>
          </div>
        </div>
      </Section>
    </Col>
  )
}
