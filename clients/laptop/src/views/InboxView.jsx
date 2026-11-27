import { useState } from 'react'
import { api } from '../lib/rest'
import { useApi } from '../lib/useApi'
import { sanitizeText } from '../lib/util'
import { ago, canUndo, chipText, sortInbox, statusLabel, targetLabel, tone } from '../lib/capture'
import { ViewHeader, Loading, RestNote, Empty, Chip, ErrorNote, BTN, BTN_SOLID, FIELD } from './parts'

// Inbox (R2-02): everything captured with Ctrl+Shift+Space, typed here, or by voice, and where each item went.
// Undo is available on anything that was filed; the hub removes exactly what it created.
export default function InboxView() {
  const res = useApi('/api/capture/inbox?limit=100', { poll: 15000 })
  const [text, setText] = useState('')
  const [busy, setBusy] = useState(null)
  const [msg, setMsg] = useState(null)
  const rows = sortInbox(res.data?.captures)

  const add = async (e) => {
    e.preventDefault()
    if (!text.trim() || busy) return
    setBusy('add')
    setMsg(null)
    const r = await api('/api/capture', { method: 'POST', body: { text: text.trim(), source: 'typed' } })
    setBusy(null)
    if (!r.ok) setMsg(r.error || 'That did not work.')
    else if (r.data?.ok === false) setMsg('It was captured but could not be filed.')
    if (r.ok) setText('')
    res.reload?.()
  }
  const undo = async (id) => {
    setBusy(id)
    setMsg(null)
    const r = await api(`/api/capture/${id}/undo`, { method: 'POST' })
    setBusy(null)
    if (!r.ok) setMsg(r.error || 'Could not undo that.')
    res.reload?.()
  }

  return (
    <div className="h-full overflow-y-auto pb-10">
      <ViewHeader title="Inbox" note="Quick captures and where they went. Press Ctrl+Shift+Space anywhere to add one." />
      <form className="flex max-w-col items-center gap-2 px-8 pb-4" onSubmit={add}>
        <label htmlFor="inbox-add" className="sr-only">Capture something</label>
        <input id="inbox-add" className={FIELD} value={text} maxLength={1000} placeholder="lab report due thu 5pm" onChange={(e) => setText(e.target.value)} autoComplete="off" />
        <button type="submit" className={BTN_SOLID} disabled={!text.trim() || busy === 'add'}>Capture</button>
      </form>
      {msg && <div className="max-w-col px-8" role="alert"><ErrorNote className="mb-2">{msg}</ErrorNote></div>}
      {res.loading && !res.data ? (
        <Loading />
      ) : res.missing || res.error ? (
        <RestNote res={res} what="Inbox" />
      ) : rows.length === 0 ? (
        <Empty title="Nothing captured yet" body={'Press Ctrl+Shift+Space, type "lab report due thu 5pm" and press Enter.'} />
      ) : (
        <ul className="max-w-col px-8" aria-label="Captured items">
          {rows.map((r) => (
            <li key={r.id} className="flex items-start gap-3 border-t border-[var(--line)] py-3" data-testid="capture-row">
              <div className="min-w-0 flex-1">
                <p className="text-body text-tx [overflow-wrap:anywhere]">{sanitizeText(r.title || r.text) || 'Untitled capture'}</p>
                <p className="mt-1 flex flex-wrap items-center gap-2 text-small text-tx-3">
                  <Chip>{chipText(r)}</Chip>
                  <Chip tone={tone(r.status)}>{statusLabel(r.status)}</Chip>
                  {r.target && <span>{targetLabel(r.target)}</span>}
                  <span>{ago(r.created)}</span>
                </p>
                {r.status === 'failed' && r.error && <p className="mt-1 text-small text-st-fail [overflow-wrap:anywhere]">{sanitizeText(r.error)}</p>}
              </div>
              {canUndo(r) && (
                <button className={`${BTN} shrink-0`} disabled={busy === r.id} onClick={() => undo(r.id)} aria-label={`Undo capture: ${sanitizeText(r.title || r.text) || 'untitled'}`}>Undo</button>
              )}
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}
