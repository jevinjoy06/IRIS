import { useEffect, useMemo, useRef, useState } from 'react'
import { actions } from '../lib/store'
import { sanitizeForDisplay } from '../lib/util'
import { showText } from '../lib/preview'
import { CardHead, Sentence } from './ApprovalParts'
import {
  COVERAGE, SHAPE, TTL_LABEL, TTL_OPTIONS, RUN_STATE_TEXT, amberCalls, approveLabel, canApprovePlan, closedLine, countdown, diffKeys,
  isLive, planFingerprint, rowNotes, summaryChips, tickedPlanIds, toggled,
} from '../lib/plan'

// One approval for a whole plan (r7 5.4). The sentence is the hub's goal; coverage is shown as a shape plus words
// (ring: just looks, dot: runs when you approve, square: asks again when it gets there), never colour alone. Every call
// is listed in full (Exact details has the arguments), numbered by step. Only rows with a tick box can be approved;
// "asks" rows still show their normal card when they run. Approve stays off until every amber (changes files) row has
// been scrolled into view, it arms 700 ms after the card (or its content) appears, and Enter never approves. There is
// no Y shortcut on a plan card and voice cannot answer it. All model text goes through showText (odd characters shown).
const CHIP = {
  undo: 'border-st-ok/35 text-st-ok',
  ask: 'border-[var(--line-strong)] text-tx-2',
}

export function Shape({ kind, className = '' }) {
  const a = { className: `h-3.5 w-3.5 shrink-0 ${className}`, viewBox: '0 0 14 14', 'aria-hidden': true, 'data-shape': kind }
  if (kind === 'dot') return <svg {...a}><circle cx="7" cy="7" r="6" fill="rgb(var(--accent-rgb))" /></svg>
  if (kind === 'square') return <svg {...a}><rect x="1.5" y="1.5" width="11" height="11" rx="2" fill="none" stroke="rgb(var(--attn))" strokeWidth="1.5" /></svg>
  return <svg {...a}><circle cx="7" cy="7" r="5.5" fill="none" stroke="currentColor" strokeWidth="1.5" /></svg>
}

function CallRow({ call, n, on, onToggle, onSeen, state, note }) {
  const ref = useRef(null)
  const cov = COVERAGE[call.coverage]
  useEffect(() => {
    if (call.coverage !== 'approved_ac' || !ref.current) return undefined
    if (typeof IntersectionObserver === 'undefined') {
      onSeen(call.id)
      return undefined
    }
    const io = new IntersectionObserver((es) => es.some((e) => e.isIntersecting) && (onSeen(call.id), io.disconnect()))
    io.observe(ref.current)
    return () => io.disconnect()
  }, [call.id, call.coverage, onSeen])
  const summary = showText(call.summary).text
  const { sub, chip } = rowNotes(call)
  return (
    <li ref={ref} data-testid="plan-call" data-coverage={call.coverage} className={`grid grid-cols-[1.5rem_1.25rem_minmax(0,1fr)] items-start gap-x-2 rounded-ctl px-2 py-1.5 ${on || !cov.box ? '' : 'opacity-60'}`}>
      <span className="pt-0.5 text-right text-small text-tx-3 tnum" aria-hidden="true">{n ?? ''}</span>
      {cov.box ? (
        <input type="checkbox" checked={on} onChange={onToggle} disabled={!!state} className="mt-1 h-4 w-4 shrink-0 accent-current [@media(pointer:coarse)]:h-5 [@media(pointer:coarse)]:w-5" aria-label={`Include: ${summary}`} />
      ) : (
        <span className="mt-1 text-tx-3" title={cov.label}><Shape kind={SHAPE[call.coverage]} /><span className="sr-only">{cov.label}</span></span>
      )}
      <div className="min-w-0">
        <div className="flex flex-wrap items-start justify-between gap-x-3 gap-y-1">
          <p className="min-w-0 flex-1 text-body text-tx [overflow-wrap:anywhere]" dir="auto">{summary}</p>
          {state ? (
            <span data-testid="plan-state" className="shrink-0 rounded-full border border-[var(--line-strong)] px-2 py-0.5 text-micro text-tx-2">{RUN_STATE_TEXT[state] || sanitizeForDisplay(state)}</span>
          ) : chip && (
            <span className={`inline-flex shrink-0 items-center rounded-full border px-2 py-0.5 text-micro ${CHIP[chip.level]}`}>{chip.label}</span>
          )}
        </div>
        <p className="mt-0.5 text-micro text-tx-3">{sub}</p>
        <details className="mt-0.5">
          <summary className="cursor-pointer text-micro text-tx-3 hover:text-tx-2 [@media(pointer:coarse)]:py-2">Exact details</summary>
          <pre className="mt-1 max-h-48 overflow-auto whitespace-pre-wrap rounded-ctl bg-ink-0/70 px-3 py-2 font-mono text-micro text-tx [overflow-wrap:anywhere]">{showText(call.detail, { multiline: true }).text}</pre>
        </details>
      </div>
    </li>
  )
}

