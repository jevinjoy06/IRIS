import { useState } from 'react'
import { pageSlice, PAGE_SIZE } from '../lib/util'
import { actions, useStore } from '../lib/store'
import { config } from '../lib/config'
import Icon from '../components/Icon'
import { hubUnreachable, UNREACHABLE_RE, offlineRow } from '../lib/health'

// Shared bits for Command Center views. Every view uses these so headers,
// content columns, empty/error/loading states and buttons look like one app.

// Control classes (radius = ctl/pill, type = small).
export const BTN = 'press hov rounded-ctl border border-[var(--line-strong)] px-3 py-1.5 text-small text-tx-2 hover:text-tx disabled:opacity-40'
export const BTN_PILL = 'press hov rounded-full border border-[var(--line-strong)] px-3.5 py-1.5 text-small text-tx-2 hover:text-tx disabled:opacity-40'
export const BTN_SOLID = 'press rounded-full bg-wash/[0.09] px-4 py-1.5 text-small text-tx hover:bg-wash/[0.14] disabled:opacity-40'
// Filter chips / tabs: one size, one selected state, everywhere.
export const pillToggle = (on) => `press shrink-0 whitespace-nowrap rounded-full border px-3.5 py-1.5 text-small ${on ? 'border-st-idle/50 bg-st-idle/15 text-tx' : 'border-[var(--line-strong)] text-tx-3 hov'}`
export const FIELD = 'w-full rounded-ctl border border-[var(--line-strong)] bg-transparent px-3 py-2 text-body text-tx outline-none focus:border-st-idle/50'

// Header search box (Tasks, Memory, Conversations): one look, one width.
export function SearchField({ value, onChange, label, placeholder = 'Filter', className = '' }) {
  return (
    <label className={`flex items-center gap-2 rounded-full border border-[var(--line)] bg-ink-1 px-3 py-1.5 text-tx-3 focus-within:border-st-idle/60 focus-within:ring-1 focus-within:ring-st-idle/40 max-md:w-full ${className}`}>
      <Icon name="search" size={14} />
      <input type="search" value={value} onChange={(e) => onChange(e.target.value)} placeholder={placeholder} aria-label={label} data-bare className="w-36 bg-transparent text-small text-tx outline-none max-md:w-full" />
    </label>
  )
}

// Marks content that came from outside IRIS (web page, email, file). Plain words, one place.
export function OutsideChip() {
  return <Chip tone="warn">from outside IRIS</Chip>
}

export function ViewHeader({ title, note, children, wide = false }) {
  return (
    <div className={`flex flex-wrap items-end gap-x-4 gap-y-3 px-8 pb-4 pt-2 ${wide ? '' : 'max-w-col'}`}>
      <div className="min-w-0 flex-1 basis-64">
        <h2 className="text-display text-tx [overflow-wrap:anywhere]">{title}</h2>
        {note && <p className="mt-2 max-w-prose text-body text-tx-3">{note}</p>}
      </div>
      {children && <div className="ml-auto flex flex-wrap items-center justify-end gap-2 max-md:ml-0 max-md:w-full max-md:justify-start">{children}</div>}
    </div>
  )
}

// Standard content column: same left padding as the header, one max width.
export function Col({ children, className = '' }) {
  return <div className={`max-w-col px-8 ${className}`}>{children}</div>
}

// flush: sits inside a panel that already has its own padding.
export function Empty({ title, body, action, flush = false }) {
  return (
    <div className={flush ? 'py-6' : 'max-w-col px-8 py-10'}>
      <p className="text-lead text-tx-2 [overflow-wrap:anywhere]">{title}</p>
      {body && <p className="mt-1.5 max-w-prose text-body leading-relaxed text-tx-3 [overflow-wrap:anywhere]">{body}</p>}
      {action && <div className="mt-4">{action}</div>}
    </div>
  )
}

// A recoverable problem, inline. Plain form: children. Local form (`title`): what failed, what still works, Try again,
// raw text only under Details (r7 3.8). One view failing never blanks the app.
export function ErrorNote({ children, className = '', title, body, onRetry, details }) {
  const [open, setOpen] = useState(false)
  if (!title) {
    return (
      <p role="alert" className={`rounded-card border border-st-fail/30 bg-ink-danger px-4 py-2.5 text-small text-st-fail [overflow-wrap:anywhere] ${className}`}>
        {children}
      </p>
    )
  }
  return (
    <div role="alert" className={`rounded-card border border-st-fail/30 bg-ink-danger px-4 py-3 ${className}`}>
      <p className="text-lead text-tx [overflow-wrap:anywhere]">{title}</p>
      {body && <p className="mt-1 text-small text-tx-2 [overflow-wrap:anywhere]">{body}</p>}
      <div className="mt-3 flex flex-wrap items-center gap-2">
        {onRetry && <button onClick={onRetry} className={BTN_PILL}>Try again</button>}
        {details && <button onClick={() => setOpen((o) => !o)} aria-expanded={open} className="press rounded-full px-3 py-1.5 text-small text-tx-3 hover:text-tx">Details</button>}
      </div>
      {details && open && <pre className="mt-2 max-h-40 overflow-auto whitespace-pre-wrap rounded-ctl bg-ink-0 p-3 font-mono text-micro text-tx-2 [overflow-wrap:anywhere]">{String(details)}</pre>}
    </div>
  )
}

