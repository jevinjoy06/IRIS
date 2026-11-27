import { useState } from 'react'
import { api } from '../lib/rest'
import { useStore } from '../lib/store'
import { digestView, undoOpen, writeError } from '../lib/refresh'
import { plainText } from '../lib/autonomy'
import { BTN, Chip, OutsideChip, Empty, Loading } from './parts'
import { useFetch } from './autonomyParts'

// Evening / morning digest. Lines may quote tainted sources, so every line is shown as plain text and flagged.
// The latest digest also arrives over the 'digest' WS topic; REST is the fallback and the first load.
export default function DigestCard({ writable, onDenied }) {
  const pushed = useStore((s) => s.digest)
  const [res] = useFetch('/api/digest/latest', pushed?.id)
  const [msg, setMsg] = useState('')
  const raw = pushed || res?.data?.digest || null
  const d = digestView(raw)

  const undo = async (u) => {
    const r = await api('/api/undo', { method: 'POST', body: { journal_id: u.journal_id } })
    if (!r.ok) onDenied(r)
    setMsg(r.ok ? plainText(r.data?.text || 'Undone.', 200) : r.missing ? 'This hub cannot undo from here yet.' : writeError(r))
  }

  if (!pushed && !res) return <Loading />
  if (!d) {
    return <Empty title="No digest yet" body="IRIS writes a short summary of what it did, what it is unsure about and what needs you, in the evening and again in the morning." />
  }
  return (
    <article aria-label={`${d.kind} digest`} className="rounded-card border border-[var(--line)] bg-ink-1 p-4 sm:p-5">
      <header className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
        <h3 className="text-title text-tx">{d.kind} digest</h3>
        {d.ts && <span className="tnum text-small text-tx-3">{d.ts}</span>}
      </header>
      <div aria-live="polite">{msg && <p className="mt-2 text-small text-tx-2">{msg}</p>}</div>
      {d.empty ? <p className="mt-3 text-body text-tx-3">Quiet period: nothing to report.</p> : d.sections.map((s) => (
        <section key={s.key} className="mt-5" aria-label={s.title}>
          <h4 className="flex items-center gap-2 text-lead text-tx-2">{s.title} <span className="tnum text-small text-tx-3">{s.count}</span></h4>
          <ul className="mt-1.5">
            {s.lines.map((l) => (
              <li key={l.key} className="flex flex-wrap items-start gap-x-3 gap-y-1 border-t border-[var(--line)] py-2">
                <p dir="auto" className="min-w-0 flex-1 basis-56 whitespace-pre-wrap text-body text-tx [overflow-wrap:anywhere]">{l.text}</p>
                {l.tainted && <OutsideChip />}
                {writable && undoOpen(l.undo) && <button onClick={() => undo(l.undo)} className={BTN}>Undo</button>}
              </li>
            ))}
          </ul>
        </section>
      ))}
    </article>
  )
}
