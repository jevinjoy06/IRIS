import { useState } from 'react'
import { BTN, BTN_SOLID } from '../views/parts'
import { Plain } from './parts'
import { forge } from './forgeApi'
import { failure, oneLine } from '../lib/workshop'

/** Tool ideas IRIS noticed. Saying yes only queues the writing; it happens on a later turn you start yourself. */
export default function Proposals({ proposals, onDecided }) {
  const [busy, setBusy] = useState('')
  const [msg, setMsg] = useState(null)
  if (!proposals.length) return null
  const decide = async (id, decision) => {
    setBusy(id); setMsg(null)
    const r = await forge.decide(id, decision)
    setBusy('')
    if (r.ok) { setMsg({ ok: true, text: decision === 'accepted' ? 'Queued. IRIS will write it after your next message to her. Nothing runs until you have read and approved it.' : 'Okay.' }); onDecided?.() } else setMsg({ ok: false, text: failure(r).message })
  }
  return (
    <section aria-labelledby="ws-proposals" className="mt-6">
      <h3 id="ws-proposals" className="text-small font-medium text-tx-2">Tools IRIS could write for you</h3>
      <ul className="mt-2 space-y-2" aria-label="Tool ideas" data-testid="proposals">
        {proposals.map((p) => (
          <li key={p.id} className="rounded-card border border-[var(--line)] bg-ink-1 p-3">
            <p className="text-small text-tx-3">IRIS noticed this</p>
            <p className="mt-1 text-body text-tx"><Plain max={300}>{p.sentence}</Plain></p>
            <p className="mt-1 text-micro text-tx-3">Saying yes only puts the writing in a queue. You still read the result and approve it yourself.</p>
            <div className="mt-2 flex flex-wrap gap-2">
              <button type="button" className={BTN_SOLID} disabled={busy === p.id} aria-label={`Accept: ${oneLine(p.sentence, 80)}`} onClick={() => decide(p.id, 'accepted')}>Yes, write it</button>
              <button type="button" className={BTN} disabled={busy === p.id} aria-label={`Not now: ${oneLine(p.sentence, 80)}`} onClick={() => decide(p.id, 'declined')}>Not now</button>
              <button type="button" className={BTN} disabled={busy === p.id} aria-label={`Dismiss: ${oneLine(p.sentence, 80)}`} onClick={() => decide(p.id, 'dismissed')}>Dismiss</button>
            </div>
          </li>
        ))}
      </ul>
      <div aria-live="polite">{msg && <p role={msg.ok ? 'status' : 'alert'} className={`mt-2 text-small ${msg.ok ? 'text-st-ok' : 'text-st-fail'}`}>{msg.text}</p>}</div>
    </section>
  )
}
