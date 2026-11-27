import { useState } from 'react'
import { api } from '../lib/rest'
import { useApi, asList } from '../lib/useApi'
import { sanitizeText } from '../lib/util'
import { pronunciationBody, pronunciationRows } from '../lib/lexicon'

// "Say it like this": type how a word should sound. The hub stores it in the personal lexicon and every voice
// client picks it up. Owner-typed only; saving needs the admin scope.
export default function LexiconPanel() {
  const res = useApi('/api/lexicon')
  const [written, setWritten] = useState('')
  const [spoken, setSpoken] = useState('')
  const [msg, setMsg] = useState(null)
  const [busy, setBusy] = useState(false)
  if (res.missing) return null // an older hub without the lexicon routes: show nothing

  const save = async (w, s) => {
    const b = pronunciationBody(w, s)
    if (!b.ok) return setMsg({ ok: false, text: b.error })
    setBusy(true)
    setMsg(null)
    const r = await api('/api/lexicon/pronunciations', { method: 'PUT', body: b.body })
    setBusy(false)
    if (r.ok) {
      setMsg({ ok: true, text: b.body.spoken ? `Saved. IRIS will say ${sanitizeText(b.body.written)} like "${sanitizeText(b.body.spoken)}".` : 'Cleared.' })
      setWritten('')
      setSpoken('')
      res.reload()
    } else setMsg({ ok: false, text: r.error || 'Could not save that.' })
  }

  const rows = pronunciationRows(asList(res.data, 'entries')).filter((r) => r.spoken)
  return (
    <section className="mt-6 rounded-card border border-[var(--line)] bg-ink-2 p-4" aria-label="How IRIS says things">
      <h3 className="text-lead text-tx">How IRIS says things</h3>
      <p className="mt-0.5 max-w-prose text-small text-tx-3">Type a word and how it should sound, for example Basys and bay-siss. Course codes like MATH 2414 are read as numbers on their own.</p>
      <form onSubmit={(e) => { e.preventDefault(); save(written, spoken) }} className="mt-3 flex flex-wrap items-center gap-2">
        <input value={written} onChange={(e) => setWritten(e.target.value)} placeholder="Written" aria-label="Written form" maxLength={80} className="w-40 rounded-ctl border border-[var(--line-strong)] bg-transparent px-3 py-1.5 text-small text-tx outline-none focus:border-st-idle/50" />
        <input value={spoken} onChange={(e) => setSpoken(e.target.value)} placeholder="Say it like this" aria-label="Spoken form" maxLength={80} className="w-48 rounded-ctl border border-[var(--line-strong)] bg-transparent px-3 py-1.5 text-small text-tx outline-none focus:border-st-idle/50" />
        <button disabled={busy || !written.trim()} className="press rounded-full bg-tx px-4 py-1.5 text-small font-medium text-ink-0 hover:opacity-90 disabled:opacity-40">Save</button>
        {msg && <span role="status" className={`text-small ${msg.ok ? 'text-st-ok' : 'text-st-fail'}`}>{msg.text}</span>}
      </form>
      {rows.length > 0 && (
        <ul className="mt-3 space-y-1">
          {rows.map((r) => (
            <li key={r.written} className="flex items-center gap-2 text-small">
              <span className="text-tx">{sanitizeText(r.written)}</span>
              <span className="text-tx-3">says</span>
              <span className="text-tx-2">{sanitizeText(r.spoken)}</span>
              <button onClick={() => save(r.written, '')} disabled={busy} aria-label={`Clear pronunciation of ${r.written}`} className="press ml-auto text-micro text-tx-3 hover:text-tx">Clear</button>
            </li>
          ))}
        </ul>
      )}
    </section>
  )
}
