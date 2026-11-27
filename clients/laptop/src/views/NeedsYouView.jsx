import { useCallback, useEffect, useState } from 'react'
import ConfirmCard from '../components/ConfirmCard'
import DeviceRequestCard from '../components/DeviceRequestCard'
import ProactiveCard from '../components/ProactiveCard'
import Icon from '../components/Icon'
import { ViewHeader, Empty, BTN } from './parts'
import { ViewOnlyNote } from './autonomyParts'
import ApprovalsSection from './ApprovalsSection'
import QuarantineSection from './QuarantineSection'
import { api } from '../lib/rest'
import { actions, useStore } from '../lib/store'
import { adminFromProbe, canWrite } from '../lib/refresh'
import { MAX_SHOWN, buildNeeds, liveArming, needsNote } from '../lib/needs'
import { useLabs } from './LabsSection'
import { useWorkshopAccess, useForgeNeeds } from '../workshop/hooks'
import { Plain } from '../workshop/parts'

// Needs you (r7 2.1): the one place every decision waits. Live cards (approvals, plans, new devices) come first, oldest
// blocking first with "can't undo" ahead of "can undo"; then approvals the hub parked, things IRIS suggests, facts held
// for review and draft flashcards. Every card is the real one, so every key, arming, must-scroll and typed-confirm
// rule is unchanged: this view only orders and frames them. A plan that is already running is listed apart.
const GROUP_OF = { approval: 'now', plan: 'now', device: 'now', held: 'held', proactive: 'suggest', memory: 'memory', deck: 'deck' }
const GROUP_TITLE = { now: 'Waiting on you', held: 'Held for your OK', suggest: 'IRIS suggests', memory: 'Facts to review', deck: 'Flashcards' }

// Tool Workshop items (Labs). Never an inline Approve: approval needs the full page, so each one only opens the Workshop.
export function ForgeGroup({ items }) {
  return (
    <section aria-labelledby="needs-forge" className="space-y-3" data-needs-kind="forge">
      <h3 id="needs-forge" className="text-small font-medium text-tx-2">Tool Workshop</h3>
      <ul className="space-y-3" aria-label="Tool Workshop requests">
        {items.map((i) => (
          <li key={i.id} data-forge-item={i.kind} className="flex max-w-prose-card flex-wrap items-center gap-3 rounded-card border border-[var(--line)] bg-ink-1 px-4 py-3">
            <p className="min-w-0 flex-1 text-body text-tx"><Plain max={320}>{i.text}</Plain></p>
            <button className={BTN} onClick={() => actions.goto('workshop', { q: i.name ? `tool:${i.name}` : '' })}>{i.kind === 'forge_review' ? 'Open and review' : 'Look'}</button>
          </li>
        ))}
      </ul>
    </section>
  )
}

function Group({ id, title, children }) {
  return (
    <section aria-labelledby={`needs-${id}`} className="space-y-3">
      <h3 id={`needs-${id}`} className="text-small font-medium text-tx-2">{title}</h3>
      {children}
    </section>
  )
}

function useDraftDecks() {
  const [n, setN] = useState(0)
  const rev = useStore((s) => s.autonomy.rev)
  const labsOn = useStore((s) => s.labsEnabled) // /api/study/cards is a Labs route: not asked while Labs is off
  useEffect(() => {
    let live = true
    if (!labsOn) { setN(0); return undefined }
    api('/api/study/cards').then((r) => {
      const drafts = r?.ok && Array.isArray(r.data?.drafts) ? r.data.drafts.length : 0
      if (live) setN(drafts)
    })
    return () => { live = false }
  }, [rev, labsOn])
  return n
}

