import { useState } from 'react'
import { api } from '../lib/rest'
import { plainText } from '../lib/autonomy'
import { writeError } from '../lib/refresh'
import { canEnable, changeCounts, newWatchBody, watchView } from '../lib/watches'
import { BTN, BTN_SOLID, Chip, Empty, ErrorNote, Loading, RestNote } from './parts'
import { Fenced, TypedConfirm, useFetch } from './autonomyParts'

// Watches: "tell me when X changes". Checks run on the hub without the AI model. A watch drafted while web, email or
// file content was open arrives as Proposed and only starts after the owner types its label.
export default function WatchesSection({ writable, onDenied }) {
  const [res, reload] = useFetch('/api/watches')
  const [err, setErr] = useState('')
  const [busy, setBusy] = useState('')
  const [typing, setTyping] = useState(null)
  const [open, setOpen] = useState(null)
  const [detail, setDetail] = useState(null)
  const [form, setForm] = useState({ kind: 'web', target: '', label: '', every: '1h' })
  const enc = (id) => encodeURIComponent(id)

  const run = async (id, path, method, body) => {
    setBusy(id)
    setErr('')
    const r = await api(path, { method, body })
    setBusy('')
    if (!r.ok) {
      onDenied(r)
      setErr(r.status === 429 ? 'That was rate limited. Try again later.' : writeError(r))
      if ([404, 409].includes(r.status)) reload()
      return null
    }
    setTyping(null)
    reload()
    return r
  }
  const toggle = async (w) => {
    if (open === w.id) { setOpen(null); return }
    setOpen(w.id)
    setDetail(null)
    const r = await api(`/api/watches/${enc(w.id)}`)
    if (r.ok) setDetail(r.data)
  }
  const summarize = async (w, cid) => {
    const r = await run(w.id, `/api/watches/${enc(w.id)}/changes/${cid}/summarize`, 'POST', {})
    if (r) { const d = await api(`/api/watches/${enc(w.id)}`); if (d.ok) setDetail(d.data) }
  }
  const add = async (e) => {
    e.preventDefault()
    const r = await run('new', '/api/watches', 'POST', newWatchBody(form))
    if (r) setForm({ ...form, target: '', label: '' })
  }

  if (!res) return <Loading />
  if (!res.ok) return <RestNote res={res} what="Watches" />
  const watches = Array.isArray(res.data?.watches) ? res.data.watches : []
  const rowFor = (w) => {
    const v = watchView(w)
    return (
      <li key={v.id} data-watch={v.id} className="rounded-card border border-[var(--line)] bg-ink-1 p-4">
        <div className="flex flex-wrap items-start gap-x-3 gap-y-2">
          <div className="min-w-0 flex-1 basis-56">
            <h4 dir="auto" className="text-body font-medium text-tx [overflow-wrap:anywhere]">{v.label}</h4>
            <p className="mt-1 flex flex-wrap items-center gap-1.5 text-micro text-tx-3">
              <Chip tone={v.tone}>{v.statusLabel}</Chip>
              <span>{v.kind}</span>
              <span className="[overflow-wrap:anywhere]">{v.target}</span>
              <span>checked {v.lastCheck}</span>
              <span>last change {v.lastChange}</span>
            </p>
            {v.error && <p className="mt-1 text-micro text-st-warn [overflow-wrap:anywhere]">{v.error}</p>}
            {v.proposed && <p className="mt-2 text-small text-tx-3">Drafted while web or email content was open. Type the label to enable.</p>}
          </div>
          <div className="flex flex-wrap gap-2">
            <button onClick={() => toggle(w)} className={BTN} aria-expanded={open === v.id} aria-label={`Changes: ${v.label}`}>Changes</button>
            {writable && v.proposed && <button disabled={!!busy} onClick={() => setTyping(v.id)} className={BTN_SOLID} aria-label={`Enable: ${v.label}`}>Enable...</button>}
            {writable && !v.proposed && <button disabled={!!busy} onClick={() => run(v.id, `/api/watches/${enc(v.id)}/check`, 'POST', {})} className={BTN} aria-label={`Check now: ${v.label}`}>Check now</button>}
            {writable && v.canPause && <button disabled={!!busy} onClick={() => run(v.id, `/api/watches/${enc(v.id)}`, 'PATCH', { status: 'paused' })} className={BTN} aria-label={`Pause: ${v.label}`}>Pause</button>}
            {writable && v.canResume && <button disabled={!!busy} onClick={() => run(v.id, `/api/watches/${enc(v.id)}`, 'PATCH', { status: 'active' })} className={BTN} aria-label={`Resume: ${v.label}`}>Resume</button>}
            {writable && <button disabled={!!busy} onClick={() => { if (window.confirm(`Delete the watch "${v.label}"?`)) run(v.id, `/api/watches/${enc(v.id)}`, 'DELETE') }} className={BTN} aria-label={`Delete: ${v.label}`}>Delete</button>}
          </div>
        </div>
        {writable && typing === v.id && (
          <TypedConfirm token={w.label} prompt="To start this watch, type its exact label:" verb="Enable watch" busy={!!busy}
            ok={(t) => canEnable(w, t)} onConfirm={(t) => run(v.id, `/api/watches/${enc(v.id)}`, 'PATCH', { status: 'active', confirm_label: t })} onCancel={() => setTyping(null)} />
        )}
        {open === v.id && (
          <div className="mt-3 space-y-3">
            {!detail && <Loading />}
            {detail && !detail.changes?.length && <p className="text-small text-tx-3">No changes recorded yet.</p>}
            {detail?.changes?.slice(0, 20).map((c) => (
              <div key={c.id}>
                <p className="text-micro text-tx-3">{plainText(c.ts, 30)} - {changeCounts(c)}</p>
                <Fenced text={c.diff || c.excerpt || ''} max={1200} label="Page text, not from IRIS" />
                {c.summary && <Fenced text={c.summary} max={300} label="Summary of page text (may be wrong)" className="mt-2" />}
                {writable && !c.summary && <button disabled={!!busy} onClick={() => summarize(w, c.id)} className={`${BTN} mt-2`}>Summarize</button>}
              </div>
            ))}
          </div>
        )}
      </li>
    )
  }
  const proposed = watches.filter((w) => w.status === 'proposed')
  const others = watches.filter((w) => w.status !== 'proposed')
  const field = 'rounded-md border border-[var(--line-strong)] bg-ink-1 px-2 py-1.5 text-small'
  return (
    <div>
      <div aria-live="polite">{err && <ErrorNote className="mb-3">{plainText(err, 200)}</ErrorNote>}</div>
      {writable && (
        <form onSubmit={add} aria-label="Add watch" className="mb-6 flex flex-wrap items-end gap-2">
          <select aria-label="Kind" value={form.kind} onChange={(e) => setForm({ ...form, kind: e.target.value })} className={field}>
            <option value="web">Web page</option><option value="feed">Feed</option><option value="file">File</option><option value="folder">Folder</option>
          </select>
          <input aria-label="Target" required value={form.target} onChange={(e) => setForm({ ...form, target: e.target.value })} placeholder={form.kind === 'web' || form.kind === 'feed' ? 'https://...' : 'path'} className={`${field} min-w-0 flex-1 basis-56`} />
          <input aria-label="Label" maxLength={40} value={form.label} onChange={(e) => setForm({ ...form, label: e.target.value })} placeholder="Label" className={`${field} w-36`} />
          <input aria-label="Check every" value={form.every} onChange={(e) => setForm({ ...form, every: e.target.value })} className={`${field} w-20`} />
          <button disabled={!!busy} className={BTN_SOLID}>Add watch</button>
        </form>
      )}
      {!watches.length && <Empty title="No watches" body="Ask IRIS to tell you when a page, feed, file or folder changes. Checks run on the hub without the AI model." />}
      {proposed.length > 0 && (
        <>
          <h3 className="mb-2 text-lead text-tx-2">Proposed <span className="tnum text-tx-3">({proposed.length})</span></h3>
          <ul aria-label="Proposed watches" className="mb-8 space-y-3">{proposed.slice(0, 50).map(rowFor)}</ul>
        </>
      )}
      {others.length > 0 && <ul aria-label="Watches" className="space-y-3">{others.slice(0, 50).map(rowFor)}</ul>}
    </div>
  )
}
