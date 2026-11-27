import { useEffect, useRef, useState } from 'react'
import OrbHero from './OrbHero'
import Icon from './Icon'
import InputBar from './InputBar'
import LatestExchange, { useLatestExchange } from './LatestExchange'
import WindowBar from './WindowBar'
import HealthBanner from './HealthBanner'
import ApprovalBar from './ApprovalBar'
import NeedsYouView from '../views/NeedsYouView'
import WorkshopView from '../views/WorkshopView'
import { useWorkshopAccess } from '../workshop/hooks'
import ApprovalStack from './ApprovalStack'
import DeviceRequestCard from './DeviceRequestCard'
import DevicesView from '../views/DevicesView'
import TasksView from '../views/TasksView'
import ProactiveView from '../views/ProactiveView'
import MemoryView from '../views/MemoryView'
import SystemView from '../views/SystemView'
import ModelsView from '../views/ModelsView'
import ConnectionsView from '../views/ConnectionsView'
import SettingsView from '../views/SettingsView'
import LogView from '../views/LogView'
import ConversationsView from '../views/ConversationsView'
import PrivacyView from '../views/PrivacyView'
import ScenesView from '../views/ScenesView'
import SkillsView from '../views/SkillsView'
import CoursesView from '../views/CoursesView'
import CardsView from '../views/CardsView'
import HealthView from '../views/HealthView'
import InboxView from '../views/InboxView'
import TodayView from '../views/TodayView'
import MailView from '../views/MailView'
import AssignmentsView from '../views/AssignmentsView'
import AboutView from '../views/AboutView'
import LiveView from '../views/LiveView'
import LiveFeedsView from '../views/LiveFeedsView'
import { sendWithLive } from '../lib/liveStore'
import GoalsView from '../views/GoalsView'
import { ONBOARDING_HIDDEN_KEY, shouldDefaultToToday } from '../lib/today'
import AlarmCard from './AlarmCard'
import { actions, deriveOrbState, getState, selectNeedsCount, useStore } from '../lib/store'
import { isDecision } from '../lib/needs'
import { STATE_LABEL, STATE_COLOR, badgeText } from '../lib/util'
import { navLayout, placeOf, normalizeView, presence, withLabs } from '../lib/nav'
import { useLabs } from '../views/LabsSection'
import HelpView from '../views/HelpView'
import StatusDot from './StatusDot'
import UndoToast from './UndoToast'
import ScheduledView, { WatchesTab, AutomationsTab } from '../views/ScheduledView'
import { adminFromProbe, pendingFromProbe } from '../lib/refresh'
import { api } from '../lib/rest'
import { config } from '../lib/config'
import { pillToggle } from '../views/parts'

// View id -> component. The sidebar is driven by lib/nav.js (places and tabs); persisted/old view ids all resolve here.
const VIEWS = {
  today: TodayView, tasks: TasksView, goals: GoalsView, inbox: InboxView, mail: MailView, conversations: ConversationsView,
  devices: DevicesView, proactive: ProactiveView, connections: ConnectionsView, live: LiveView, livefeeds: LiveFeedsView, scenes: ScenesView, skills: SkillsView,
  assignments: AssignmentsView, courses: CoursesView, cards: CardsView, memory: MemoryView, privacy: PrivacyView, system: SystemView,
  health: HealthView, models: ModelsView, log: LogView, settings: SettingsView, help: HelpView, about: AboutView, needs: NeedsYouView,
  scheduled: ScheduledView, watches: WatchesTab, automations: AutomationsTab, workshop: WorkshopView,
}
// Views that show the full approval card in place (Today and Ask keep the cards where the request arose; Needs you is the queue).
const CARD_VIEWS = new Set(['today', 'conversations'])
const OWN_QUEUE = new Set(['needs'])

// Which gated places have something in them: admin scope (Hub group), course data (School), a mail account (Mail).
function useNavCtx(connected, labsOn = false) {
  const [ctx, setCtx] = useState({ admin: false, hasCourses: false, hasMail: false })
  useEffect(() => {
    if (!connected) return undefined
    let live = true
    const probe = async () => {
      // /api/study/* is a Labs route: while Labs is off it 404s (red console noise), so it is not asked at all
      const none = Promise.resolve({ ok: false, missing: true })
      const [ap, co, as, ca, ml] = await Promise.all([
        api('/api/approvals?status=pending&limit=100'), labsOn ? api('/api/study/courses') : none, labsOn ? api('/api/study/assignments') : none,
        labsOn ? api('/api/study/cards') : none, api('/api/mail/triage?model=false'),
      ])
      if (!live) return
      const pending = pendingFromProbe(ap)
      if (pending) actions.syncApprovals(pending)
      const buckets = ml.ok && ml.data?.buckets && typeof ml.data.buckets === 'object' ? Object.values(ml.data.buckets).reduce((n, b) => n + (Array.isArray(b) ? b.length : 0), 0) : 0
      const accounts = ml.ok && Array.isArray(ml.data?.accounts) ? ml.data.accounts.length : 0
      const p = presence({ courses: co.ok ? co.data : null, assignments: as.ok ? as.data : null, cards: ca.ok ? ca.data : null, mailBuckets: buckets + accounts })
      setCtx((c) => ({ ...c, ...p, admin: adminFromProbe(ap) ?? c.admin }))
    }
    probe()
    const t = setInterval(probe, 5 * 60 * 1000)
    return () => { live = false; clearInterval(t) }
  }, [connected, labsOn])
  return ctx
}

