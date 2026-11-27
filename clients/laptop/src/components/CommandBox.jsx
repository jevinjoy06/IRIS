import { useEffect, useRef, useState } from 'react'
import { describeCommand, scrolledToEnd, canApprove, TOKEN_RE } from '../lib/approval'

// The command/args being approved, shown in full. Reports (via onReviewed) whether the
// user has seen all of it: always true when it fits; otherwise after scrolling to the
// end or choosing "Show full command". Non-printing characters are highlighted.
export default function CommandBox({ text, onReviewed, compact = false, caption = '' }) {
  const d = describeCommand(text)
  const ref = useRef(null)
  const [expanded, setExpanded] = useState(false)
  const [overflowing, setOverflowing] = useState(false)
  const [atEnd, setAtEnd] = useState(false)

  useEffect(() => {
    const el = ref.current
    if (!el) return
    const over = el.scrollHeight > el.clientHeight + 2
    setOverflowing(over)
    setAtEnd(!over || scrolledToEnd(el))
  }, [d.text, expanded])

  const ok = canApprove({ overflowing, expanded, atEnd })
  useEffect(() => {
    onReviewed?.(ok)
  }, [ok, onReviewed])

  const parts = d.text.split(TOKEN_RE)
  const showMeta = d.long || overflowing || d.odd > 0
  return (
    <div className={compact ? 'mt-2' : 'mt-3'}>
      {caption && <p className="mb-0.5 text-micro text-tx-3">{caption}</p>}
      <div
        ref={ref}
        tabIndex={0}
        aria-label="Full command"
        onScroll={(e) => setAtEnd(scrolledToEnd(e.currentTarget))}
        className={`${expanded ? '' : compact ? 'max-h-32' : 'max-h-56'} overflow-y-auto whitespace-pre-wrap rounded-ctl bg-ink-0/70 px-3 py-2 font-mono text-small leading-relaxed text-tx-2 [overflow-wrap:anywhere]`}
      >
        {parts.map((p, i) =>
          i % 2 === 1 ? (
            <mark key={i} className="rounded-sm bg-st-acting/25 px-0.5 text-st-acting">{p}</mark>
          ) : (
            p
          ),
        )}
      </div>
      {showMeta && (
        <div className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1 text-micro text-tx-3">
          <span className="tnum">{d.chars} chars · {d.lines} line{d.lines === 1 ? '' : 's'}</span>
          {d.odd > 0 && <span className="text-st-acting">{d.odd} hidden or unusual character{d.odd === 1 ? '' : 's'} shown as markers</span>}
          {overflowing && !expanded && (
            <>
              <span className={ok ? 'text-st-ok' : 'text-st-acting'}>{ok ? 'Reviewed to the end' : 'Scroll to the end to enable Allow'}</span>
              <button type="button" onClick={() => setExpanded(true)} className="press text-st-idle underline underline-offset-2">Show full command</button>
            </>
          )}
        </div>
      )}
    </div>
  )
}
