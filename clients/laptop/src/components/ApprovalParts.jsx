import { useEffect, useState } from 'react'
import { sanitizeForDisplay, RISK_COPY } from '../lib/util'
import { describeCommand, kindOf, KIND_LINE, factsFor, reversibility, whyLine, untrustedNote, pillLabel, humanWhy, sentenceFor } from '../lib/approval'
import CommandBox from './CommandBox'
import Icon from './Icon'

// Presentation pieces shared by the plain and batch approval cards (r7 section 5.2). Pure display: every gate
// (arming, Y/T/N/Esc, must-scroll, scope) stays in ConfirmCard / BatchConfirmCard. Amber = a decision is waiting;
// red is only for "can't undo" (the chip carries words, never colour alone).

const REV_TONE = {
  undo: 'border-st-ok/35 text-st-ok',
  no: 'border-st-fail/40 text-st-fail',
  unknown: 'border-[var(--line-strong)] text-tx-2',
  readonly: 'border-[var(--line-strong)] text-tx-2',
}

export const CARD_CLASS = (compact) =>
  `rise w-full rounded-card border border-st-acting/35 bg-ink-2 ${compact ? 'p-3' : 'p-4 shadow-raise'}`

export function CardHead({ c, line }) {
  const kind = kindOf(c)
  const pill = pillLabel(c)
  const risk = pill ? sanitizeForDisplay(pill) : c.risk && RISK_COPY[c.risk] ? RISK_COPY[c.risk] : c.risk ? sanitizeForDisplay(String(c.risk)) : null
  return (
    <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-small">
      <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-st-acting" aria-hidden />
      <span className="font-medium text-st-acting">{line || KIND_LINE[kind]}</span>
      <span className="min-w-0 truncate text-micro text-tx-3">
        on <span className="font-mono text-tx-2">{sanitizeForDisplay(c.targetDevice) || 'this device'}</span>
      </span>
      {risk && <span className="ml-auto rounded-full border border-st-acting/30 px-2 py-0.5 text-micro text-st-acting">{risk}</span>}
    </div>
  )
}

export function Sentence({ children, compact }) {
  return <p className={`${compact ? 'mt-2' : 'mt-2.5'} text-lead leading-snug text-tx [overflow-wrap:anywhere]`}>{children}</p>
}

export function Facts({ c, compact }) {
  const rows = factsFor(c)
  if (!rows.length) return null
  return (
    <dl data-testid="approval-facts" className={`${compact ? 'mt-1.5' : 'mt-2'} space-y-0.5`}>
      {rows.map(([k, v]) => (
        <div key={k} className="grid grid-cols-[4.5rem_1fr] gap-x-3 text-small">
          <dt className="text-tx-3">{k}</dt>
          <dd className="min-w-0 text-tx [overflow-wrap:anywhere]">{sanitizeForDisplay(v)}</dd>
        </div>
      ))}
    </dl>
  )
}

export function RevChip({ c }) {
  const r = reversibility(c)
  return (
    <span data-testid="reversibility" data-level={r.level} className={`inline-flex max-w-full items-center gap-1 rounded-full border px-2 py-0.5 text-micro ${REV_TONE[r.level]}`}>
      <Icon name={r.level === 'undo' ? 'retry' : r.level === 'readonly' ? 'check' : 'alert'} size={12} />
      <span className="[overflow-wrap:anywhere]">{r.label}</span>
    </span>
  )
}

export function WhyNote({ c, compact }) {
  // The hub's plain-words line (why_human) when it sent one; otherwise today's text. Display only: the gate never reads it.
  const headline = humanWhy(c) && sentenceFor(c) // when the headline already IS the plain line, do not repeat it in a box
  const note = untrustedNote(c)   // always shown when the task read outside content (never hidden by a human line)
  return (
    <div className={`${compact ? 'mt-1.5' : 'mt-2'} space-y-1`}>
      {whyLine(c) && <p className="text-micro text-tx-3">{whyLine(c)}</p>}
      {c?.whyHuman && c.whyHuman !== headline && <p data-testid="why-human" className="rounded-ctl border border-st-acting/30 bg-st-acting/10 px-2.5 py-1.5 text-small text-st-acting">{c.whyHuman}</p>}
      {note && <p data-testid="untrusted-note" className="rounded-ctl border border-st-acting/30 bg-st-acting/10 px-2.5 py-1.5 text-small text-st-acting">{note}</p>}
    </div>
  )
}

// "Exact details": the full text, mono, still behind the must-scroll rule. A long text is always open (the rule needs it
// visible); a short one starts folded unless it IS the content (shell commands). Closed + short = nothing to scroll.
export function ExactDetails({ text, onReviewed, compact, caption = '', open: openByDefault = false, reason = '' }) {
  const long = describeCommand(text).long
  const [open, setOpen] = useState(openByDefault)
  const shown = open || long
  useEffect(() => {
    if (!shown) onReviewed?.(true)
  }, [shown, onReviewed])
  return (
    <div className={compact ? 'mt-2' : 'mt-3'}>
      {!long && (
        <button type="button" onClick={() => setOpen((o) => !o)} aria-expanded={open} className="press flex items-center gap-1 text-small text-tx-2 hover:text-tx">
          <Icon name="chevron" size={12} className={open ? 'rotate-90' : ''} />
          Exact details
        </button>
      )}
      {shown && <CommandBox text={text} onReviewed={onReviewed} compact={compact} caption={caption || (long ? 'Exact details (read to the end to allow)' : '')} />}
      {shown && reason && <p data-testid="exact-reason" className="mt-1.5 text-micro text-tx-3 [overflow-wrap:anywhere]">Why the gate asked: <span className="font-mono text-tx-2">{sanitizeForDisplay(reason)}</span></p>}
    </div>
  )
}

export function Kbd({ children }) {
  return <kbd aria-hidden className="ml-1.5 rounded border border-[var(--line-strong)] px-1 font-mono text-micro text-tx-3 max-md:hidden">{children}</kbd>
}