export default function NeedsYouView() {
  const confirmations = useStore((s) => s.confirmations)
  const deviceRequests = useStore((s) => s.deviceRequests)
  const cards = useStore((s) => s.cards)
  const approvals = useStore((s) => s.approvals)
  const quarantine = useStore((s) => s.quarantine)
  const autoRev = useStore((s) => s.autonomy.rev)
  const decks = useDraftDecks()
  const labs = useLabs()
  const connected = useStore((s) => s.connected)
  const ws = useWorkshopAccess(labs.enabled, connected)
  const forgeItems = useForgeNeeds(ws.allowed, autoRev)
  const [admin, setAdmin] = useState(null)
  useEffect(() => {
    let live = true
    if (!approvals.length && !quarantine.length) return undefined
    api('/api/approvals?status=pending&limit=1').then((r) => { if (live) setAdmin((a) => adminFromProbe(r) ?? a) })
    return () => { live = false }
  }, [autoRev, approvals.length, quarantine.length])
  const denied = useCallback((res) => { if (res?.status === 403 || res?.status === 401) setAdmin(false) }, [])
  const writable = canWrite(admin)

  const { items, running, count } = buildNeeds({ confirmations, deviceRequests, cards, approvals, quarantine }, { decks })
  const live = items.filter((i) => GROUP_OF[i.kind] === 'now')
  const shownLive = live.slice(0, MAX_SHOWN)
  const { armKey, keyId } = liveArming(live)
  const order = ['now', 'held', 'suggest', 'memory', 'deck'].filter((g) => items.some((i) => GROUP_OF[i.kind] === g))
  const note = needsNote(count, running.length)

  const body = (g) => {
    const list = items.filter((i) => GROUP_OF[i.kind] === g)
    if (g === 'now') {
      return (
        <>
          <ul className="space-y-3" aria-label="Decisions waiting on you">
            {shownLive.map((i) => (
              <li key={i.id} className="max-w-prose-card" data-needs-kind={i.kind}>
                {i.kind === 'device' ? <DeviceRequestCard r={i.ref} /> : <ConfirmCard c={i.ref} armKey={armKey} keysLive={i.id === keyId} />}
              </li>
            ))}
          </ul>
          {live.length > MAX_SHOWN && <p className="text-small text-tx-3">Showing {MAX_SHOWN} of {live.length}. Answer these first.</p>}
        </>
      )
    }
    if (g === 'held') return <div className="max-w-prose-card">{admin === false && <ViewOnlyNote />}<ApprovalsSection writable={writable} onDenied={denied} /></div>
    if (g === 'memory') return <div className="max-w-prose-card"><QuarantineSection writable={writable} onDenied={denied} /></div>
    if (g === 'suggest') {
      return (
        <ul className="space-y-3" aria-label="Suggestions from IRIS">
          {list.slice(0, MAX_SHOWN).map((i) => <li key={i.id} className="max-w-prose-card"><ProactiveCard card={i.ref} /></li>)}
        </ul>
      )
    }
    return (
      <div className="flex max-w-prose-card flex-wrap items-center gap-3 rounded-card border border-[var(--line)] bg-ink-1 px-4 py-3">
        <p className="min-w-0 flex-1 text-body text-tx [overflow-wrap:anywhere]">{list[0].count} {list[0].count === 1 ? 'flashcard draft is' : 'flashcard drafts are'} ready to review.</p>
        <button className={BTN} onClick={() => actions.setView('cards')}>Review</button>
      </div>
    )
  }

  return (
    <div className="h-full overflow-y-auto pb-10" data-testid="needs-you">
      <ViewHeader title="Needs you" note={note} />
      <p className="sr-only" role="status" aria-live="polite">{count ? `${count} waiting for you` : 'Nothing is waiting for you right now'}</p>
      {items.length === 0 && forgeItems.length === 0 ? (
        <Empty
          title={<span className="inline-flex items-center gap-2"><Icon name="bell" size={18} className="text-tx-3" />Nothing needs you</span>}
          body="When IRIS wants to send, delete or buy something, it waits here for your OK."
        />
      ) : (
        <div className="max-w-col space-y-6 px-8 max-md:px-4" aria-label="Needs your attention">
          {order.map((g) => <Group key={g} id={g} title={GROUP_TITLE[g]}>{body(g)}</Group>)}
          {forgeItems.length > 0 && <ForgeGroup items={forgeItems} />}
        </div>
      )}
      {running.length > 0 && (
        <div className="mt-6 max-w-col space-y-3 px-8 max-md:px-4">
          <Group id="running" title="Running now">
            <ul className="space-y-3">
              {running.map((r) => <li key={r.id} className="max-w-prose-card"><ConfirmCard c={r.ref} /></li>)}
            </ul>
          </Group>
        </div>
      )}
    </div>
  )
}
