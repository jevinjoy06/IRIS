import { useEffect, useMemo, useRef, useState } from 'react'
import { actions } from '../lib/store'
import { sanitizeForDisplay } from '../lib/util'
import { kindOf, sentenceFor, verbLabel, humanWhy } from '../lib/approval'
import { CARD_CLASS, CardHead, Sentence, Facts, RevChip, WhyNote, ExactDetails, Kbd } from './ApprovalParts'
import ConnectorPreview from './ConnectorPreview'
import { connectorPreview } from '../lib/preview'
import { batchPreview } from '../lib/batch'
import BatchConfirmCard from './BatchConfirmCard'
import PlanCard, { PlanDeviation } from './PlanCard'
import { parsePlan, planContext } from '../lib/plan'

// The one safety gate. Shows where it runs, how risky, why IRIS is asking and the FULL command,
// then Allow once / Allow for this task / Deny (keys Y / T / N; Esc denies). Allow is disabled until
// the whole command has been shown (see CommandBox); Deny is always available.
// Everything dynamic goes through sanitizeForDisplay or the CommandBox escaper.
function PlainConfirmCard({ c, compact = false, keysLive = true, armKey }) {
  // Allow needs the exact-arguments box AND (for connector writes) the readable preview body read to the end.
  const [cmdOk, setCmdOk] = useState(true)
  const [prevOk, setPrevOk] = useState(true)
  const reviewed = cmdOk && prevOk
  const preview = useMemo(() => connectorPreview(c), [c])
  const off = useMemo(() => planContext(c), [c])
  const ref = useRef(null)
  // Take focus so Y / T / N / Esc work without a click, unless the user is mid-sentence in a field.
  // Y and T are ignored for the first moments so a keystroke aimed at something else cannot approve.
  const armedAt = useRef(Date.now() + 700)
  useEffect(() => {
    const a = document.activeElement
    // never pull focus off another approval card: a Y aimed at that one must not land on this new one
    if (a?.closest?.('[role="alertdialog"]')) return
    if (!a || a === document.body || !/^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName)) ref.current?.focus({ preventScroll: true })
  }, [])
  // If the same request id is re-sent with different text, treat it as a brand-new prompt: re-arm the
  // Y / T delay (CommandBox re-measures the new text itself). What was approved must be what was shown.
  useEffect(() => {
    armedAt.current = Date.now() + 700
  }, [armKey, keysLive, c.requestId, c.command, c.reason, c.targetDevice, c.tool, c.risk, c.canScopeTask, c.foreverGated, c.undoable, JSON.stringify(c.preview ?? null)])
  const kind = kindOf(c)
  // In the Needs-you queue a click also waits out the arming delay (a card that slid under the pointer cannot be hit by a
  // double click aimed at the one above it); elsewhere clicks stay immediate.
  const allow = (scope) => reviewed && (armKey === undefined || Date.now() >= armedAt.current) && actions.respondToConfirmation(c.requestId, true, scope)
  return (
    <section
      ref={ref}
      role="alertdialog"
      aria-label="Approval needed"
      tabIndex={-1}
      onKeyDown={(e) => {
        if (e.metaKey || e.ctrlKey || e.altKey || e.repeat) return // a held key (auto-repeat) never answers
        if (e.target instanceof HTMLElement && e.target.getAttribute('aria-label') === 'Full command') {
          if (e.key.toLowerCase() === 'escape') actions.respondToConfirmation(c.requestId, false)
          return // arrows/PageDown scroll the command; letters do not approve from inside it
        }
        const k = e.key.toLowerCase()
        const armed = Date.now() >= armedAt.current
        if ((k === 'y' || k === 't') && !keysLive) return // queue: only the top card answers Y / T, so a card above the one you hold focus on can never be approved blind
        if (k === 'y') {
          e.preventDefault()
          if (armed) allow()
        } else if (k === 't' && c.canScopeTask) {
          e.preventDefault()
          if (armed) allow('task')
        } else if (k === 'n' || k === 'escape') {
          e.preventDefault()
          actions.respondToConfirmation(c.requestId, false)
        }
      }}
      className={CARD_CLASS(compact)}
    >
      <CardHead c={c} />
      {off && <PlanDeviation off={off} c={c} />}
      <Sentence compact={compact}>{sanitizeForDisplay(sentenceFor(c))}</Sentence>
      {preview && <ConnectorPreview preview={preview} onReviewed={setPrevOk} compact={compact} />}
      <Facts c={c} compact={compact} />
      <div className={`${compact ? 'mt-1.5' : 'mt-2'} flex flex-wrap items-center gap-2`}>
        <RevChip c={c} />
      </div>
      <WhyNote c={c} compact={compact} />
      <ExactDetails text={c.command} onReviewed={setCmdOk} compact={compact} caption={preview ? 'Exact arguments sent' : ''} reason={humanWhy(c) ? c.reason : ''} open={kind === 'command' || kind === 'other'} />
      <div className={`${compact ? 'mt-2' : 'mt-3'} flex items-center gap-2`}>
        <div className="ml-auto flex flex-wrap justify-end gap-2">
          <button
            onClick={() => actions.respondToConfirmation(c.requestId, false)}
            title="Deny (N or Esc)"
            className="press rounded-full border border-[var(--line-strong)] px-4 py-1.5 text-small text-tx-2 hover:text-tx hover:border-wash/30"
          >
            Deny<Kbd>N</Kbd>
          </button>
          {c.canScopeTask && (
            <button
              onClick={() => allow('task')}
              disabled={!reviewed}
              title="Allow this exact action again during this task (T)"
              className="press rounded-full border border-st-acting/40 px-4 py-1.5 text-small text-st-acting hover:bg-st-acting/10 disabled:cursor-not-allowed disabled:opacity-40"
            >
              Allow for this task<Kbd>T</Kbd>
            </button>
          )}
          <button
            onClick={() => allow()}
            disabled={!reviewed}
            title={reviewed ? `${verbLabel(c)} (Y)` : 'Review the whole command first'}
            className="press rounded-full bg-tx px-4 py-1.5 text-small font-medium text-ink-0 hover:opacity-90 disabled:cursor-not-allowed disabled:opacity-40"
          >
            {verbLabel(c)}<Kbd>Y</Kbd>
          </button>
        </div>
      </div>
    </section>
  )
}

// Batch requests (mail send / push, week plan) get ONE card with a tick box per row; everything else is the plain card.
export default function ConfirmCard({ c, compact = false, keysLive = true, armKey }) {
  const batch = useMemo(() => batchPreview(c), [c])
  const plan = useMemo(() => parsePlan(c), [c])
  if (plan) return <PlanCard c={c} plan={plan} compact={compact} armKey={armKey} />
  // An always-confirm call is never a batch: it gets the plain card (full summary, every time).
  return batch && !c.foreverGated ? <BatchConfirmCard c={c} batch={batch} compact={compact} keysLive={keysLive} armKey={armKey} /> : <PlainConfirmCard c={c} compact={compact} keysLive={keysLive} armKey={armKey} />
}
