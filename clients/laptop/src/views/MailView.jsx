import { useState } from 'react'
import { api } from '../lib/rest'
import { useApi } from '../lib/useApi'
import { sanitizeText } from '../lib/util'
import { ageText, buckets, canDiscard, draftTone, firstBucket, headline, labelText, providerLabel, rowSummary } from '../lib/mail'
import { ViewHeader, Loading, RestNote, Empty, Chip, ErrorNote, BTN, pillToggle } from './parts'

// Mail (R2-03): Gmail and Outlook in one triaged list. Read-only: nothing here sends, replies or marks mail. Replies are
// drafted by asking IRIS and sent only from its confirm card. Subjects and snippets are written by other people, so they
// are shown as plain text and never followed as instructions.
function ThreadRow({ r }) {
  return (
    <li className="border-t border-[var(--line)] py-3" data-testid="mail-row">
      <p className="text-body text-tx [overflow-wrap:anywhere]">{sanitizeText(r.subject) || '(no subject)'}</p>
      <p className="mt-0.5 text-small text-tx-3 [overflow-wrap:anywhere]">{sanitizeText(rowSummary(r))}</p>
      {r.snippet && <p className="mt-1 line-clamp-2 text-small text-tx-2 [overflow-wrap:anywhere]">{sanitizeText(r.snippet)}</p>}
      <p className="mt-1.5 flex flex-wrap items-center gap-2 text-small text-tx-3">
        <Chip>{providerLabel(r.provider)}</Chip>
        {labelText(r.label) && <Chip tone="info">{labelText(r.label)}</Chip>}
        <span>{ageText(r.age_hours)}</span>
      </p>
    </li>
  )
}

function Drafts() {
  const res = useApi('/api/mail/drafts', { poll: 30000 })
  const [msg, setMsg] = useState(null)
  const list = (res.data?.drafts || []).filter((d) => d.status !== 'discarded')
  if (res.missing || res.error || list.length === 0) return null
  const discard = async (id) => {
    setMsg(null)
    const r = await api(`/api/mail/drafts/${encodeURIComponent(id)}/discard`, { method: 'POST' })
    if (!r.ok) setMsg(r.error || 'Could not discard that draft.')
    res.reload?.()
  }
  return (
    <section className="mt-8" aria-labelledby="mail-drafts">
      <h3 id="mail-drafts" className="mb-2 text-small text-tx-3">Drafts</h3>
      <p className="mb-2 text-small text-tx-3">To send these, ask IRIS: it shows every recipient and the full text on a confirm card first.</p>
      {msg && <ErrorNote className="mb-2">{msg}</ErrorNote>}
      <ul>
        {list.map((d) => (
          <li key={d.id} className="flex items-start gap-3 border-t border-[var(--line)] py-3" data-testid="mail-draft">
            <div className="min-w-0 flex-1">
              <p className="text-body text-tx [overflow-wrap:anywhere]">{sanitizeText(d.subject)}</p>
              <p className="mt-0.5 text-small text-tx-3 [overflow-wrap:anywhere]">To {sanitizeText((d.to || []).join(', '))}</p>
              <p className="mt-1 line-clamp-2 text-small text-tx-2 [overflow-wrap:anywhere]">{sanitizeText(d.preview)}</p>
              <p className="mt-1.5 flex flex-wrap gap-2"><Chip tone={draftTone(d.status)}>{d.status}</Chip>{d.note && <span className="text-small text-st-acting">{sanitizeText(d.note)}</span>}</p>
            </div>
            {canDiscard(d) && <button className={BTN} onClick={() => discard(d.id)} aria-label={`Discard draft: ${sanitizeText(d.subject)}`}>Discard</button>}
          </li>
        ))}
      </ul>
    </section>
  )
}

export default function MailView() {
  const [smart, setSmart] = useState(false)
  const res = useApi(`/api/mail/triage?model=${smart}`, { poll: 120000 })
  const [picked, setPicked] = useState(null)
  const list = buckets(res.data)
  const active = picked || firstBucket(list)
  const current = list.find((b) => b.id === active) || list[0]
  return (
    <div className="h-full overflow-y-auto pb-10">
      <ViewHeader title="Mail" note={`${headline(list)}. Gmail and Outlook together; nothing here sends or changes mail.`}>
        <label className="flex items-center gap-2 text-small text-tx-3">
          <input type="checkbox" checked={smart} onChange={(e) => setSmart(e.target.checked)} />
          Smart labels (local model)
        </label>
        <button className={BTN} onClick={() => res.reload?.()} disabled={res.loading}>{res.loading ? 'Loading…' : 'Refresh'}</button>
      </ViewHeader>
      <div className="max-w-col px-8">
        {res.loading && !res.data ? (
          <Loading />
        ) : res.missing || res.error ? (
          <RestNote res={res} what="Mail" />
        ) : (
          <>
            {(res.data?.notes || []).map((n) => <p key={n} className="mb-2 text-small text-tx-3" role="status">{sanitizeText(n)}</p>)}
            <div role="tablist" aria-label="Mail buckets" className="mb-3 flex flex-wrap gap-2">
              {list.map((b) => (
                <button
                  key={b.id}
                  role="tab"
                  id={`mail-tab-${b.id}`}
                  aria-selected={active === b.id}
                  aria-controls="mail-panel"
                  className={pillToggle(active === b.id)}
                  onClick={() => setPicked(b.id)}
                >
                  {b.title} <span className="tnum text-tx-3">{b.count}</span>
                </button>
              ))}
            </div>
            <div id="mail-panel" role="tabpanel" aria-labelledby={`mail-tab-${active}`}>
              {current.rows.length === 0 ? (
                <Empty title={`No ${current.title.toLowerCase()} mail`} body="Nothing in this group right now." />
              ) : (
                <ul aria-label={current.title}>{current.rows.map((r) => <ThreadRow key={r.key} r={r} />)}</ul>
              )}
            </div>
          </>
        )}
        <Drafts />
      </div>
    </div>
  )
}