// "Not in the plan you approved": the plan's closest call and the call being asked now, side by side, with the fields
// that differ marked by words (not colour alone). Exported for ConfirmCard (the normal card raised off-plan).
export function PlanDeviation({ off, c }) {
  let asked = null // only a JSON command can be compared key by key; a text summary is shown as is below
  try {
    const parsed = JSON.parse(c.command)
    asked = parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : null
  } catch {
    asked = null
  }
  const near = off.nearest
  const keys = near && asked ? diffKeys(near.args, asked) : []
  const val = (v) => showText(typeof v === 'string' ? v : JSON.stringify(v ?? ''), { multiline: true }).text
  const toolDiffers = !!near && !!c.tool && near.tool !== c.tool // the nearest plan call is a different tool: say so, in words
  const MAX_KEYS = 12
  const side = (title, tool, args) => {
    const all = Object.keys(args || {})
    const shown = [...all.filter((k) => keys.includes(k)), ...all.filter((k) => !keys.includes(k))].slice(0, MAX_KEYS) // differing fields first, so a long arg list cannot push them out of view
    return (
    <div className="min-w-0 rounded-ctl border border-[var(--line)] bg-ink-0/50 p-2">
      <p className="text-micro text-tx-3">{title}</p>
      {tool && <p className="font-mono text-micro text-tx-2 [overflow-wrap:anywhere]">{sanitizeForDisplay(tool)}{toolDiffers && <span className="ml-1 text-st-acting"> (different tool)</span>}</p>}
      <dl className="mt-1 space-y-0.5">
        {shown.map((k) => (
          <div key={k} className={`text-micro [overflow-wrap:anywhere] ${keys.includes(k) ? 'rounded bg-st-acting/15 px-1 font-medium text-tx' : 'text-tx-2'}`}>
            <dt className="inline text-tx-3">{sanitizeForDisplay(k)}: </dt>
            <dd className="inline font-mono">{val(args[k])}</dd>
            {keys.includes(k) && <span className="ml-1 text-st-acting"> (differs)</span>}
          </div>
        ))}
      </dl>
      {all.length > shown.length && <p className="mt-1 text-micro text-tx-3">{all.length - shown.length} more not shown. See Exact details.</p>}
    </div>
    )
  }
  return (
    <div data-testid="plan-deviation" className="mt-2 rounded-ctl border border-st-acting/40 bg-st-acting/10 px-3 py-2 text-small">
      <p className="font-medium text-st-acting">{off.header === 'Not in plan order' ? 'Not in the order you approved' : 'Not in the plan you approved'}{off.suspended ? ' (plan paused)' : ''}</p>
      {off.reason && <p className="text-micro text-tx-3">{sanitizeForDisplay(off.reason)}</p>}
      {toolDiffers && <p className="mt-1 text-micro text-tx-2">Closest plan call is a different tool: {sanitizeForDisplay(near.tool)}</p>}
      {near && keys.length > 0 && <p className="mt-1 text-micro text-tx-2">Closest plan call differs in: {keys.map((k) => sanitizeForDisplay(k)).join(', ')}</p>}
      {near && asked && (
        <div className="mt-2 grid gap-2 sm:grid-cols-2">
          {side('In your plan', near.tool, near.args)}
          {side('Asking now', c.tool, asked)}
        </div>
      )}
    </div>
  )
}

