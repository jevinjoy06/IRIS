import { useId, useState } from 'react'
import { BTN } from '../views/parts'
import { CODE_LINES_STEP, MAX_CODE_LINES_SHOWN, codeLines, countHidden, oneLine, paragraph, riskList, tierInfo } from '../lib/workshop'

// Every string from the hub goes through lib/workshop.js (oneLine / paragraph / codeLines) and is rendered as a React text
// node. There is no raw-HTML path in this folder (test/workshop.test.mjs greps for it).

const TONE = {
  plain: 'border-[var(--line-strong)] text-tx-2',
  ok: 'border-st-ok text-st-ok',
  warn: 'border-st-acting text-st-acting',
  fail: 'border-st-fail text-st-fail',
  info: 'border-st-idle text-st-idle',
}

/** A status badge: a symbol plus words, with a border, so it never relies on colour alone (and survives forced colours). */
export function TierBadge({ tier }) {
  const t = tierInfo(tier)
  return (
    <span data-tier={tier} className={`inline-flex max-w-full items-center gap-1.5 rounded-full border-2 px-2.5 py-[1px] text-micro font-medium ${TONE[t.tone]}`}>
      <span aria-hidden="true">{t.mark}</span>
      <span>{t.label}</span>
    </span>
  )
}

export function RiskChips({ effective }) {
  const list = riskList(effective)
  if (!list.length) return <span className="text-small text-tx-3">No known risk</span>
  return (
    <ul className="flex flex-wrap gap-1.5" aria-label="What this tool could do if it misbehaved">
      {list.map((r) => (
        <li key={r.id} data-risk={r.id} className="rounded-full border-2 border-st-acting px-2.5 py-[1px] text-micro font-medium text-st-acting">
          <span aria-hidden="true">{'⚠'} </span>{r.label}
        </li>
      ))}
    </ul>
  )
}

/** "Explain this": one button, one inline paragraph, same wording everywhere. */
export function Explain({ text, label = 'Explain this' }) {
  const [open, setOpen] = useState(false)
  const id = useId()
  return (
    <span className="inline">
      <button type="button" className="press ml-2 rounded-ctl px-1.5 py-0.5 text-micro text-tx-3 underline underline-offset-2 hover:text-tx" aria-expanded={open} aria-controls={id} onClick={() => setOpen((o) => !o)}>{label}</button>
      {open && <span id={id} className="mt-1 block max-w-prose text-small leading-relaxed text-tx-2">{text}</span>}
    </span>
  )
}

export function Banner({ tone = 'warn', title, children, role }) {
  return (
    <div role={role} className={`rounded-card border-2 px-4 py-3 text-small leading-relaxed ${TONE[tone]} bg-ink-1`}>
      {title && <p className="font-medium text-tx [overflow-wrap:anywhere]">{title}</p>}
      <div className="[overflow-wrap:anywhere] text-tx-2">{children}</div>
    </div>
  )
}

/** Inert one-line text. */
export function Plain({ children, max = 400, className = '' }) {
  return <span dir="auto" className={`[overflow-wrap:anywhere] ${className}`}>{oneLine(children, max)}</span>
}

/** A paragraph of inert text; newlines kept. */
export function Para({ children, max = 2000, className = '' }) {
  return <p dir="auto" className={`whitespace-pre-line [overflow-wrap:anywhere] ${className}`}>{paragraph(children, max)}</p>
}

export function Section({ title, children, id }) {
  const h = useId()
  return (
    <section aria-labelledby={id || h} className="mt-6">
      <h4 id={id || h} className="text-small font-medium text-tx-2">{title}</h4>
      <div className="mt-2">{children}</div>
    </section>
  )
}

/**
 * Read-only code. Plain text only: line numbers are separate cells (not selectable text), hidden and direction-changing
 * characters are shown as \uXXXX escapes, and only a first page is drawn until "Show more".
 */
export function CodeView({ code, label = 'Code', initial = MAX_CODE_LINES_SHOWN, truncatedByHub = false }) {
  const [limit, setLimit] = useState(initial)
  const { lines, more, total, hidden } = codeLines(code, limit)
  if (!total) return <p className="text-small text-tx-3">There is no code to show.</p>
  return (
    <div>
      {hidden > 0 && (
        <p role="note" className="mb-2 rounded-ctl border-2 border-st-acting px-3 py-1.5 text-small text-st-acting">
          {hidden} hidden or direction-changing character{hidden === 1 ? '' : 's'} found. They are shown as \u escapes below. Be careful with this code.
        </p>
      )}
      <div role="region" aria-label={`${label}, read only, ${total} line${total === 1 ? '' : 's'}`} tabIndex={0} className="max-h-[28rem] overflow-auto rounded-card border border-[var(--line)] bg-ink-0 py-2 font-mono text-micro leading-relaxed" dir="ltr">
        {lines.map((l) => (
          <div key={l.n} className="flex min-w-0">
            <span aria-hidden="true" className="w-12 shrink-0 select-none pr-3 text-right text-tx-3 tnum">{l.n}</span>
            <span className="min-w-0 whitespace-pre-wrap [overflow-wrap:anywhere] text-tx">{l.text || ' '}</span>
          </div>
        ))}
      </div>
      <div className="mt-2 flex flex-wrap items-center gap-3 text-small text-tx-3">
        <span>{lines.length} of {total} line{total === 1 ? '' : 's'} shown</span>
        {more > 0 && <button type="button" className={BTN} onClick={() => setLimit((n) => n + CODE_LINES_STEP)}>Show more ({more} left)</button>}
        {truncatedByHub && more === 0 && <span>The hub cut this file short; export it to read all of it.</span>}
      </div>
    </div>
  )
}

/** A unified diff, as plain numbered text; added and removed lines carry + and - so colour is never the only cue. */
export function DiffView({ text, label = 'Changes' }) {
  const [limit, setLimit] = useState(MAX_CODE_LINES_SHOWN)
  const { lines, more, total, hidden } = codeLines(text, limit)
  if (!total) return <p className="text-small text-tx-3">No code changes against the previous version.</p>
  return (
    <div>
      {hidden > 0 && <p role="note" className="mb-2 text-small text-st-acting">{hidden} hidden character{hidden === 1 ? '' : 's'} shown as \u escapes.</p>}
      <div role="region" aria-label={`${label}, read only`} tabIndex={0} className="max-h-[22rem] overflow-auto rounded-card border border-[var(--line)] bg-ink-0 py-2 font-mono text-micro leading-relaxed" dir="ltr">
        {lines.map((l) => (
          <div key={l.n} className={`whitespace-pre-wrap px-3 [overflow-wrap:anywhere] ${l.text.startsWith('+') && !l.text.startsWith('+++') ? 'bg-st-ok/10 text-tx' : l.text.startsWith('-') && !l.text.startsWith('---') ? 'bg-st-fail/10 text-tx' : 'text-tx-2'}`}>{l.text || ' '}</div>
        ))}
      </div>
      {more > 0 && <button type="button" className={`${BTN} mt-2`} onClick={() => setLimit((n) => n + CODE_LINES_STEP)}>Show more ({more} left)</button>}
    </div>
  )
}

export { countHidden }
