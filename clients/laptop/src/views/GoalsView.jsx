import { useCallback, useEffect, useState } from 'react'
import { api } from '../lib/rest'
import { useStore } from '../lib/store'
import { plainText } from '../lib/autonomy'
import {
  GOAL_PATCH, adminFromProbe, budgetRows, canWrite, goalAcceptNeedsTyping, goalActions, goalCanAccept, goalGroups, goalStatusText, goalToken,
  goalTone, undoOpen, writeError,
} from '../lib/refresh'
import { BTN, BTN_PILL, Chip, OutsideChip, Col, Empty, ErrorNote, Loading, Meter, pillToggle, ViewHeader, RestNote } from './parts'
import { Fenced, TypedConfirm, ViewOnlyNote, useFetch } from './autonomyParts'
import ApprovalsSection from './ApprovalsSection'
import DigestCard from './DigestCard'
import QuarantineSection from './QuarantineSection'
import AutomationsSection from './AutomationsSection'
import WatchesSection from './WatchesSection'

const TABS = [['goals', 'Goals'], ['approvals', 'Approvals'], ['digest', 'Digest'], ['memory', 'Memory review'], ['automations', 'Automations'], ['watches', 'Watches']]

// Command Center -> Goals: everything IRIS does on its own, in one place. The server is the only enforcement point;
// `admin` here just decides which controls to show (learned from an admin-only read and from any refused write).
export default function GoalsView() {
  const [tab, setTab] = useState('goals')
  const [admin, setAdmin] = useState(null) // true | false | null (unknown)
  const approvals = useStore((s) => s.approvals)
  const quarantine = useStore((s) => s.quarantine)
  const autoRev = useStore((s) => s.autonomy.rev)

  useEffect(() => {
    let live = true
    api('/api/approvals?status=pending&limit=1').then((r) => { if (live) setAdmin((a) => adminFromProbe(r) ?? a) })
    return () => { live = false }
  }, [autoRev])
  const denied = useCallback((res) => { if (res?.status === 403 || res?.status === 401) setAdmin(false) }, [])
  const writable = canWrite(admin)

  const counts = { approvals: approvals.length, memory: quarantine.length }
  const onKey = (e) => {
    const step = { ArrowRight: 1, ArrowLeft: -1 }[e.key]
    if (!step) return
    e.preventDefault()
    const i = TABS.findIndex((t) => t[0] === tab)
    const next = TABS[(i + step + TABS.length) % TABS.length][0]
    setTab(next)
    requestAnimationFrame(() => document.getElementById(`gtab-${next}`)?.focus())
  }

  return (
    <div className="h-full overflow-y-auto pb-10">
      <ViewHeader title="Goals" note="What IRIS is working on, what it needs from you, and what it did while you were away." />
      <Col>
        {admin === false && <ViewOnlyNote />}
        <div role="tablist" aria-label="Goals sections" data-scroll-x onKeyDown={onKey} className="-mx-1 mt-3 flex gap-1 overflow-x-auto px-1 pb-1">
          {TABS.map(([id, label]) => (
            <button
              key={id}
              id={`gtab-${id}`}
              role="tab"
              aria-selected={tab === id}
              aria-controls="gpanel"
              tabIndex={tab === id ? 0 : -1}
              onClick={() => setTab(id)}
              className={pillToggle(tab === id)}
            >
              {label}
              {counts[id] > 0 && <span className="tnum ml-1.5 rounded-full bg-st-acting/15 px-1.5 text-micro text-st-acting" aria-label={`${counts[id]} waiting`}>{counts[id] > 99 ? '99+' : counts[id]}</span>}
            </button>
          ))}
        </div>
        <div id="gpanel" role="tabpanel" aria-labelledby={`gtab-${tab}`} className="mt-4">
          {tab === 'goals' && <GoalsList writable={writable} onDenied={denied} />}
          {tab === 'approvals' && <ApprovalsSection writable={writable} onDenied={denied} />}
          {tab === 'digest' && <DigestCard writable={writable} onDenied={denied} />}
          {tab === 'memory' && <QuarantineSection writable={writable} onDenied={denied} />}
          {tab === 'automations' && <AutomationsSection writable={writable} onDenied={denied} />}
          {tab === 'watches' && <WatchesSection writable={writable} onDenied={denied} />}
        </div>
      </Col>
    </div>
  )
}

