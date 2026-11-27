import { useEffect, useState } from 'react'
import { hub } from '../lib/store'
import { addOffer, answerFrame, countdown, dropOffer, pruneOffers, summary } from '../lib/handoff'

// "Continue on this device" offers from another of the owner's devices. This card IS the confirmation: nothing is
// opened, saved or fetched until Accept; Decline (or letting it expire) sends nothing. Items are shown as plain text.
export function HandoffOffers({ offers, now, onAnswer }) {
  if (!offers.length) return null
  return (
    <div className="flex flex-col gap-2">
      {offers.map((o) => (
        <section key={o.id} role="alertdialog" aria-label={summary(o)} data-testid="handoff-card"
          className="rise w-full rounded-card border border-[var(--line-strong)] bg-ink-1/90 px-4 py-3">
          <p className="text-body font-medium text-tx">{summary(o)}</p>
          <ul className="mt-1.5 flex flex-col gap-0.5">
            {o.items.map((it, i) => (
              <li key={i} className="flex items-baseline justify-between gap-3 text-small text-tx-2">
                <span className="truncate">{it.label}</span>
                <span className="shrink-0 text-micro text-tx-3">{it.detail}</span>
              </li>
            ))}
          </ul>
          <p className="mt-1.5 text-micro text-tx-3">Nothing opens until you accept. Offer ends in {countdown(o, now)}.</p>
          <div className="mt-2.5 flex gap-2.5">
            <button onClick={() => onAnswer(o.id, true)} className="press rounded-full border border-[var(--line-strong)] px-3 py-1 text-small text-tx hover:border-wash/30">
              Accept
            </button>
            <button onClick={() => onAnswer(o.id, false)} className="press rounded-full border border-[var(--line)] px-3 py-1 text-small text-tx-2 hover:text-tx">
              Decline
            </button>
          </div>
        </section>
      ))}
    </div>
  )
}

export default function HandoffCard() {
  const [offers, setOffers] = useState([])
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    const offs = [
      hub.on('handoff_offer', (m) => setOffers((l) => addOffer(l, m))),
      hub.on('handoff_result', (m) => setOffers((l) => dropOffer(l, m?.id))),
    ]
    const t = setInterval(() => {
      setNow(Date.now())
      setOffers((l) => {
        const kept = pruneOffers(l)
        return kept.length === l.length ? l : kept
      })
    }, 1000)
    return () => {
      offs.forEach((off) => off())
      clearInterval(t)
    }
  }, [])
  const answer = (id, accept) => {
    hub.send(answerFrame(id, accept))
    setOffers((l) => dropOffer(l, id))
  }
  return <HandoffOffers offers={offers} now={now} onAnswer={answer} />
}