function NavButton({ place, current, onGo, badge, badgeKind }) {
  return (
    <button
      onClick={() => onGo(place)}
      aria-current={current ? 'page' : undefined}
      data-nav-item=""
      className={`press hov relative flex w-full items-center gap-3 rounded-ctl px-3 py-1.5 text-left text-body [@media(pointer:coarse)]:min-h-11 ${current ? 'bg-wash/[0.07] text-tx shadow-[inset_2px_0_0_var(--accent)]' : 'text-tx-2'}`}
    >
      <Icon name={place.icon} size={16} className={current ? 'text-accent' : 'text-tx-3'} />
      <span className="min-w-0 flex-1 truncate">{place.label}</span>
      {badge > 0 && badgeKind === 'needs' && <span className="shrink-0 rounded-full bg-attn px-1.5 text-micro font-medium text-ink-0 tnum" aria-label={`${badge} waiting for you`}>{badgeText(badge)}</span>}
    </button>
  )
}

// A collapsed-by-default disclosure ("More", "Advanced"). Closed, it shows only the place you are in; open, small headings split it.
function NavGroup({ part, open, onToggle, renderItem }) {
  if (part.total === 0) return null
  return (
    <div className="mt-3">
      <button
        type="button"
        onClick={onToggle}
        aria-expanded={open}
        aria-controls={part.id}
        data-nav-item=""
        className="press hov flex w-full items-center gap-2 rounded-ctl px-3 py-1.5 text-left text-small text-tx-3 [@media(pointer:coarse)]:min-h-11"
      >
        <span className="flex-1">{part.label}</span>
        <Icon name="chevron" size={12} className={`transition-transform duration-200 motion-reduce:transition-none ${open ? 'rotate-90' : ''}`} />
      </button>
      <div id={part.id} className="mt-0.5">
        {part.sections.map((sec) => (
          <div key={sec.key || 'rest'} role="group" aria-label={open && sec.title ? sec.title : undefined} className={open && sec.title ? 'mt-1.5' : ''}>
            {open && sec.title && <p aria-hidden="true" className="px-3 pb-0.5 pt-1 text-micro text-tx-3">{sec.title}</p>}
            <ul className="space-y-0.5">{sec.items.map((p) => <li key={p.id}>{renderItem(p)}</li>)}</ul>
          </div>
        ))}
      </div>
    </div>
  )
}

// Up/Down/Home/End move between the sidebar buttons. Every button stays a normal Tab stop, so Tab order is unchanged.
function navKeys(e) {
  const k = e.key
  if (k !== 'ArrowDown' && k !== 'ArrowUp' && k !== 'Home' && k !== 'End') return
  const items = [...e.currentTarget.querySelectorAll('[data-nav-item]')]
  const i = items.indexOf(document.activeElement)
  if (i < 0) return
  e.preventDefault()
  const next = k === 'Home' ? 0 : k === 'End' ? items.length - 1 : (i + (k === 'ArrowDown' ? 1 : -1) + items.length) % items.length
  items[next].focus()
}

// Tabs for a place that covers several views. Arrow keys move; the tab is a real view id so deep links and the palette keep working.
function PlaceTabs({ place, view }) {
  const tabs = place.tabs || []
  if (tabs.length < 2) return null
  const onKey = (e) => {
    const i = tabs.findIndex((t) => t.view === view)
    const step = e.key === 'ArrowRight' ? 1 : e.key === 'ArrowLeft' ? -1 : 0
    const jump = e.key === 'Home' ? 0 : e.key === 'End' ? tabs.length - 1 : -1
    if (!step && jump < 0) return
    e.preventDefault()
    const next = jump >= 0 ? tabs[jump] : tabs[(i + step + tabs.length) % tabs.length]
    actions.setView(next.view)
    requestAnimationFrame(() => document.getElementById(`place-tab-${next.view}`)?.focus())
  }
  return (
    <div role="tablist" aria-label={place.label} onKeyDown={onKey} className="flex shrink-0 flex-wrap gap-2 px-8 pb-2">
      {tabs.map((t) => (
        <button key={t.view} role="tab" id={`place-tab-${t.view}`} aria-selected={view === t.view} tabIndex={view === t.view ? 0 : -1} onClick={() => actions.setView(t.view)} className={`${pillToggle(view === t.view)} [@media(pointer:coarse)]:min-h-11`}>
          {t.label}
        </button>
      ))}
    </div>
  )
}