function GoalsList({ writable, onDenied }) {
  const rev = useStore((s) => s.goals)
  const [res, reload] = useFetch('/api/goals', rev)
  const [open, setOpen] = useState(null)
  const [err, setErr] = useState('')
  const [busy, setBusy] = useState('')
  const [accept, setAccept] = useState(null)
  const [whyOff, setWhyOff] = useState(false)

  const patch = async (g, action) => {
    setBusy(g.id)
    setErr('')
    const r = await api(`/api/goals/${encodeURIComponent(g.id)}`, { method: 'PATCH', body: { status: GOAL_PATCH[action] } })
    setBusy('')
    if (!r.ok) { onDenied(r); setErr(writeError(r)); if (r.status === 409) reload(); return }
    setAccept(null)
    reload()
  }

  if (!res) return <Loading />
  if (!res.ok) return <RestNote res={res} what="Goals" />
  const { open: live, closed } = goalGroups(res.data?.goals)
  if (!live.length && !closed.length) {
    return <Empty title="No goals yet" body="Ask IRIS to keep working on something, for example: keep an eye on my build and tell me when it passes. It will show up here with its budget and what it has done." />
  }
  const row = (g) => (
    <GoalRow key={g.id} g={g} writable={writable} busy={busy === g.id} open={open === g.id} onToggle={() => setOpen(open === g.id ? null : g.id)}
      onAction={(a) => (a === 'accept' && goalAcceptNeedsTyping(g) ? setAccept(g.id) : patch(g, a))} accepting={accept === g.id}
      onAccept={() => patch(g, 'accept')} onCancelAccept={() => setAccept(null)} whyOff={whyOff} onWhyMissing={() => setWhyOff(true)} />
  )
  return (
    <div>
      <div aria-live="polite">{err && <ErrorNote className="mb-3">{err}</ErrorNote>}</div>
      <ul aria-label="Open goals" className="space-y-3">{live.map(row)}</ul>
      {live.length === 0 && <p className="text-small text-tx-3">Nothing in progress.</p>}
      {closed.length > 0 && (
        <>
          <h3 className="mb-2 mt-8 text-lead text-tx-2">Finished <span className="tnum text-tx-3">({closed.length})</span></h3>
          <ul aria-label="Finished goals" className="space-y-3">{closed.slice(0, 30).map(row)}</ul>
          {closed.length > 30 && <p className="mt-2 text-small text-tx-3">Showing the 30 most recent of {closed.length}.</p>}
        </>
      )}
    </div>
  )
}

const ACTION_LABEL = { accept: 'Accept', pause: 'Pause', resume: 'Resume', cancel: 'Cancel goal' }

function GoalRow({ g, writable, busy, open, onToggle, onAction, accepting, onAccept, onCancelAccept, whyOff, onWhyMissing }) {
  const rows = budgetRows(g)
  const acts = goalActions(g)
  const tainted = !!g.taint && g.taint !== 'none'
  return (
    <li className="rounded-card border border-[var(--line)] bg-ink-1 p-4" data-goal={g.id}>
      <div className="flex flex-wrap items-start gap-x-3 gap-y-2">
        <div className="min-w-0 flex-1 basis-56">
          <h3 dir="auto" className="text-body font-medium text-tx [overflow-wrap:anywhere]">{plainText(g.title, 200) || '(untitled goal)'}</h3>
          <p className="mt-1 flex flex-wrap items-center gap-1.5 text-micro text-tx-3">
            <Chip tone={goalTone(g)}>{goalStatusText(g)}</Chip>
            {tainted && <OutsideChip />}
            {g.origin && g.origin !== 'user' && <Chip>{g.origin === 'trigger' ? 'from a rule' : 'proposed by IRIS'}</Chip>}
          </p>
          {g.progress && <p dir="auto" className="mt-1.5 text-small text-tx-2 [overflow-wrap:anywhere]">{plainText(g.progress, 200)}</p>}
        </div>
        <div className="flex flex-wrap items-center gap-2">
          {writable && acts.map((a) => (
            <button key={a} disabled={busy} onClick={() => onAction(a)} className={a === 'accept' ? BTN_PILL : BTN} aria-label={`${ACTION_LABEL[a]}: ${plainText(g.title, 60)}`}>{ACTION_LABEL[a]}</button>
          ))}
          <button onClick={onToggle} aria-expanded={open} className={BTN}>{open ? 'Hide details' : 'Details'}</button>
        </div>
      </div>
      {accepting && (
        <TypedConfirm token={goalToken(g)} prompt="This goal did not come from you directly. To let it start, type" verb="Accept goal" busy={busy}
          ok={(t) => goalCanAccept(g, t)} onConfirm={onAccept} onCancel={onCancelAccept} />
      )}
      {rows.length > 0 && (
        <ul className="mt-3 grid gap-x-6 gap-y-2 sm:grid-cols-2" aria-label="Budgets used">
          {rows.map((r) => (
            <li key={r.key}>
              <p className="flex justify-between gap-2 text-micro text-tx-3"><span>{r.label}</span><span className={`tnum ${r.over ? 'text-st-fail' : ''}`}>{r.used} / {r.max}</span></p>
              <Meter value={r.used} max={r.max} />
            </li>
          ))}
        </ul>
      )}
      {open && <GoalDetail g={g} whyOff={whyOff} onWhyMissing={onWhyMissing} writable={writable} />}
    </li>
  )
}

