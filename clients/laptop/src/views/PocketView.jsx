import { useCallback, useEffect, useRef, useState } from 'react'
import { api } from '../lib/rest'
import { actions, useStore } from '../lib/store'
import { approvalCanSubmit, approvalView, writeError } from '../lib/refresh'
import { sections, visible } from '../lib/today'
import { sanitizeText } from '../lib/util'
import { useApi } from '../lib/useApi'
import { HOLD_MS, TAB_LABEL, POCKET_TABS, doneItems, holdState, needsCount, needsHold, phoneCanApprove } from '../lib/pocket'
import ConfirmCard from '../components/ConfirmCard'
import { BTN, BTN_SOLID, Chip, Empty, ErrorNote, FIELD, Loading, RestNote } from './parts'
import { ApprovalDetails, TypedConfirm, useFetch } from './autonomyParts'

// Pocket mode (R6 P07b): the phone layout. Opens on "Needs you". Four tabs: Needs you / Done / Today / Ask.
// The hub decides what this device may do (scopes, single-use args hashes); this view only adds thumb-safety:
// always-confirm approvals are a 1 s hold, and home-security approvals are not offered from a phone (D4).

// Press and keep holding for HOLD_MS. Release early, move off, or Escape cancels. Keyboard: hold Space or Enter.
export function HoldButton({ label, onConfirm, disabled, now = () => Date.now() }) {
  const [pressedAt, setPressedAt] = useState(null)
  const [tick, setTick] = useState(0)
  const fired = useRef(false)
  const stop = useCallback(() => { setPressedAt(null); fired.current = false }, [])
  useEffect(() => {
    if (pressedAt == null) return undefined
    const id = setInterval(() => {
      const st = holdState({ pressedAt, now: now(), fired: fired.current })
      setTick(st.progress)
      if (st.fire) { fired.current = true; setPressedAt(null); onConfirm() }
    }, 40)
    return () => clearInterval(id)
  }, [pressedAt, onConfirm, now])
  const start = () => { if (!disabled && pressedAt == null) { fired.current = false; setTick(0); setPressedAt(now()) } }
  return (
    <button
      type="button" disabled={disabled} data-testid="hold-approve" data-hold-ms={HOLD_MS}
      className={`${BTN_SOLID} relative min-h-11 touch-none select-none overflow-hidden`}
      aria-label={`${label}: press and hold for one second`}
      onPointerDown={start} onPointerUp={stop} onPointerLeave={stop} onPointerCancel={stop}
      onKeyDown={(e) => { if ((e.key === ' ' || e.key === 'Enter') && !e.repeat) { e.preventDefault(); start() } else if (e.key === 'Escape') stop() }}
      onKeyUp={(e) => { if (e.key === ' ' || e.key === 'Enter') stop() }}
      onContextMenu={(e) => e.preventDefault()}
    >
      <span aria-hidden className="absolute inset-y-0 left-0 bg-st-acting/30" style={{ width: `${Math.round((pressedAt == null ? 0 : tick) * 100)}%` }} />
      <span className="relative">{pressedAt == null ? `Hold to ${label.toLowerCase()}` : 'Keep holding...'}</span>
    </button>
  )
}

