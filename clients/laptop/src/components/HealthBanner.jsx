import { useEffect, useMemo, useState } from 'react'
import Icon from './Icon'
import { actions, getState, useStore } from '../lib/store'
import { useApi } from '../lib/useApi'
import { normalize } from '../lib/models'
import { config } from '../lib/config'
import { healthIssues, loadDismissed, saveDismissed, offlineKeyFor, offlineRow, splitNotices, noticeSummary, loadSessionHidden, saveSessionHidden } from '../lib/health'
import { ollamaHealth } from '../lib/status'

// Status dot: red = down, grey = degraded, blue = info. No pulsing (state, not alarm).
const DOT = { block: 'bg-st-fail', warn: 'bg-tx-3', info: 'bg-st-idle' }

function useNow(active) {
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    if (!active) return
    const t = setInterval(() => setNow(Date.now()), 1000)
    return () => clearInterval(t)
  }, [active])
  return now
}

// Everything the banner knows, derived from the store plus two cheap REST polls
// that only run while the hub is reachable.
export function useHealthIssues() {
  const connected = useStore((s) => s.connected)
  const everConnected = useStore((s) => s.everConnected)
  const lastCloseCode = useStore((s) => s.lastCloseCode)
  const retryAt = useStore((s) => s.retryAt)
  const silentTurns = useStore((s) => s.silentTurns)
  const ollamaStatus = useStore((s) => s.health.status)
  const models = useApi('/api/models', { poll: 20000, enabled: connected })
  const google = useApi('/api/google/status', { poll: 60000, enabled: connected })
  const failing = !connected || lastCloseCode === 4401
  const [diag, setDiag] = useState(null)
  // R4-04: ask the app which rung of the ladder fails (cached 15 s in the main process) while the link is down.
  useEffect(() => {
    if (!failing || typeof window === 'undefined' || !window.irisNet) {
      setDiag(null)
      return undefined
    }
    let alive = true
    const run = () => window.irisNet.diagnose({ connected, closeCode: lastCloseCode, refreshError: lastCloseCode === 4401 ? 'invalid_grant' : null, hubStatus: null }).then((d) => alive && setDiag(d), () => {})
    const first = setTimeout(run, 10000) // only after 10 s down: a quick reconnect needs no diagnosis
    const again = setInterval(run, 15000)
    return () => {
      alive = false
      clearTimeout(first)
      clearInterval(again)
    }
  }, [failing, connected, lastCloseCode])
  const [dismissed, setDismissed] = useState(() => loadDismissed(typeof localStorage === 'undefined' ? null : localStorage))
  const now = useNow(retryAt != null && !connected)

  const baseIssues = useMemo(
    () =>
      healthIssues(
        {
          conn: { connected, lastCloseCode, everConnected, url: config.hubUrl, retryAt, hasToken: Boolean(config.hubToken) || config.auth === 'oauth' },
          models: models.data && !models.missing ? normalize(models.data) : null,
          google: google.data && !google.missing ? google.data : null,
          silentTurns,
          dismissed,
          diag,
          ollama: connected ? ollamaHealth(ollamaStatus) : null,
        },
        now,
      ),
    [connected, lastCloseCode, everConnected, retryAt, silentTurns, models.data, models.missing, google.data, google.missing, dismissed, now, ollamaStatus, diag],
  )

  // Safe mode (NF-21): the supervisor restarted the hub after a crash loop with optional subsystems off.
  const sm = ollamaStatus?.safe_mode
  const smDetail = useApi('/api/safe-mode', { enabled: connected && Boolean(sm?.active) })  // authenticated: reason + last error
  const issues = useMemo(
    () => [...safeModeIssues(sm?.active ? { ...sm, ...(smDetail.data && !smDetail.missing ? smDetail.data : {}) } : null), ...baseIssues],
    [sm, smDetail.data, smDetail.missing, baseIssues],
  )

  const dismiss = (id) =>
    setDismissed((d) => {
      const next = [...d, id]
      saveDismissed(typeof localStorage === 'undefined' ? null : localStorage, next)
      return next
    })
  return { issues, dismiss, now, reload: () => { models.reload(); google.reload() } }
}

