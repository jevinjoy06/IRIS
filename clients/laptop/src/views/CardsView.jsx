import { useState } from 'react'
import { api } from '../lib/rest'
import { useApi } from '../lib/useApi'
import { groupDrafts, selectedIds, reviewBody } from '../lib/study'
import { sanitizeText } from '../lib/util'
import { ViewHeader, Col, Empty, ErrorNote, Chip, BTN, BTN_SOLID } from './parts'

// Cards (NF-04): draft flashcards wait here for the owner. Nothing is quizzed until approved; the owner's click
// on this admin-scoped view is the approval (same effect as the cards_approve tool, which always asks).
export default function CardsView() {
  const res = useApi('/api/study/cards', { poll: 20000 })
  const [picked, setPicked] = useState(() => new Set())
  const [busy, setBusy] = useState(false)
  const [msg, setMsg] = useState(null)

  if (res.missing) return <Col><ViewHeader title="Cards" /><Empty title="This hub has no flashcards yet" body="Update the hub to use them." /></Col>
  const drafts = res.data?.drafts || []
  const decks = res.data?.decks || []
  const ids = selectedIds(drafts, picked)

  const toggle = (id) => setPicked((p) => { const n = new Set(p); if (n.has(id)) n.delete(id); else n.add(id); return n })
  const send = async (action, list) => {
    const body = reviewBody(action, list)
    if (!body) return
    setBusy(true)
    setMsg(null)
    const r = await api('/api/study/cards/review', { method: 'POST', body })
    setBusy(false)
    if (!r.ok) setMsg(r.error || 'That did not work')
    else setPicked(new Set())
    res.reload?.()
  }

  return (
    <Col>
      <ViewHeader title="Cards" note="Draft flashcards IRIS made or imported. Approve the ones worth studying; rejecting deletes them.">
        {drafts.length > 0 && <button className={BTN} disabled={busy} onClick={() => setPicked(new Set(drafts.map((d) => d.id)))}>Select all</button>}
        <button className={BTN_SOLID} disabled={busy || ids.length === 0} onClick={() => send('approve', ids)}>Approve {ids.length || ''}</button>
        <button className={BTN} disabled={busy || ids.length === 0} onClick={() => send('reject', ids)}>Reject {ids.length || ''}</button>
      </ViewHeader>
      {(res.error || msg) && <ErrorNote>{res.error || msg}</ErrorNote>}
      {decks.length > 0 && (
        <p className="mb-4 flex flex-wrap gap-2 text-small text-tx-3">
          {decks.map((d) => <Chip key={d.deck} tone="plain">{d.deck}: {d.active || 0} active, {d.drafts || 0} draft</Chip>)}
        </p>
      )}
      {drafts.length === 0 && !res.loading ? (
        <Empty title="Nothing to review" body={'Ask IRIS to "make flashcards from my notes" and the drafts show up here.'} />
      ) : groupDrafts(drafts).map(({ deck, cards }) => (
        <section key={deck} className="mb-5" aria-label={`Deck ${deck}`}>
          <h2 className="mb-2 text-small text-tx-3">{deck}</h2>
          {cards.map((c) => (
            <label key={c.id} className="mb-2 flex cursor-pointer gap-3 rounded-card border border-[var(--line)] bg-ink-2 p-3" data-testid={`card-${c.id}`}>
              <input type="checkbox" className="mt-1" checked={picked.has(c.id)} onChange={() => toggle(c.id)} />
              <span className="min-w-0 flex-1">
                <span className="block text-body text-tx [overflow-wrap:anywhere]">{sanitizeText(c.front)}</span>
                <span className="mt-1 block text-small text-tx-2 [overflow-wrap:anywhere]">{sanitizeText(c.back)}</span>
              </span>
            </label>
          ))}
        </section>
      ))}
    </Col>
  )
}
