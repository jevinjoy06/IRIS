import { useEffect, useRef, useState } from 'react'
import { actions, getState, useStore } from '../lib/store'
import { summarize, copyableFix } from '../lib/status'
import { normalize } from '../lib/models'
import { config } from '../lib/config'
import { displayUrl, nextStep } from '../lib/health'
import { sanitizeText, fmtAgo } from '../lib/util'
import { Meter } from '../views/parts'

const DOT = { ok: 'bg-st-ok', warn: 'bg-st-acting', down: 'bg-st-fail' }

export function useSummary() {
  const connected = useStore((s) => s.connected)
  const health = useStore((s) => s.health)
  const devices = useStore((s) => s.devices)
  const unread = useStore((s) => s.feed.filter((c) => !c.seen && !c.handled && c.kind !== 'confirmation').length)
  return summarize({ connected, status: health.status, system: health.system, devices, unread, models: null })
}

function Row({ label, children }) {
  return (
    <div className="grid grid-cols-[96px_1fr] items-start gap-x-3 border-t border-[var(--line)] py-2.5 first:border-t-0">
      <dt className="text-small text-tx-3">{label}</dt>
      <dd className="min-w-0 text-small text-tx [overflow-wrap:anywhere]">{children}</dd>
    </div>
  )
}

function CopyBtn({ text, label }) {
  const [done, setDone] = useState(false)
  return (
    <button
      onClick={async () => {
        try {
          await navigator.clipboard.writeText(text)
          setDone(true)
          setTimeout(() => setDone(false), 1400)
        } catch {
          /* clipboard blocked: the text stays selectable */
        }
      }}
      className="press rounded-full border border-[var(--line-strong)] px-3 py-1 text-micro text-tx-2 hover:text-tx"
    >
      {done ? 'Copied' : label}
    </button>
  )
}

function Popover({ sum, onClose }) {
  const health = useStore((s) => s.health)
  const devices = useStore((s) => s.devices)
  const ref = useRef(null)
  const o = sum.ollama
  useEffect(() => {
    const prev = document.activeElement
    ref.current?.focus()
    const onDown = (e) => {
      if (ref.current && !ref.current.contains(e.target) && !e.target.closest?.('[data-status-trigger]')) onClose()
    }
    document.addEventListener('mousedown', onDown)
    return () => {
      document.removeEventListener('mousedown', onDown)
      if (prev && document.contains(prev)) prev.focus({ preventScroll: true })
    }
  }, [onClose])
  const gpu = sum.gpu
  return (
    <div
      ref={ref}
      tabIndex={-1}
      role="dialog"
      aria-label="Hub status"
      onKeyDown={(e) => {
        if (e.key === 'Escape') {
          e.stopPropagation()
          onClose()
        }
      }}
      className="rise origin-top-left no-drag absolute left-3 top-10 z-40 w-[360px] max-w-[calc(100vw-1.5rem)] rounded-card border border-[var(--line-strong)] bg-ink-2 p-4 shadow-raise outline-none"
    >
      <dl>
        <Row label="Hub">
          <span className="flex items-center gap-2">
            <span className={`h-1.5 w-1.5 rounded-full ${sum.linkDown ? 'bg-st-fail' : 'bg-st-ok'}`} />
            {sum.hub}
          </span>
          <span className="mt-0.5 block font-mono text-micro text-tx-3">{displayUrl(config.hubUrl)}</span>
          {sum.linkDown && (
            <div className="mt-2" data-testid="hub-down-help">
              <p className="text-tx-2">This device (IRIS Client) can’t reach the hub; the hub itself may be fine.</p>
              <p className="mt-1 text-tx-3">{nextStep(config.hubUrl)}</p>
              <button onClick={() => actions.reconnect()} className="press mt-2 rounded-full border border-[var(--line-strong)] px-3 py-1 text-micro text-tx-2 hover:text-tx">Retry now</button>
            </div>
          )}
        </Row>
        <Row label="Ollama">
          <span className="flex items-center gap-2">
            <span className={`h-1.5 w-1.5 rounded-full ${o.level === 'ok' ? 'bg-st-ok' : o.level === 'unknown' ? 'bg-tx-3' : o.level === 'degraded' ? 'bg-st-acting' : 'bg-st-fail'}`} />
            {sum.linkDown ? 'Unknown while the hub is unreachable' : o.label}
          </span>
          {o.detail && <span className="mt-1 block text-tx-3">{sanitizeText(o.detail)}</span>}
          {o.fix && (
            <div className="mt-2 rounded-ctl bg-ink-0/70 p-2.5">
              <p className="text-micro text-tx-3">How to fix it</p>
              <p className="mt-1 select-text font-mono text-micro leading-relaxed text-tx-2" data-testid="ollama-fix">{o.fix}</p>
              <div className="mt-2 flex gap-2">
                <CopyBtn text={copyableFix(o.fix)} label="Copy command" />
                <CopyBtn text={o.fix} label="Copy all" />
              </div>
            </div>
          )}
        </Row>
        <Row label="Model">{sum.model ? <span className="font-mono">{sanitizeText(sum.model)}</span> : <span className="text-tx-3">not reported</span>}</Row>
        <Row label="Devices online">
          <span className="tnum">{sum.online}</span>
          {devices.length > 0 && <span className="ml-2 text-tx-3">{devices.map((d) => sanitizeText(d.device_name || d.device_id)).join(', ')}</span>}
        </Row>
        <Row label="GPU">
          {gpu ? (
            <span className="block">
              <span className="tnum">{gpu.pct}% {gpu.busy ? 'busy' : 'idle'}</span>
              <span className="mt-1.5 block"><Meter value={gpu.pct} /></span>
            </span>
          ) : (
            <span className="text-tx-3">not reported</span>
          )}
        </Row>
        <Row label="Proactive">
          <span className="tnum">{sum.unread}</span> unread
          <button onClick={() => { actions.setStatusOpen(false); actions.goto('proactive'); if (getState().mode !== 'command') actions.setMode('command') }} className="press ml-3 text-st-idle underline underline-offset-2">Open</button>
        </Row>
      </dl>
      <div className="mt-2 flex items-center justify-between text-micro text-tx-3">
        <span>{health.at ? `Checked ${fmtAgo(health.at)}` : 'Checking…'}</span>
        <button onClick={() => actions.refreshHealth()} className="press rounded-full px-2.5 py-1 text-tx-2 hover:text-tx">Refresh</button>
      </div>
    </div>
  )
}