export default function PlanCard({ c, plan, compact = false, armKey }) {
  const [off, setOff] = useState(() => new Set())
  const [seen, setSeen] = useState(() => new Set())
  const [ttl, setTtl] = useState(plan.defaultTtl)
  const [now, setNow] = useState(() => Date.now())
  const ref = useRef(null)
  const armedAt = useRef(Date.now() + 700)
  const run = c.run || null
  const running = !!c.running
  useEffect(() => {
    if (!running) return undefined
    const t = setInterval(() => setNow(Date.now()), 1000)
    return () => clearInterval(t)
  }, [running])
  useEffect(() => {
    const a = document.activeElement
    if (a?.closest?.('[role="alertdialog"]')) return // never pull focus off another approval card
    if (!a || a === document.body || !/^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName)) ref.current?.focus({ preventScroll: true })
  }, [])
  // A card swapped under the same request id (different plan, goal, steps or device) is a new prompt: re-arm, and drop
  // ticks and "seen" marks that belonged to the old content. What was approved must be what was shown.
  const sig = useMemo(() => planFingerprint(c, plan), [c, plan])
  const first = useRef(sig)
  useEffect(() => {
    if (first.current === sig) return
    first.current = sig
    armedAt.current = Date.now() + 700
    setOff(new Set())
    setSeen(new Set())
    setTtl(plan.defaultTtl)
  }, [sig, plan.defaultTtl])
  // The queue around this card changed (a card arrived above, one above was answered and this one slid up): whatever was
  // under the pointer a moment ago is not what is there now, so Approve waits again.
  useEffect(() => {
    armedAt.current = Date.now() + 700
  }, [armKey])
  const markSeen = (id) => setSeen((s) => (s.has(id) ? s : new Set(s).add(id)))
  const ids = tickedPlanIds(plan, off)
  const can = !running && canApprovePlan(plan, off, seen)
  const deny = () => actions.respondToConfirmation(c.requestId, false)
  const stepwise = () => actions.answerPlan(c.requestId, plan, 'stepwise', {})
  const approve = () => can && Date.now() >= armedAt.current && actions.answerPlan(c.requestId, plan, 'approve', { rows: ids, ttl })
  const goal = showText(plan.goal).text
  const chips = summaryChips(plan, off)

  if (running && !isLive(run)) {
    return (
      <section data-testid="plan-closed" className="flex w-full flex-wrap items-center gap-2 rounded-card border border-[var(--line)] bg-ink-0/50 px-3 py-2 text-small text-tx-3">
        <span className="min-w-0 flex-1">{closedLine(run)}</span>
        <button onClick={() => actions.dismissPlan(c.requestId)} className="press rounded-full border border-[var(--line-strong)] px-3 py-1 text-micro text-tx-2 [@media(pointer:coarse)]:min-h-11">View later</button>
      </section>
    )
  }

  return (
    <section
      ref={ref}
      role="alertdialog"
      aria-label="Plan approval"
      tabIndex={-1}
      data-testid="plan-card"
      onKeyDown={(e) => {
        if (running || e.metaKey || e.ctrlKey || e.altKey) return
        if (e.target instanceof HTMLElement && /^(INPUT|SUMMARY|PRE)$/.test(e.target.tagName)) {
          if (e.key.toLowerCase() === 'escape') deny()
          return // typing in a tick box or reading details never approves; Enter never approves
        }
        if (e.repeat) return // a held key never answers a card
        if (e.key.toLowerCase() === 'escape' || e.key.toLowerCase() === 'n') {
          e.preventDefault()
          deny()
        }
      }}
      className={`rise w-full rounded-card border border-st-acting/35 bg-ink-2 ${compact ? 'p-3' : 'p-4 shadow-raise'}`}
    >
      <div className="flex flex-wrap items-center gap-x-2">
        <div className="min-w-0 flex-1"><CardHead c={c} line="A plan to approve" /></div>
        {running && c.expiresAt && <span className="text-micro text-tx-3" data-testid="plan-countdown">expires in {countdown(c.expiresAt, now)}</span>}
      </div>
      <Sentence compact={compact}><span data-testid="plan-goal" dir="auto">{goal}</span></Sentence>
      <ul className="mt-2.5 flex flex-wrap gap-x-4 gap-y-1" aria-label="What the plan does" data-testid="plan-summary">
        {chips.map((x) => (
          <li key={x.shape} data-shape={x.shape} className="inline-flex items-center gap-1.5 text-small text-tx-2"><Shape kind={x.shape} className={x.shape === 'ring' ? 'text-tx-3' : ''} />{x.text}</li>
        ))}
      </ul>
      {plan.taint === 'low' && <p data-testid="untrusted-note" className="mt-2 rounded-ctl border border-st-acting/30 bg-st-acting/10 px-2.5 py-1.5 text-small text-st-acting">IRIS drafted this after reading web or file content. Check each step.</p>}
      {plan.truncated && <p className="mt-2 rounded-ctl border border-st-fail/40 px-2.5 py-1.5 text-small text-st-fail">Only the first steps are shown, so this cannot be approved. Deny it and ask for a smaller plan.</p>}
      <ol className={`mt-3 space-y-1 overflow-y-auto overscroll-contain ${compact ? 'max-h-[34dvh]' : 'max-h-[46dvh]'}`} aria-label="Plan steps" tabIndex={0}>
        {plan.steps.map((s) => (
          <li key={s.step} data-testid="plan-step">
            <ul>
              {s.calls.map((call, i) => (
                <CallRow
                  key={call.id}
                  call={call}
                  n={i === 0 ? s.step : null}
                  on={!off.has(call.id)}
                  onToggle={() => setOff((o) => toggled(o, call.id))}
                  onSeen={markSeen}
                  state={running ? run?.states?.[call.id] || (COVERAGE[call.coverage].box && !c.ticked?.includes(call.id) ? 'skipped' : COVERAGE[call.coverage].box ? 'pending' : null) : null}
                />
              ))}
            </ul>
          </li>
        ))}
      </ol>
      {amberCalls(plan).length > 0 && <p className="mt-2 text-micro text-tx-3">Files are snapshotted first, so you can roll back.</p>}
      {!running ? (
        <div className={`${compact ? 'mt-2' : 'mt-3'} flex flex-wrap items-center gap-2 border-t border-[var(--line)] pt-3`}>
          <span className="text-micro text-tx-3" id={`ttl-${c.requestId}`}>Approval lasts</span>
          <div role="radiogroup" aria-labelledby={`ttl-${c.requestId}`} className="flex overflow-hidden rounded-full border border-[var(--line-strong)] text-micro">
            {plan.ttlOptions.filter((t) => TTL_OPTIONS.includes(t)).map((t) => (
              <button key={t} role="radio" aria-checked={ttl === t} onClick={() => setTtl(t)} className={`px-3 py-1.5 [@media(pointer:coarse)]:min-h-11 ${ttl === t ? 'bg-tx text-ink-0' : 'text-tx-2'}`}>{TTL_LABEL[t]}</button>
            ))}
          </div>
          <div className="ml-auto flex flex-wrap justify-end gap-2">
            <button onClick={deny} className="press rounded-full border border-[var(--line-strong)] px-4 py-1.5 text-small text-tx-3 hover:text-tx [@media(pointer:coarse)]:min-h-11">Cancel</button>
            <button onClick={stepwise} className="press rounded-full border border-[var(--line-strong)] px-4 py-1.5 text-small text-tx-2 hover:text-tx [@media(pointer:coarse)]:min-h-11">Ask me each step</button>
            <button
              onClick={approve}
              disabled={!can}
              title={can ? 'Approve the ticked steps' : ids.length ? 'Scroll through the rows that change files first' : 'Tick at least one row'}
              className="press rounded-full bg-tx px-4 py-1.5 text-small font-medium text-ink-0 hover:opacity-90 disabled:cursor-not-allowed disabled:opacity-40 [@media(pointer:coarse)]:min-h-11"
            >
              {approveLabel(plan, off)}
            </button>
          </div>
        </div>
      ) : (
        <div className="mt-3 flex justify-end">
          <button onClick={() => actions.stopPlan(plan.planId)} className="press rounded-full border border-[var(--line-strong)] px-4 py-1.5 text-small text-tx-2 hover:text-tx [@media(pointer:coarse)]:min-h-11">Stop plan</button>
        </div>
      )}
    </section>
  )
}
