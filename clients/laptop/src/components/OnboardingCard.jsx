import { useState } from 'react'
import { actions, getState, useStore } from '../lib/store'
import { useApi } from '../lib/useApi'
import { buildChecklist, pendingCount } from '../lib/onboarding'
import Icon from './Icon'

const KEY = 'iris.onboarding.hidden'
const read = () => {
  try {
    return localStorage.getItem(KEY) === '1'
  } catch {
    return false
  }
}

function Mark({ done }) {
  return done ? (
    <span className="grid h-5 w-5 shrink-0 place-items-center rounded-full bg-st-ok/15 text-st-ok" aria-hidden="true">
      <Icon name="check" size={12} />
    </span>
  ) : (
    <span className="h-5 w-5 shrink-0 rounded-full border border-[var(--line-strong)]" aria-hidden="true" />
  )
}

// "Getting started" card for empty states. Driven by /api/doctor, /api/google/status and the live device list;
// hides itself when everything is done or when the user hides it.
export default function OnboardingCard({ compact = false, className = '' }) {
  const connected = useStore((s) => s.connected)
  const devices = useStore((s) => s.devices)
  const hasSpoken = useStore((s) => s.thread.some((t) => t.role === 'user'))
  const doctor = useApi('/api/doctor', { enabled: connected })
  const google = useApi('/api/google/status', { enabled: connected })
  const [hidden, setHidden] = useState(read)
  if (hidden || !connected) return null
  const items = buildChecklist({ doctor: doctor.data && !doctor.missing ? doctor.data : null, google: google.data && !google.missing ? google.data : null, devices, connected, hasSpoken })
  const left = pendingCount(items)
  if (left === 0) return null
  const hide = () => {
    try {
      localStorage.setItem(KEY, '1')
    } catch {
      /* storage unavailable: hidden for this session */
    }
    setHidden(true)
  }
  const run = (a) => {
    if (a.id === 'goto') {
      if (getState().mode !== 'command') actions.setMode('command')
      actions.goto(a.view, { scrollTo: a.scrollTo })
    } else if (a.id === 'send') actions.sendMessage(a.text)
  }
  return (
    <section aria-label="Getting started" className={`fadein rounded-card border border-[var(--line)] bg-ink-1/70 ${compact ? 'p-3.5' : 'p-5'} ${className}`}>
      <div className="flex items-baseline gap-3">
        <h3 className="text-title text-tx">Getting started</h3>
        <span className="text-micro text-tx-3 tnum">{items.length - left} of {items.length}</span>
        <button onClick={hide} className="press ml-auto rounded-full px-2.5 py-1 text-micro text-tx-3 hover:text-tx">Hide</button>
      </div>
      <ul className={`${compact ? 'mt-2.5 space-y-2' : 'mt-3 space-y-3'}`}>
        {items.map((i) => (
          <li key={i.id} className="flex items-start gap-3">
            <Mark done={i.done} />
            <div className="min-w-0 flex-1">
              <p className={`text-body leading-snug ${i.done ? 'text-tx-3 line-through decoration-[var(--line-strong)]' : 'text-tx'}`}>
                {i.title}
                <span className="sr-only">{i.done ? ' (done)' : ' (to do)'}</span>
              </p>
              {!i.done && <p className="mt-0.5 text-small leading-snug text-tx-3 [overflow-wrap:anywhere]">{i.id === 'try' ? `“${i.body}”` : i.body}</p>}
              {!i.done && i.hint && (
                <details className="mt-1 text-micro text-tx-3" data-testid="onboarding-command">
                  <summary className="cursor-pointer select-none hover:text-tx-2">Show the command</summary>
                  <code className="mt-1 block break-all font-mono text-micro text-tx-2 select-all">{i.hint.replace(/^Run:\s*/, '')}</code>
                </details>
              )}
              {!i.done && i.action && (
                <button onClick={() => run(i.action)} disabled={i.action.disabled} className="press mt-1.5 rounded-full border border-[var(--line-strong)] px-3 py-1 text-small text-tx-2 hover:text-tx disabled:opacity-40">
                  {i.action.label}
                </button>
              )}
            </div>
          </li>
        ))}
      </ul>
    </section>
  )
}