// Pure: the hub's /status `safe_mode` payload -> banner issues (empty when not in safe mode).
export function safeModeIssues(sm) {
  if (!sm || !sm.active) return []
  const off = (sm.disabled || []).join(', ') || 'optional subsystems'
  return [
    {
      id: 'safe-mode',
      level: 'warn',
      title: 'IRIS is in safe mode',
      body: `The hub crashed repeatedly (${sm.reason || 'reason unknown'}), so it restarted with ${off} turned off.${sm.last_error ? ` Last error: ${sm.last_error}` : ''}`,
      hint: 'iris-hub rollback',
      actions: [{ id: 'rollback', label: 'Open rollback options' }],
      dismissible: false,
      retryIn: null,
    },
  ]
}

function CopyHint({ text }) {
  const [done, setDone] = useState(false)
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text)
      setDone(true)
      setTimeout(() => setDone(false), 1400)
    } catch {
      /* clipboard blocked: the command stays selectable */
    }
  }
  return (
    <div className="mt-2 flex items-center gap-2 rounded-ctl bg-ink-0/70 py-1 pl-3 pr-1">
      <code className="min-w-0 flex-1 truncate font-mono text-small text-tx select-all">{text}</code>
      <button onClick={copy} className="press rounded-md px-2 py-1 text-micro text-tx-3 hover:text-tx" aria-label={`Copy ${text}`}>
        {done ? 'Copied' : 'Copy'}
      </button>
    </div>
  )
}

// The five-link path with the broken link marked, for connection problems (r7 3.8). Hidden for everything else.
function Chain({ issue }) {
  const key = offlineKeyFor(issue.id, typeof navigator === 'undefined' ? true : navigator.onLine)
  if (!key) return null
  const row = offlineRow(key)
  return (
    <ol aria-label="Connection path" data-testid="banner-chain" className="mt-2 flex flex-wrap items-center gap-x-2 gap-y-1 pl-4 text-micro">
      {row.chain.map((c, i) => (
        <li key={c.label} className="flex items-center gap-2">
          {i > 0 && <span aria-hidden="true" className="text-tx-3">›</span>}
          <span className={c.state === 'broken' ? 'font-medium text-st-fail' : 'text-tx-3'}>{c.label}{c.state === 'broken' ? ' (down)' : ''}</span>
        </li>
      ))}
    </ol>
  )
}

function Issue({ issue, onDismiss, onRetry, onRollback, onAction, startOpen = false }) {
  // Compact: one line (title + "Details") until the owner opens it. Callers open one only when they must.
  const [open, setOpen] = useState(startOpen)
  const countdown = issue.retryIn ?? null // already computed against the live clock
  return (
    <section
      role="status"
      aria-label={issue.title}
      className="rise w-full rounded-card border border-[var(--line)] bg-ink-1/80 px-3.5 py-2.5"
    >
      <div className="flex items-start gap-2.5">
        <span className={`mt-[7px] h-1.5 w-1.5 shrink-0 rounded-full ${DOT[issue.level]}`} />
        <button onClick={() => setOpen((o) => !o)} className="press min-w-0 flex-1 text-left" aria-expanded={open}>
          <p className="text-body font-medium leading-snug text-tx [overflow-wrap:anywhere]">
            {issue.title}
            {!open && <span className="ml-2 text-micro font-normal text-tx-3">Details</span>}
          </p>
          {open && <p className="mt-1 text-small leading-relaxed text-tx-2 [overflow-wrap:anywhere]">{issue.body}</p>}
        </button>
        {issue.dismissible && (
          <button onClick={onDismiss} className="press -mr-1 grid h-6 w-6 shrink-0 place-items-center rounded-full text-tx-3 hover:text-tx" aria-label="Dismiss">
            <Icon name="x" size={13} />
          </button>
        )}
      </div>
      {open && <Chain issue={issue} />}
      {open && issue.hint && (
        <details className="mt-2 pl-4 text-micro text-tx-3" data-testid="issue-command">
          <summary className="cursor-pointer select-none hover:text-tx-2">Show the command</summary>
          <CopyHint text={issue.hint} />
        </details>
      )}
      {(issue.actions.length > 0 || countdown != null) && (
        <div className="mt-2.5 flex flex-wrap items-center gap-2.5 pl-4">
          {issue.actions.map((a) => a.href ? (
            <a key={a.id} href={a.href} target="_blank" rel="noopener noreferrer" className="press rounded-full border border-[var(--line-strong)] px-3 py-1 text-small text-tx-2 hover:border-wash/30 hover:text-tx">
              {a.label}
            </a>
          ) : (
            <button
              key={a.id}
              onClick={a.id === 'rollback' ? onRollback : a.id === 'goto' ? () => onAction(a.id, a) : a.id === 'open-tailscale' || a.id === 'repair' ? () => onAction(a.id) : onRetry}
              className="press rounded-full border border-[var(--line-strong)] px-3 py-1 text-small text-tx-2 hover:border-wash/30 hover:text-tx"
            >
              {a.label}
            </button>
          ))}
          {countdown != null && (
            <span className="tnum text-micro text-tx-3" aria-live="off">
              {countdown > 0 ? `Retrying in ${countdown}s` : 'Retrying…'}
            </span>
          )}
        </div>
      )}
    </section>
  )
}

