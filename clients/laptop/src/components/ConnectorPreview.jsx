import { useEffect, useRef, useState } from 'react'
import { canApprove, scrolledToEnd } from '../lib/approval'
import { showText, showAddress, userTimeZone } from '../lib/preview'

// Plain-language view of a connector write (who gets it, what it says, when). The body is shown in full in its
// own scroll box; `onReviewed(false)` holds Allow until it has been scrolled to the end (same rule as CommandBox).
export default function ConnectorPreview({ preview, onReviewed, compact = false }) {
  const body = preview.body
  const shown = body ? showText(body.text, { multiline: true }) : { text: '', odd: 0 }
  const ref = useRef(null)
  const [overflowing, setOverflowing] = useState(false)
  const [expanded, setExpanded] = useState(false)
  const [atEnd, setAtEnd] = useState(false)

  useEffect(() => {
    const el = ref.current
    if (!el) return
    const over = el.scrollHeight > el.clientHeight + 2
    setOverflowing(over)
    setAtEnd(!over || scrolledToEnd(el))
  }, [shown.text, expanded])

  const ok = canApprove({ overflowing, expanded, atEnd })
  useEffect(() => {
    onReviewed?.(ok)
  }, [ok, onReviewed])

  let odd = shown.odd
  const rows = preview.rows.map((r) => {
    const v = r.list || /^(to|cc|bcc|invites)\b/i.test(String(r.label)) ? showAddress(r.value) : showText(r.value)
    odd += v.odd
    return { ...r, shown: v.text }
  })

  return (
    <div className="mt-2.5 rounded-ctl border border-[var(--line)] bg-ink-0/50 px-3 py-2.5" data-testid="connector-preview" data-kind={preview.kind}>
      <p className="text-micro uppercase tracking-[0.08em] text-tx-3">
        {preview.heading}
        {preview.account && <span className="normal-case tracking-normal"> · from {showText(preview.account).text}</span>}
      </p>
      <dl className="mt-1.5 space-y-1">
        {rows.map((r) => (
          <div key={r.label} className="grid grid-cols-[6.5rem_1fr] gap-x-3 text-small">
            <dt className="text-tx-3">{r.label}</dt>
            <dd className="min-w-0 text-tx [overflow-wrap:anywhere]">
              {r.shown}
              {r.note && <span className="mt-0.5 block text-micro text-tx-3">{r.note}</span>}
            </dd>
          </div>
        ))}
      </dl>
      {body && (
        <div className="mt-2">
          <p className="text-micro text-tx-3">{body.label}</p>
          <div
            ref={ref}
            tabIndex={0}
            aria-label={body.label}
            onScroll={(e) => setAtEnd(scrolledToEnd(e.currentTarget))}
            className={`${expanded ? '' : compact ? 'max-h-32' : 'max-h-52'} mt-0.5 overflow-y-auto whitespace-pre-wrap rounded-ctl bg-ink-0/70 px-3 py-2 text-small leading-relaxed text-tx [overflow-wrap:anywhere]`}
          >
            {shown.text || <span className="text-tx-3">(empty)</span>}
          </div>
          {overflowing && !expanded && (
            <div className="mt-1.5 flex flex-wrap items-center gap-x-3 text-micro text-tx-3">
              <span className={ok ? 'text-st-ok' : 'text-st-acting'}>{ok ? 'Read to the end' : 'Scroll to the end to enable Allow'}</span>
              <button type="button" onClick={() => setExpanded(true)} className="press text-st-idle underline underline-offset-2">Show the whole message</button>
            </div>
          )}
        </div>
      )}
      {odd > 0 && <p className="mt-1.5 text-micro text-st-acting">{odd} hidden or unusual character{odd === 1 ? '' : 's'} shown as markers.</p>}
      {preview.warning && <p className="mt-2 text-small text-st-attention">{preview.warning}</p>}
      <p className="mt-1.5 text-micro text-tx-3">Times are shown in your time zone ({userTimeZone() || 'local'}).</p>
    </div>
  )
}