// A remembered open/closed flag for a sidebar group. Storage can be unavailable: then it simply starts closed each time.
function useStoredFlag(key) {
  const [v, setV] = useState(() => { try { return localStorage.getItem(key) === '1' } catch { return false } })
  const set = (f) => setV((o) => {
    const n = typeof f === 'function' ? f(o) : f
    try { localStorage.setItem(key, n ? '1' : '0') } catch { /* storage unavailable: not remembered */ }
    return n
  })
  return [v, set]
}

// Below Tailwind's md the sidebar is an off-canvas drawer and the message box moves to the bottom of the page.
function useNarrow() {
  const q = '(max-width: 767.98px)'
  const [narrow, setNarrow] = useState(() => window.matchMedia?.(q).matches ?? false)
  useEffect(() => {
    const m = window.matchMedia?.(q)
    if (!m) return
    const on = () => setNarrow(m.matches)
    m.addEventListener('change', on)
    return () => m.removeEventListener('change', on)
  }, [])
  return narrow
}

export default function CommandCenter({ input }) {
  const narrow = useNarrow()
  const [menu, setMenu] = useState(false)
  const [moreOpen, setMoreOpen] = useStoredFlag('iris.nav.more')
  const [advOpen, setAdvOpen] = useStoredFlag('iris.nav.advanced')
  const drawerOpen = narrow && menu
  useEffect(() => { if (!narrow) setMenu(false) }, [narrow])
  useEffect(() => {
    if (!drawerOpen) return
    const onKey = (e) => { if (e.key === 'Escape') { e.stopPropagation(); setMenu(false) } }
    window.addEventListener('keydown', onKey, true)
    return () => window.removeEventListener('keydown', onKey, true)
  }, [drawerOpen])
  const closeMenu = () => {
    setMenu(false)
    document.querySelector('.nav-menu-btn')?.focus({ preventScroll: true })
  }
  const stored = useStore((s) => s.view)
  const labs = useLabs() // V1-01: Labs views are hidden and not routable while the switch is off
  const view = VIEWS[stored] ? normalizeView(stored, labs.enabled) : 'today'
  const orb = useStore(deriveOrbState)
  const connected = useStore((s) => s.connected)
  const sending = useStore((s) => s.sending)
  const confirmations = useStore((s) => s.confirmations)
  const deviceRequests = useStore((s) => s.deviceRequests)
  const needsYou = useStore(selectNeedsCount)
  useEffect(() => { actions.setLabsEnabled(labs.enabled) }, [labs.enabled])
  const navCtx = { ...useNavCtx(connected, labs.enabled), workshop: useWorkshopAccess(labs.enabled, connected).allowed }
  const raw = placeOf(view).place
  const current = withLabs(raw, labs.enabled) || raw
  const layout = navLayout({ ...navCtx, isHub: config.isHub, labs: labs.enabled }, current.id, { more: moreOpen, advanced: advOpen })
  // After first-run is done, the Command Center opens on Today instead of Tasks (once per launch; later nav is untouched).
  useEffect(() => {
    let flag = null
    try { flag = localStorage.getItem(ONBOARDING_HIDDEN_KEY) } catch { /* storage unavailable: stay on Tasks */ }
    if (shouldDefaultToToday(getState().view, flag)) actions.setView('today')
  }, [])
  const exchange = useLatestExchange()
  const bar = (
    <InputBar
      open={input.open}
      seed={input.seed}
      onOpen={input.openWith}
      onClose={input.close}
      onSend={sendWithLive}
      disabled={!connected || sending}
      connected={connected}
      hints
    />
  )
  const View = VIEWS[view]
  const go = (p) => {
    if (p.scrollTo) actions.goto(p.view, { scrollTo: p.scrollTo })
    else actions.setView(p.view)
    if (narrow) setMenu(false)
  }
  const isCurrent = (p) => p.id === current.id && !(p.id === 'permissions')
  const item = (p) => (
    <NavButton place={p} current={isCurrent(p)} onGo={go} badge={p.id === 'needs' ? needsYou : 0} badgeKind="needs" />
  )
  // Approval cards sit just above the composer (with her reply) whenever the owner has an exchange going, so a request that
  // needs a decision is answered where it was typed. Other views keep the compact bar; Needs you is its own queue.
  const panelOn = exchange.ex.active && !exchange.hidden && !(view === 'conversations' && exchange.ex.phase === 'done') // Ask already lists finished turns
  const showCards = (confirmations.length > 0 || deviceRequests.length > 0) && !OWN_QUEUE.has(view) && (CARD_VIEWS.has(view) || (exchange.ex.active && !exchange.hidden))
  const decisions = confirmations.filter(isDecision) // a plan that is already running is not waiting for you
  const showBar = (decisions.length > 0 || deviceRequests.length > 0) && !showCards && !OWN_QUEUE.has(view)
  const sub = !connected ? 'Can’t reach your hub' : config.isHub ? 'This PC is your hub' : 'Connected to IRIS on your desktop'

  return (
    <div className="flex h-full bg-ink-0">
      <div className="nav-scrim fixed inset-0 z-30 bg-black/55" data-open={drawerOpen} onClick={closeMenu} aria-hidden="true" />
      <aside
        id="cc-nav"
        data-open={narrow ? drawerOpen : true}
        className="nav-drawer relative flex w-[232px] shrink-0 flex-col border-r border-[var(--line)] bg-ink-1"
      >
        <div className="drag shrink-0 px-4 pb-2 pt-4" data-testid="sidebar-head">
          <div className="flex items-center gap-3.5">
            <span style={{ '--orb-ring': '2px' }} className="inline-flex h-16 w-16 shrink-0 items-center justify-center" data-testid="sidebar-orb"><OrbHero orbState={orb} size={64} /></span>
            <div className="min-w-0 flex-1">
              <p className="truncate text-title tracking-[0.12em] text-tx">IRIS</p>
              <p className="mt-0.5 flex items-center gap-1.5 text-small" aria-live="polite" data-testid="sidebar-state">
                <span aria-hidden="true" className="h-1.5 w-1.5 shrink-0 rounded-full bg-current transition-colors duration-200" style={{ color: STATE_COLOR[orb] }} />
                <span className="truncate transition-colors duration-200" style={{ color: STATE_COLOR[orb] }}>{STATE_LABEL[orb]}</span>
              </p>
            </div>
          </div>
          <p className="mt-2 text-micro text-tx-3 [overflow-wrap:anywhere]">{sub}</p>
          <span className="no-drag -ml-2 mt-0.5 inline-block"><StatusDot /></span>
        </div>
        <nav className="mt-1 flex min-h-0 flex-1 flex-col" aria-label="Command Center" onKeyDown={navKeys}>
          <div className="min-h-0 flex-1 overflow-y-auto px-3">
            <ul className="space-y-0.5">{layout.primary.map((p) => <li key={p.id}>{item(p)}</li>)}</ul>
            <NavGroup part={layout.more} open={moreOpen} onToggle={() => setMoreOpen((o) => !o)} renderItem={item} />
            <NavGroup part={layout.advanced} open={advOpen} onToggle={() => setAdvOpen((o) => !o)} renderItem={item} />
          </div>
          <ul className="space-y-0.5 border-t border-[var(--line)] p-3" aria-label="Settings">{layout.bottom.map((p) => <li key={p.id}>{item(p)}</li>)}</ul>
        </nav>
      </aside>

      <div className="safe-t safe-r flex min-w-0 flex-1 flex-col">
        <WindowBar onMenu={() => setMenu((m) => !m)} menuOpen={drawerOpen} />
        <HealthBanner className="max-w-col px-8 pb-3" />
        <div className="max-w-prose-card px-8 empty:hidden"><AlarmCard /></div>
        {showBar && <ApprovalBar confirmations={decisions} deviceRequests={deviceRequests} />}
        <PlaceTabs place={current} view={view} />
        <main className="min-h-0 flex-1 overflow-y-auto" {...(current.tabs?.length > 1 ? { role: 'tabpanel', 'aria-labelledby': `place-tab-${view}` } : {})}>
          <View />
        </main>
        <div className="safe-b shrink-0 border-t border-[var(--line)] bg-ink-1" data-testid="composer">
          <div className="max-w-col space-y-3 px-8 py-3 max-md:px-3" data-testid="composer-column">
            {showCards && (
              <div className={`${confirmations.some((c) => c.preview || (c.tool && c.command?.includes('{'))) ? 'max-h-[50dvh]' : 'max-h-[44dvh]'} space-y-2 overflow-y-auto`} aria-label="Needs your attention">
                <ApprovalStack confirmations={confirmations} />
                {deviceRequests.map((r) => (
                  <div key={r.user_code} className="max-w-prose-card">
                    <DeviceRequestCard r={r} />
                  </div>
                ))}
              </div>
            )}
            {panelOn && <LatestExchange model={exchange} compactDock={showCards} />}
            {bar}
          </div>
        </div>
        <UndoToast />
      </div>
    </div>
  )
}