function ApprovalCard({ a, busy, typing, setTyping, decide }) {
  const v = approvalView(a)
  const offered = phoneCanApprove(a)
  return (
    <li data-approval={v.id} className={`rounded-card border p-4 ${v.ac || v.tainted ? 'border-st-acting/40 bg-st-acting/[0.04]' : 'border-[var(--line)] bg-ink-1'}`}>
      <div className="flex flex-wrap items-center gap-1.5">
        <span className="text-body font-medium text-tx [overflow-wrap:anywhere]">{v.title}</span>
        {v.ac && <Chip tone="fail">always asks</Chip>}
        {v.tainted && <Chip tone="warn">untrusted source</Chip>}
      </div>
      {v.summary && <p dir="auto" className="mt-2 text-small text-tx-2 [overflow-wrap:anywhere]">{v.summary}</p>}
      <ApprovalDetails v={v} />
      {!offered ? (
        <p data-testid="no-phone-approve" className="mt-3 text-small text-tx-2">Home security needs you at the desk. It cannot be approved from a phone.</p>
      ) : (
        <>
          <div className="mt-3 flex flex-wrap gap-2">
            {v.needsTyping ? (
              <button disabled={!!busy} onClick={() => setTyping(v.id)} className={`${BTN_SOLID} min-h-11`}>Review and approve</button>
            ) : needsHold(a) ? (
              <HoldButton label="Approve" disabled={!!busy} onConfirm={() => decide(a, true)} />
            ) : (
              <button disabled={!!busy} onClick={() => decide(a, true)} className={`${BTN_SOLID} min-h-11`} aria-label={`Approve: ${v.title}`}>Approve</button>
            )}
            <button disabled={!!busy} onClick={() => decide(a, false)} className={`${BTN} min-h-11`} aria-label={`Deny: ${v.title}`}>Deny</button>
          </div>
          {typing === v.id && v.needsTyping && (
            <TypedConfirm token={v.token || '(no hash: cannot approve)'} prompt="This came from outside content. To approve exactly this action, type" verb="Approve this action" busy={!!busy}
              ok={(t) => approvalCanSubmit(a, t)} onConfirm={() => decide(a, true)} onCancel={() => setTyping(null)} />
          )}
        </>
      )}
    </li>
  )
}

function NeedsTab() {
  const confirmations = useStore((s) => s.confirmations)
  const rev = useStore((s) => s.approvals)
  const [res, reload] = useFetch('/api/approvals?status=pending', rev)
  const [err, setErr] = useState('')
  const [busy, setBusy] = useState('')
  const [typing, setTyping] = useState(null)
  const decide = async (a, approve) => {
    setBusy(a.id)
    setErr('')
    const r = await api(`/api/approvals/${encodeURIComponent(a.id)}/decide`, { method: 'POST', body: { approve } })
    setBusy('')
    if (!r.ok) { setErr(writeError(r)); if ([404, 409, 410].includes(r.status)) reload(); return }
    setTyping(null)
    reload()
  }
  const list = res?.ok && Array.isArray(res.data?.approvals) ? res.data.approvals.slice(0, 50) : []
  if (!res && !confirmations.length) return <Loading />
  const denied = res && (res.status === 401 || res.status === 403)
  if (!confirmations.length && !list.length) {
    return denied
      ? <Empty title="Approvals are for admin devices" body="This phone can ask and read, but not approve." />
      : res && !res.ok ? <RestNote res={res} what="Approvals" /> : <Empty title="Nothing needs you" body="When IRIS needs a yes from you, it shows up here." />
  }
  return (
    <div className="space-y-3">
      <div aria-live="polite">{err && <ErrorNote>{err}</ErrorNote>}</div>
      {confirmations.map((c) => <ConfirmCard key={c.requestId} c={c} compact />)}
      <ul aria-label="Pending approvals" className="space-y-3">
        {list.map((a) => <ApprovalCard key={a.id} a={a} busy={busy} typing={typing} setTyping={setTyping} decide={decide} />)}
      </ul>
    </div>
  )
}

function DoneTab() {
  const tasks = useStore((s) => s.tasks)
  const items = doneItems(tasks)
  if (!items.length) return <Empty title="Nothing finished yet" body="Finished tasks and what they did show up here." />
  return (
    <ul aria-label="Finished tasks" className="space-y-2">
      {items.map((t) => (
        <li key={t.id} className="rounded-card border border-[var(--line)] bg-ink-1 p-3">
          <div className="flex items-center gap-2"><Chip tone={t.ok ? 'plain' : 'fail'}>{t.ok ? 'done' : 'failed'}</Chip><span className="min-w-0 text-body text-tx [overflow-wrap:anywhere]">{t.title}</span></div>
          {t.summary && <p dir="auto" className="mt-1 text-small text-tx-3 [overflow-wrap:anywhere]">{t.summary}</p>}
        </li>
      ))}
    </ul>
  )
}

