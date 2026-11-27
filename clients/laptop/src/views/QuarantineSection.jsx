import { useState } from 'react'
import { api } from '../lib/rest'
import { useStore } from '../lib/store'
import { quarantineView, writeError } from '../lib/refresh'
import { BTN, BTN_SOLID, Chip, OutsideChip, Empty, ErrorNote, Loading, RestNote } from './parts'
import { Fenced, useFetch } from './autonomyParts'

// Facts IRIS picked up from email, web pages, files or its own background work. They are NOT in memory and never in
// a prompt until you promote them. The text is untrusted, so it is shown as inert plain text with its source.
export default function QuarantineSection({ writable, onDenied }) {
  const rev = useStore((s) => s.quarantine)
  const [res, reload] = useFetch('/api/quarantine', rev)
  const [err, setErr] = useState('')
  const [busy, setBusy] = useState('')

  const act = async (id, verb) => {
    setBusy(String(id))
    setErr('')
    const r = await api(`/api/quarantine/${encodeURIComponent(id)}/${verb}`, { method: 'POST', body: {} })
    setBusy('')
    if (!r.ok) { onDenied(r); setErr(writeError(r)); if (r.status === 409 || r.status === 404) reload(); return }
    reload()
  }

  if (!res) return <Loading />
  if (res.status === 403 || res.status === 401) return <Empty title="Memory review is for admin devices" body="Facts waiting for review can only be seen and decided on an admin device." />
  if (!res.ok) return <RestNote res={res} what="Memory review" />
  const items = Array.isArray(res.data?.items) ? res.data.items : []
  if (!items.length) return <Empty title="Nothing to review" body="When IRIS learns something from an email, a web page or a file, it waits here until you say it is true. Nothing is waiting right now." />
  return (
    <div>
      <div aria-live="polite">{err && <ErrorNote className="mb-3">{err}</ErrorNote>}</div>
      <p className="mb-3 text-small text-tx-3">{items.length} {items.length === 1 ? 'fact is' : 'facts are'} waiting. IRIS does not use {items.length === 1 ? 'it' : 'them'} until you keep {items.length === 1 ? 'it' : 'them'}.</p>
      <ul aria-label="Facts waiting for review" className="space-y-3">
        {items.slice(0, 100).map((it) => {
          const v = quarantineView(it)
          return (
            <li key={v.id} data-quarantine={v.id} className="rounded-card border border-[var(--line)] bg-ink-1 p-4">
              <Fenced text={it.content} max={600} label="Fact text from an untrusted source" />
              <p className="mt-2 flex flex-wrap items-center gap-1.5 text-micro text-tx-3">
                <OutsideChip />
                <span className="[overflow-wrap:anywhere]">{v.source}</span>
                <span>· confidence <span className="tnum">{v.confidence}</span></span>
                {v.expires && <span>· expires {v.expires}</span>}
              </p>
              {v.reason && <p dir="auto" className="mt-1 text-micro text-tx-3 [overflow-wrap:anywhere]">Held because: {v.reason}</p>}
              {writable && (
                <div className="mt-3 flex flex-wrap gap-2">
                  <button disabled={!!busy} onClick={() => act(v.id, 'promote')} className={BTN_SOLID}>Keep as a fact</button>
                  <button disabled={!!busy} onClick={() => act(v.id, 'discard')} className={BTN}>Discard</button>
                </div>
              )}
            </li>
          )
        })}
      </ul>
      {items.length > 100 && <p className="mt-2 text-small text-tx-3">Showing 100 of {items.length}.</p>}
    </div>
  )
}