// Accessible name = "Hub status:" + the words that are visible, so a screen reader hears what a sighted user reads
// (WCAG 2.5.3 label in name).
export function statusName(sum, label, compact) {
  const parts = []
  if (!compact) parts.push(label)
  if (!compact && sum.online > 0) parts.push(`· ${sum.online} device${sum.online === 1 ? '' : 's'}`)
  if (!compact && sum.gpu?.busy) parts.push(`· GPU ${sum.gpu.pct}%`)
  if (sum.env === 'staging') parts.push('STAGING')
  if (sum.unread > 0) parts.push(`${sum.unread} unread`)
  return `Hub status: ${sum.tone === 'ok' ? 'healthy. ' : ''}${parts.join(' ')}`.trim()
}

// The one-line health strip in the window bar, plus its popover. Compact in the small ambient window.
export default function StatusStrip({ compact = false }) {
  const sum = useSummary()
  const open = useStore((s) => s.statusOpen)
  const close = () => actions.setStatusOpen(false)
  const label = sum.tone === 'ok' ? (sum.model || 'Healthy') : sum.tone === 'warn' ? sum.ollama.label : sum.tone === 'down' ? sum.linkDown ? 'Hub unreachable' : sum.ollama.label : ''
  return (
    <>
      <button
        data-status-trigger
        onClick={() => actions.setStatusOpen(!open)}
        aria-expanded={open}
        aria-haspopup="dialog"
        aria-label={statusName(sum, label, compact)}
        title="Hub and Ollama status"
        className={`press no-drag flex min-w-0 items-center gap-2 rounded-full border px-2.5 py-1 text-micro ${sum.tone === 'ok' ? 'border-[var(--line)] text-tx-3 hover:text-tx-2' : sum.tone === 'warn' ? 'border-st-acting/40 text-st-acting' : 'border-st-fail/40 text-st-fail'}`}
      >
        <span className={`h-1.5 w-1.5 shrink-0 rounded-full ${DOT[sum.tone]} ${sum.tone === 'ok' ? '' : 'sheen'}`} aria-hidden="true" />
        {!compact && <span className={`max-w-[16rem] truncate whitespace-nowrap ${sum.tone === 'ok' ? 'max-sm:hidden' : ''}`}>{label}</span>}
        {!compact && sum.online > 0 && <span className="tnum whitespace-nowrap text-tx-3 max-md:hidden">· {sum.online} device{sum.online === 1 ? '' : 's'}</span>}
        {!compact && sum.gpu?.busy && <span className="tnum whitespace-nowrap text-tx-3 max-md:hidden">· GPU {sum.gpu.pct}%</span>}
        {sum.env === 'staging' && (
          <span data-testid="env-badge" className="rounded-full bg-st-thinking/20 px-1.5 font-mono text-micro font-semibold tracking-wider text-st-thinking">STAGING</span>
        )}
        {sum.unread > 0 && <span className="rounded-full bg-st-acting/15 px-1.5 text-st-acting tnum">{sum.unread}</span>}
      </button>
      {open && <Popover sum={sum} onClose={close} />}
    </>
  )
}