function TodayTab() {
  const res = useApi('/api/today', { poll: 60000 })
  if (res.loading && !res.data) return <Loading />
  if (res.missing || res.error) return <RestNote res={res} what="Today" />
  const shown = sections(res.data).filter(visible)
  if (!shown.length) return <Empty title="Nothing on for today" body="No events, deadlines or alarms." />
  return (
    <div>
      {shown.map((s) => (
        <section key={s.id} className="border-t border-[var(--line)] py-3" data-testid={`today-${s.id}`}>
          <h3 className="mb-1.5 text-small uppercase tracking-wide text-tx-3">{s.title}</h3>
          <ul className="space-y-1.5">
            {s.rows.map((r) => (
              <li key={r.key} className="flex items-baseline gap-3 text-body">
                <span className="min-w-0 flex-1 text-tx [overflow-wrap:anywhere]">{sanitizeText(r.primary) || 'Untitled'}</span>
                {r.secondary && <span className="shrink-0 text-small text-tx-3 tnum">{sanitizeText(r.secondary)}</span>}
              </li>
            ))}
          </ul>
        </section>
      ))}
    </div>
  )
}

function AskTab() {
  const [text, setText] = useState('')
  const sending = useStore((s) => s.sending)
  const reply = useStore((s) => s.replyText)
  const replyError = useStore((s) => s.replyError)
  const submit = (e) => {
    e.preventDefault()
    const t = text.trim()
    if (t && actions.sendMessage(t) !== false) setText('')
  }
  return (
    <div>
      <form onSubmit={submit} className="flex gap-2">
        <input value={text} onChange={(e) => setText(e.target.value)} maxLength={4000} enterKeyHint="send" autoComplete="off" aria-label="Ask IRIS" placeholder="Ask IRIS" className={`${FIELD} min-h-11 text-[16px]`} />
        <button type="submit" disabled={!text.trim() || sending} className={`${BTN_SOLID} min-h-11`}>Send</button>
      </form>
      <div aria-live="polite" className="mt-4">
        {sending && !reply && <p className="text-small text-tx-3">Thinking...</p>}
        {reply && <p dir="auto" className={`whitespace-pre-wrap text-body [overflow-wrap:anywhere] ${replyError ? 'text-st-fail' : 'text-tx'}`}>{sanitizeText(reply)}</p>}
      </div>
    </div>
  )
}

const TABS = { needs: NeedsTab, done: DoneTab, today: TodayTab, ask: AskTab }

export default function PocketView({ initialTab = 'needs' }) {
  const [tab, setTab] = useState(POCKET_TABS.includes(initialTab) ? initialTab : 'needs')
  const confirmations = useStore((s) => s.confirmations.length)
  const approvals = useStore((s) => s.approvals)
  const connected = useStore((s) => s.connected)
  const Body = TABS[tab]
  const badge = needsCount({ confirmations })
  return (
    <div data-testid="pocket" className="flex h-dvh flex-col bg-ink-0 text-tx" style={{ paddingTop: 'env(safe-area-inset-top)' }}>
      {!connected && <p role="status" className="bg-st-attention/10 px-4 py-1.5 text-small text-st-attention">Not connected to your hub</p>}
      <main className="min-h-0 flex-1 overflow-y-auto px-4 py-4" aria-live="off" data-rev={approvals}><Body /></main>
      <nav aria-label="Pocket" className="grid grid-cols-4 border-t border-[var(--line)] bg-ink-1" style={{ paddingBottom: 'env(safe-area-inset-bottom)' }}>
        {POCKET_TABS.map((t) => (
          <button key={t} type="button" onClick={() => setTab(t)} aria-current={tab === t ? 'page' : undefined} data-tab={t}
            className={`min-h-14 text-small ${tab === t ? 'text-tx' : 'text-tx-3'}`}>
            {TAB_LABEL[t]}{t === 'needs' && badge > 0 ? ` (${badge})` : ''}
          </button>
        ))}
      </nav>
    </div>
  )
}