function GoalDetail({ g, whyOff, onWhyMissing, writable }) {
  const [res] = useFetch(`/api/goals/${encodeURIComponent(g.id)}`)
  const [why, setWhy] = useState('')
  const [msg, setMsg] = useState('')
  const askWhy = async () => {
    const r = await api(`/api/explain?ref=${encodeURIComponent(`goal:${g.id}`)}`)
    if (r.missing) { onWhyMissing(); return }
    setWhy(r.ok ? plainText(r.data?.text || 'No explanation was recorded.', 600) : r.error || 'Could not explain that.')
  }
  const undo = async () => {
    const r = await api('/api/undo', { method: 'POST', body: { journal_id: g.undo.journal_id } })
    setMsg(r.ok ? plainText(r.data?.text || 'Undone.', 200) : r.missing ? 'This hub cannot undo from here yet.' : writeError(r))
  }
  const notes = Array.isArray(res?.data?.notes) ? res.data.notes : []
  const runs = Array.isArray(res?.data?.runs) ? res.data.runs : []
  return (
    <div className="mt-4 border-t border-[var(--line)] pt-3">
      <div className="flex flex-wrap gap-2">
        {!whyOff && <button onClick={askWhy} className={BTN}>Why did you do that?</button>}
        {writable && undoOpen(g.undo) && <button onClick={undo} className={BTN}>Undo last action</button>}
      </div>
      <div aria-live="polite">
        {why && <p className="mt-2 text-small text-tx-2" dir="auto" data-testid="why-text">{why}</p>}
        {msg && <p className="mt-2 text-small text-tx-2">{msg}</p>}
      </div>
      {!res ? <p className="mt-3 text-small text-tx-3">Loading evidence...</p> : !res.ok ? <ErrorNote className="mt-3">{res.error || 'Could not load details.'}</ErrorNote> : (
        <>
          {g.spec && <><h4 className="mt-3 text-small text-tx-3">What you asked for</h4><Fenced text={g.spec} max={1200} label="Goal text" className="mt-1" /></>}
          <h4 className="mt-3 text-small text-tx-3">Evidence and notes</h4>
          {notes.length === 0 ? <p className="mt-1 text-small text-tx-3">Nothing recorded yet.</p> : (
            <ul className="mt-1 space-y-1.5" aria-label="Goal notes">
              {notes.slice(-20).map((n, i) => (
                <li key={n.id ?? i}><p className="text-micro text-tx-3">{plainText(n.kind, 20)} · {String(n.ts || n.created_at || '').replace('T', ' ').slice(0, 16)}</p><Fenced text={n.text} max={500} label="Goal note" /></li>
              ))}
            </ul>
          )}
          {runs.length > 0 && <p className="mt-3 text-micro text-tx-3 tnum">{runs.length} run{runs.length === 1 ? '' : 's'} so far.</p>}
        </>
      )}
    </div>
  )
}