// Calm, non-blocking strip. Security-relevant notices (pairing, hub key, sign-in) always show, one compact line each. The
// rest fold into a single summary line: expand it to read them, or dismiss it for this session. A notice that arrives
// later is not covered by an earlier dismissal.
export default function HealthBanner({ className = '' }) {
  const { issues, dismiss } = useHealthIssues()
  const [hidden, setHidden] = useState(() => loadSessionHidden(typeof sessionStorage === 'undefined' ? null : sessionStorage))
  const [expanded, setExpanded] = useState(false)
  // After a failed start (safe mode) the banner offers the About page's rollback instead of only a command to type.
  const openRollback = () => {
    if (getState().mode !== 'command') actions.setMode('command')
    actions.setView('about')
  }
  const openView = (view) => {
    if (getState().mode !== 'command') actions.setMode('command')
    actions.setView(view)
  }
  const hideFolded = (ids) =>
    setHidden((h) => {
      const next = [...h, ...ids]
      saveSessionHidden(typeof sessionStorage === 'undefined' ? null : sessionStorage, next)
      return next
    })
  if (issues.length === 0) return null
  const { keep, fold: allFold } = splitNotices(issues)
  const fold = allFold.filter((i) => !hidden.includes(i.id))
  const wire = (i) => <Issue key={i.id} issue={i} onDismiss={() => dismiss(i.id)} onRetry={() => actions.reconnect()} onRollback={openRollback} onAction={(id, a) => (id === 'goto' ? openView(a.view) : id === 'repair' ? window.irisNet?.repair() : window.irisNet?.openTailscale())} />
  return (
    <div className={`flex flex-col gap-1.5 ${className}`}>
      {keep.map(wire)}
      {fold.length > 0 && (
        <section aria-label="Notices" data-testid="notice-summary" className="rounded-card border border-[var(--line)] bg-ink-1/80 px-3.5 py-1.5">
          <div className="flex items-center gap-2.5">
            <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-tx-3" aria-hidden="true" />
            <p className="min-w-0 flex-1 truncate text-small text-tx-2" title={noticeSummary(fold)}>{noticeSummary(fold)}</p>
            <button type="button" onClick={() => setExpanded((e) => !e)} aria-expanded={expanded} className="press shrink-0 rounded-full px-2.5 py-1 text-small text-tx-3 hover:text-tx">{expanded ? 'Hide' : 'Show'}</button>
            <button type="button" onClick={() => hideFolded(fold.map((i) => i.id))} className="press shrink-0 rounded-full px-2.5 py-1 text-small text-tx-3 hover:text-tx" aria-label="Dismiss these notices for this session">Dismiss</button>
          </div>
          {expanded && <div className="mt-2 flex flex-col gap-2 pb-1">{fold.map(wire)}</div>}
        </section>
      )}
    </div>
  )
}
