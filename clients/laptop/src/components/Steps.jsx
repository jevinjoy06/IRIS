import { StepMark } from './Icon'
import { fmtDuration } from '../lib/util'
import { useStore } from '../lib/store'
import { outcomeMeta } from '../lib/outcome'
import { useRef, useState } from 'react'
import { checkpointForTask, keptText, rollbackOutcome, whatChanged } from '../lib/checkpoints'
import RollbackSheet from './RollbackSheet'

// The activity event's `device` is an id; show the registered name when known.
function useDeviceLabel() {
  const devices = useStore((s) => s.devices)
  return (id) => {
    if (!id) return null
    const d = devices.find((x) => x.device_id === id)
    return d?.device_name || id
  }
}

export function stepDuration(step) {
  if (!step.endedAt || !step.startedAt) return null
  return Date.parse(step.endedAt) - Date.parse(step.startedAt)
}

// Compact live list used by the ambient ribbon. Shows the latest `limit`
// steps; a failed step keeps its reason visible so a recovery reads as a story.
export function StepRibbon({ task, limit = 4 }) {
  const label = useDeviceLabel()
  const steps = task.steps
  const hidden = Math.max(0, steps.length - limit)
  const shown = steps.slice(hidden)
  return (
    <div className="w-full">
      <div className="flex items-baseline justify-between gap-3 px-1 pb-2">
        <p className="text-small text-tx-2 truncate">{task.title}</p>
        {task.status !== 'running' && (
          <span className={`text-micro ${outcomeMeta(task.status).text}`}>{outcomeMeta(task.status).label}</span>
        )}
      </div>
      <ol className="relative space-y-0.5">
        {hidden > 0 && <li className="px-1 pb-1 text-micro text-tx-3">{hidden} earlier</li>}
        {shown.map((s) => (
          <li key={s.id} className="rise flex items-start gap-2.5 rounded-ctl px-1 py-1">
            <span className="mt-[2px] shrink-0">
              <StepMark status={s.status} />
            </span>
            <span className="min-w-0 flex-1">
              <span className={`block text-body leading-snug truncate ${s.status === 'running' ? 'text-tx' : 'text-tx-2'}`}>
                {s.title}
              </span>
              {(s.status === 'fail' || s.status === 'declined') && s.result && (
                <span className={`block text-micro leading-snug line-clamp-2 ${s.status === 'fail' ? 'text-st-fail/90' : 'text-tx-3'}`}>{s.result}</span>
              )}
            </span>
            {s.device && <span className="shrink-0 font-mono text-micro text-tx-3 pt-[3px]">{label(s.device)}</span>}
          </li>
        ))}
      </ol>
    </div>
  )
}

// Full timeline for the Command Center task detail.
export function StepTimeline({ task }) {
  const label = useDeviceLabel()
  if (!task.steps.length)
    return <p className="text-body text-tx-3">No steps recorded for this task.</p>
  return (
    <ol className="relative ml-[6px]">
      <span className="absolute left-[6px] top-2 bottom-2 w-px bg-[var(--line-strong)]" aria-hidden="true" />
      {task.steps.map((s) => (
        <li key={s.id} className="relative flex gap-4 py-2.5">
          <span className="relative z-10 mt-[2px] grid h-[14px] w-[14px] shrink-0 place-items-center rounded-full bg-ink-0">
            <StepMark status={s.status} />
          </span>
          <div className="min-w-0 flex-1">
            <div className="flex items-baseline gap-3">
              <p className="text-lead text-tx truncate">{s.title}</p>
              <span className="ml-auto shrink-0 font-mono text-micro text-tx-3 tnum">{fmtDuration(stepDuration(s))}</span>
            </div>
            <div className="mt-0.5 flex flex-wrap items-center gap-x-3 text-micro text-tx-3">
              {s.tool && !String(s.title || '').startsWith(s.tool) && <span className="font-mono">{s.tool}</span>}
              {s.device && <span className="font-mono">on {label(s.device)}</span>}
            </div>
            {s.detail && <p className="mt-1 text-small leading-relaxed text-tx-2">{s.detail}</p>}
            {s.result && (
              <p className={`mt-1 text-small leading-relaxed ${s.status === 'fail' ? 'text-st-fail/90' : 'text-tx-3'}`}>{s.result}</p>
            )}
          </div>
        </li>
      ))}
    </ol>
  )
}

// "What changed" (r7 5.5): the footer of a finished task that changed files. `checkpoints` is the hub's snapshot list.
export function WhatChanged({ task, checkpoints }) {
  const [open, setOpen] = useState(false)
  const [outcome, setOutcome] = useState(null) // what the last rollback run really did
  const secRef = useRef(null)
  const btnRef = useRef(null)
  // After the sheet closes focus goes back to "Roll back..." when it is still offered; after a full rollback that button
  // is gone, so the footer itself takes focus (the sheet's own restore points at a removed button and does nothing).
  const closeSheet = () => {
    setOpen(false)
    setTimeout(() => { const t = btnRef.current || secRef.current; if (t && document.contains(t)) t.focus({ preventScroll: true }) }, 0)
  }
  if (task.status === 'running') return null
  const cp = checkpointForTask(task, checkpoints)
  const wc = whatChanged(cp)
  if (!wc) return null
  return (
    <section ref={secRef} tabIndex={-1} className="mt-6 rounded-card border border-[var(--line)] bg-ink-1 p-4 outline-none" aria-label="What changed" data-testid="what-changed">
      <h4 className="text-small font-medium text-tx-2">What changed</h4>
      <div className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-2">
        <p className="min-w-0 flex-1 basis-48 text-body text-tx">{wc.line}</p>
        <span className={`rounded-full border px-2 py-[1px] text-micro ${(outcome ? outcome.kind === 'full' : wc.chip.tone === 'ok') ? 'border-st-ok/30 text-st-ok' : 'border-st-acting/35 text-st-acting'}`}>{outcome ? outcome.label : wc.chip.label}</span>
        {wc.canRollBack && (!outcome || outcome.remaining) && (
          <button ref={btnRef} type="button" onClick={() => setOpen(true)} aria-haspopup="dialog" className="press hov rounded-ctl border border-[var(--line-strong)] px-3 py-1.5 text-small text-tx-2 hover:text-tx [@media(pointer:coarse)]:min-h-11">Roll back...</button>
        )}
      </div>
      {wc.note && <p className="mt-1.5 text-small text-tx-3">{wc.note}</p>}
      <p className="mt-1.5 text-micro text-tx-3">{keptText(cp)}</p>
      {open && <RollbackSheet checkpoint={cp} onClose={closeSheet} onDone={(res) => setOutcome(rollbackOutcome(res))} />}
    </section>
  )
}