// Skeleton shaped like the content. It appears after 300 ms (CSS delay, so a fast load never flashes) and is static under
// reduced motion. `rows` lines, or `shape="cards"` for card-like blocks.
export function Skeleton({ rows = 3, shape = 'lines', flush = false, label = 'Loading' }) {
  const widths = [70, 52, 62, 58, 66]
  return (
    <div className={`skel-delay space-y-3 py-6 ${flush ? '' : 'max-w-col px-8'}`} aria-busy="true" aria-label={label}>
      {Array.from({ length: Math.min(rows, 8) }, (_, i) => (
        shape === 'cards'
          ? <div key={i} className="sheen h-16 rounded-card bg-ink-3" />
          : <div key={i} className="sheen h-3 rounded-full bg-ink-3" style={{ width: `${widths[i % widths.length]}%` }} />
      ))}
    </div>
  )
}

export function Loading({ flush = false }) {
  return <Skeleton flush={flush} />
}

// Offline, naming the side that is down, with the five-link chain (This device, Private network, Desktop, IRIS, Thinking).
export function OfflineNote({ kind = 'desktop', vars, onAction, className = '' }) {
  const row = offlineRow(kind, vars)
  return (
    <div role="status" data-testid="offline-note" className={`rounded-card border border-[var(--line-strong)] bg-ink-1 p-4 ${className}`}>
      <p className="text-lead text-tx [overflow-wrap:anywhere]">{row.title}</p>
      <p className="mt-1 text-small text-tx-2 [overflow-wrap:anywhere]">{row.body}</p>
      <ol aria-label="Connection path" className="mt-3 flex flex-wrap items-center gap-x-2 gap-y-1 text-micro">
        {row.chain.map((c, i) => (
          <li key={c.label} className="flex items-center gap-2">
            {i > 0 && <span aria-hidden="true" className="text-tx-3">›</span>}
            <span className={c.state === 'broken' ? 'font-medium text-st-fail' : 'text-tx-3'}>
              {c.label}{c.state === 'broken' ? ' (down)' : ''}
            </span>
          </li>
        ))}
      </ol>
      {row.button && onAction && <div className="mt-3"><button onClick={onAction} className={BTN_PILL}>{row.button}</button></div>}
    </div>
  )
}

export function Chip({ children, tone = 'plain' }) {
  const tones = {
    plain: 'border-[var(--line-strong)] text-tx-3',
    ok: 'border-st-ok/30 text-st-ok',
    warn: 'border-st-acting/35 text-st-acting',
    fail: 'border-st-fail/35 text-st-fail',
    info: 'border-st-idle/35 text-st-idle',
  }
  return <span className={`inline-block max-w-[16rem] truncate rounded-full border px-2 py-[1px] align-middle text-micro ${tones[tone]}`}>{children}</span>
}

export function Switch({ on, onChange, label, disabled }) {
  return (
    <button
      role="switch"
      aria-checked={on}
      aria-label={label}
      disabled={disabled}
      onClick={() => onChange(!on)}
      className={`press relative h-6 w-10 shrink-0 rounded-full border transition-colors duration-200 disabled:opacity-50 ${on ? 'border-st-idle/50 bg-st-idle/25' : 'border-[var(--line-strong)] bg-ink-2'}`}
    >
      <span className={`absolute left-0 top-[3px] h-4 w-4 rounded-full bg-tx transition-transform duration-200 ease-out ${on ? 'translate-x-[19px]' : 'translate-x-[3px]'}`} />
    </button>
  )
}

export function Meter({ value, max = 100, tone }) {
  const pct = Math.max(0, Math.min(100, (value / max) * 100))
  const color = tone || `rgb(var(--${pct > 90 ? 'st-fail' : pct > 75 ? 'st-acting' : 'st-idle'}))`
  return (
    <div className="h-1 w-full overflow-hidden rounded-full bg-ink-3" role="meter" aria-valuenow={Math.round(pct)} aria-valuemin={0} aria-valuemax={100}>
      <div className="meter-fill h-full w-full origin-left" style={{ transform: `scaleX(${pct / 100})`, background: color }} />
    </div>
  )
}

export function RestNote({ res, what }) {
  const connected = useStore((s) => s.connected)
  // Name which link is down (this device -> hub) and say what to do, instead of a bare "could not load".
  if (res.error && (!connected || UNREACHABLE_RE.test(res.error))) {
    const d = hubUnreachable(config.hubUrl)
    return (
      <Empty
        title={d.title}
        body={`${d.body} ${what} will load once it is back.`}
        action={<button className={BTN} onClick={() => { actions.reconnect(); res.reload?.() }}>Retry</button>}
      />
    )
  }
  if (res.missing) return <Empty title={`${what} is not available on this hub yet`} body="The hub build you are connected to does not expose this endpoint. It will appear here as soon as it does." />
  if (res.error) return <Empty title={`Could not load ${what.toLowerCase()}`} body={res.error} />
  return null
}

// Long lists render a page at a time. `reset` (any value) returns to page one when it changes.
export function usePaged(items, reset) {
  const [state, setState] = useState({ n: PAGE_SIZE, reset })
  const n = state.reset === reset ? state.n : PAGE_SIZE
  const { shown, rest } = pageSlice(items, n)
  return { shown, rest, more: () => setState({ n: n + PAGE_SIZE, reset }) }
}

export function MoreButton({ rest, onMore, className = '' }) {
  if (rest <= 0) return null
  return (
    <div className={`py-4 ${className}`}>
      <button onClick={onMore} className={BTN_PILL}>
        Show {Math.min(rest, PAGE_SIZE)} more <span className="tnum text-tx-3">({rest} left)</span>
      </button>
    </div>
  )
}
