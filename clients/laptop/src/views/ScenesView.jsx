import { useState } from 'react'
import { api } from '../lib/rest'
import { useApi } from '../lib/useApi'
import { ViewHeader, Col, Empty, ErrorNote, Chip, BTN, BTN_SOLID } from './parts'

// Scenes (NF-08): owner-defined routines. IRIS can only DRAFT one (by voice or chat); approving it here is what
// makes it runnable. The first run, and any run after an edit, shows every step on a confirmation card.
export default function ScenesView() {
  const list = useApi('/api/scenes')
  const [msg, setMsg] = useState(null)
  const [busy, setBusy] = useState(false)

  const call = async (path, opts, done) => {
    setBusy(true)
    setMsg(null)
    const r = await api(path, opts)
    setBusy(false)
    if (r.ok) done?.()
    else setMsg(r.error)
    list.reload?.()
  }

  if (list.missing) return <Col><ViewHeader title="Routines" /><Empty title="This hub has no routines yet" body="Update the hub to use them." /></Col>
  const scenes = list.data?.scenes || []

  return (
    <Col>
      <ViewHeader title="Routines" note={'Named routines such as "lab mode". Say "when I say lab mode, do ..." and IRIS saves a draft for you to approve here.'} />
      {(list.error || msg) && <ErrorNote>{list.error || msg}</ErrorNote>}
      {scenes.length === 0 && !list.loading ? (
        <Empty title="No routines yet" body={'Ask IRIS: "when I say good night, set an alarm for tomorrow and lock the laptop".'} />
      ) : scenes.map((s) => (
        <article key={s.name} className="mb-3 rounded-card border border-[var(--line)] bg-ink-2 p-4" data-testid={`scene-${s.name}`}>
          <div className="flex flex-wrap items-center gap-2">
            <h2 className="text-lead text-tx">{s.title}</h2>
            <Chip tone={s.status === 'active' ? 'info' : 'plain'}>{s.status === 'active' ? 'active' : 'draft: not approved'}</Chip>
            <span className="text-small text-tx-3">Say: "{s.phrase}"</span>
          </div>
          <ol className="mt-2 list-decimal space-y-0.5 pl-5 text-small text-tx-2">
            {s.steps.map((st, i) => <li key={i}><code>{st.tool}</code> {JSON.stringify(st.args)}</li>)}
          </ol>
          <div className="mt-3 flex gap-2">
            {s.status !== 'active' && <button className={BTN_SOLID} disabled={busy} onClick={() => call(`/api/scenes/${encodeURIComponent(s.name)}/approve`, { method: 'POST' })}>Approve</button>}
            <button className={BTN} disabled={busy} onClick={() => call(`/api/scenes/${encodeURIComponent(s.name)}`, { method: 'DELETE' })}>Delete</button>
          </div>
          {s.status === 'active' && s.needs_review && <p className="mt-2 text-small text-tx-3">Its first run will show every step for you to confirm.</p>}
        </article>
      ))}
    </Col>
  )
}
