import { useEffect, useMemo, useState } from 'react'
import { actions, useStore } from '../lib/store'
import { fmtAgo, fmtClock } from '../lib/util'
import ProactiveCard from '../components/ProactiveCard'
import { ViewHeader, Empty, BTN } from './parts'

// Notification center: every proactive card IRIS raised, grouped by how much it needs you,
// with snooze (this device, 1 hour) and a plain "why am I seeing this" disclosure.

const HOUR = 3600 * 1000
const GROUPS = [
  ['warn', 'Needs a look'],
  ['suggest', 'Suggestions'],
  ['info', 'For your information'],
]

function Why({ card }) {
  return (
    <div className="mt-2 rounded-ctl bg-ink-1 px-3 py-2 text-small leading-relaxed text-tx-2" data-testid="why">
      <p>
        {card.why ? card.why : card.reason ? `IRIS raised this because ${String(card.reason).replace(/^because\s+/i, '')}.` : 'IRIS did not record a reason for this one.'}
      </p>
      <p className="mt-1 text-tx-3">
        Raised {fmtAgo(card.receivedAt)}. Quiet mode in Settings stops these; snoozing hides this one for an hour; IRIS brings it back on whichever device you are using.
      </p>
    </div>
  )
}

export default function ProactiveView() {
  const feed = useStore((s) => s.feed)
  const live = useStore((s) => s.cards)
  const activity = useStore((s) => s.activity)
  const signals = activity.filter((a) => a.kind === 'signal' || a.kind === 'proactive').slice(-12).reverse()
  const liveIds = new Set(live.map((c) => c.id))
  const [showSnoozed, setShowSnoozed] = useState(false)
  const [why, setWhy] = useState(null)
  const now = Date.now()
  useEffect(() => {
    actions.markFeedSeen()
  }, [feed.length])

  // Snooze is hub-side (nudge_feedback): the hub keeps the card and re-delivers it at `until` on any device.
  const snooze = (c) => actions.nudgeFeedback(c, 'snooze', Date.now() + HOUR)
  const isSnoozed = (c) => (c.snoozedUntil || 0) > now
  const visible = useMemo(() => feed.filter((c) => !isSnoozed(c)), [feed]) // eslint-disable-line react-hooks/exhaustive-deps
  const hidden = feed.length - visible.length
  const list = showSnoozed ? feed.filter(isSnoozed) : visible
  const grouped = GROUPS.map(([lv, label]) => [label, list.filter((c) => (c.level || 'info') === lv)]).filter(([, l]) => l.length)

  return (
    <div className="h-full overflow-y-auto pb-10">
      <ViewHeader title="Proactive" note="Things IRIS decided to tell you or do on its own, and the reason it gave.">
        {hidden > 0 && (
          <button onClick={() => setShowSnoozed((v) => !v)} aria-pressed={showSnoozed} className={BTN}>
            {showSnoozed ? 'Back to notifications' : `Snoozed (${hidden})`}
          </button>
        )}
      </ViewHeader>
      {feed.length === 0 && signals.length === 0 ? (
        <Empty title="Quiet so far" body="IRIS has not raised anything on its own. When it does, each note lands here with the reason it fired." />
      ) : (
        <div className={`grid gap-x-10 px-8 ${feed.length > 0 && signals.length > 0 ? 'max-w-[1100px] grid-cols-[minmax(0,520px)_minmax(0,1fr)]' : 'max-w-col grid-cols-1'}`}>
          {feed.length > 0 && (
            <div className="space-y-5">
              {list.length === 0 && <p className="text-body text-tx-3">{showSnoozed ? 'Nothing is snoozed.' : 'Everything is snoozed.'}</p>}
              {grouped.map(([label, cards]) => (
                <section key={label} aria-label={label}>
                  <h3 className="pb-2 text-micro text-tx-3">{label} <span className="tnum">({cards.length})</span></h3>
                  <div className="space-y-3">
                    {cards.map((c) => (
                      <div key={c.id}>
                        <ProactiveCard card={c} live={liveIds.has(c.id)} showWhy={false} />
                        <div className="mt-1.5 flex items-center gap-1 px-1 text-micro text-tx-3">
                          <span>{fmtAgo(c.receivedAt)}</span>
                          <button onClick={() => setWhy(why === c.id ? null : c.id)} aria-expanded={why === c.id} className="press ml-2 rounded-full px-2.5 py-1 hover:text-tx">Why am I seeing this?</button>
                          {showSnoozed ? (
                            <span className="px-2.5 py-1">Comes back later</span>
                          ) : (
                            c.kind !== 'confirmation' && <button onClick={() => snooze(c)} className="press rounded-full px-2.5 py-1 hover:text-tx">Snooze 1h</button>
                          )}
                        </div>
                        {why === c.id && <Why card={c} />}
                      </div>
                    ))}
                  </div>
                </section>
              ))}
            </div>
          )}
          {signals.length > 0 && (
            <aside>
              <h3 className="pb-2 text-small font-medium text-tx-2">Signals it considered</h3>
              <ul className="border-t border-[var(--line)]">
                {signals.map((a) => (
                  <li key={a.id} className="flex gap-3 border-b border-[var(--line)] py-2.5">
                    <span className="w-[58px] shrink-0 pt-[1px] font-mono text-micro text-tx-3 tnum">{fmtClock(a.ts)}</span>
                    <span className="min-w-0">
                      <span className="block truncate text-body text-tx">{a.title}</span>
                      {a.detail && <span className="block truncate text-small text-tx-3">{a.detail}</span>}
                    </span>
                  </li>
                ))}
              </ul>
            </aside>
          )}
        </div>
      )}
    </div>
  )
}
