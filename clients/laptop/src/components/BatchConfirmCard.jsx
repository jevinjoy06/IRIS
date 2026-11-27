import { useEffect, useRef, useState } from 'react'
import { actions } from '../lib/store'
import { sanitizeForDisplay } from '../lib/util'
import { showText, showAddress } from '../lib/preview'
import { allowLabel, batchFingerprint, tickedIds, toggled } from '../lib/batch'
import { CARD_CLASS, CardHead, Sentence, RevChip, WhyNote, ExactDetails, Kbd } from './ApprovalParts'

// One approval card for a whole batch (mail send / push, week plan). Every row is shown in full with its own tick
// box (all ticked to start); the answer names the ticked rows, so an unticked row is never sent. Allow stays off
// until the exact-arguments box has been read to the end, and with nothing ticked there is nothing to allow.
// Deny is always available (button, N, Esc). Everything dynamic goes through showText / sanitizeForDisplay.
export default function BatchConfirmCard({ c, batch, compact = false, keysLive = true, armKey }) {
  const [off, setOff] = useState(() => new Set())
  const [cmdOk, setCmdOk] = useState(true)
  const ref = useRef(null)
  const armedAt = useRef(Date.now() + 700)
  useEffect(() => {
    const a = document.activeElement
    // never pull focus off another approval card: a Y aimed at that one must not land on this new one
    if (a?.closest?.('[role="alertdialog"]')) return
    if (!a || a === document.body || !/^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName)) ref.current?.focus({ preventScroll: true })
  }, [])
  useEffect(() => {
    armedAt.current = Date.now() + 700
  }, [armKey, keysLive, c.requestId, c.command, c.reason, c.targetDevice, c.tool, c.risk, c.canScopeTask, c.foreverGated, c.undoable, JSON.stringify(c.preview ?? null)])

  // Different rows under the same request id are a new prompt: ticks start over (they can only ever narrow what is shown now).
  const rowsSig = batchFingerprint(batch)
  const lastRows = useRef(rowsSig)
  useEffect(() => {
    if (lastRows.current === rowsSig) return
    lastRows.current = rowsSig
    setOff(new Set())
    armedAt.current = Date.now() + 700
  }, [rowsSig])
  const ids = tickedIds(batch.rows, off)
  const canAllow = cmdOk && ids.length > 0 && !batch.truncated
  const deny = () => actions.respondToConfirmation(c.requestId, false)
  const allow = () => canAllow && (armKey === undefined || Date.now() >= armedAt.current) && actions.respondToConfirmation(c.requestId, true, 'once', ids)

  return (
    <section
      ref={ref}
      role="alertdialog"
      aria-label="Approval needed"
      tabIndex={-1}
      data-testid="batch-confirm"
      onKeyDown={(e) => {
        if (e.metaKey || e.ctrlKey || e.altKey || e.repeat) return // a held key (auto-repeat) never answers
        const t = e.target
        if (t instanceof HTMLElement && (t.getAttribute('aria-label') === 'Full command' || t.tagName === 'INPUT')) {
          if (e.key.toLowerCase() === 'escape') deny()
          return // typing/space in a tick box or scrolling the command never approves
        }
        const k = e.key.toLowerCase()
        if (k === 'y' && !keysLive) return // queue: only the top card answers Y
        if (k === 'y') {
          e.preventDefault()
          if (Date.now() >= armedAt.current) allow()
        } else if (k === 'n' || k === 'escape') {
          e.preventDefault()
          deny()
        }
      }}
      className={CARD_CLASS(compact)}
    >
      <CardHead c={c} line={batch.kind === 'mail_batch' ? 'Wants to send several messages' : 'Wants to make several changes'} />
      {c.reason && <Sentence compact={compact}>{sanitizeForDisplay(c.reason)}</Sentence>}
      <div className="mt-2 flex flex-wrap items-center gap-2"><RevChip c={c} /></div>
      <WhyNote c={c} compact={compact} />
      <p className="mt-2 text-micro text-tx-3">Untick anything you do not want. Only ticked rows go.</p>
      <ul className="mt-1.5 space-y-2" aria-label="Batch rows">
        {batch.rows.map((r) => {
          const on = !off.has(r.id)
          const body = showText(r.body, { multiline: true })
          return (
            <li key={r.id} data-testid="batch-row" className={`rounded-ctl border border-[var(--line)] bg-ink-0/50 px-3 py-2 ${on ? '' : 'opacity-50'}`}>
              <label className="flex cursor-pointer items-start gap-2.5">
                <input
                  type="checkbox"
                  checked={on}
                  onChange={() => setOff((s) => toggled(s, r.id))}
                  className="mt-1 h-4 w-4 shrink-0 accent-current"
                  aria-label={`Include: ${showText(r.title).text}`}
                />
                <span className="min-w-0 flex-1">
                  <span className="block text-micro text-tx-3">
                    {showText(r.tag).text}
                    {r.hash && <span className="ml-2 font-mono normal-case tracking-normal">#{r.hash}</span>}
                  </span>
                  <dl className="mt-1 space-y-0.5">
                    {r.lines.map((l) => (
                      <div key={l.label} className="grid grid-cols-[4.5rem_1fr] gap-x-3 text-small">
                        <dt className="text-tx-3">{l.label}</dt>
                        <dd className="min-w-0 text-tx [overflow-wrap:anywhere]">{(/^(to|cc|bcc)$/i.test(l.label) ? showAddress(l.value) : showText(l.value)).text}</dd>
                      </div>
                    ))}
                  </dl>
                  {r.note && <span className="mt-1 block text-micro text-st-acting">{sanitizeForDisplay(r.note)}</span>}
                </span>
              </label>
              {r.body && (
                <div
                  tabIndex={0}
                  aria-label="Message"
                  className={`${compact ? 'max-h-24' : 'max-h-36'} mt-1.5 overflow-y-auto whitespace-pre-wrap rounded-ctl bg-ink-0/70 px-3 py-2 text-small leading-relaxed text-tx [overflow-wrap:anywhere]`}
                >
                  {body.text}
                </div>
              )}
            </li>
          )
        })}
      </ul>
      {batch.truncated && <p className="mt-1 text-micro text-st-acting">Only the first rows are shown, so this cannot be approved. Deny it and ask for a smaller batch.</p>}
      <ExactDetails text={c.command} onReviewed={setCmdOk} compact={compact} caption="Exact arguments sent" />
      <div className={`${compact ? 'mt-2' : 'mt-3'} flex items-center gap-2`}>
        <div className="ml-auto flex flex-wrap justify-end gap-2">
          <button
            onClick={deny}
            className="press rounded-full border border-[var(--line-strong)] px-4 py-1.5 text-small text-tx-2 hover:text-tx hover:border-wash/30"
          >
            Deny<Kbd>N</Kbd>
          </button>
          <button
            onClick={allow}
            disabled={!canAllow}
            title={canAllow ? 'Allow the ticked rows (Y)' : ids.length ? 'Review the whole command first' : 'Tick at least one row'}
            className="press rounded-full bg-tx px-4 py-1.5 text-small font-medium text-ink-0 hover:opacity-90 disabled:cursor-not-allowed disabled:opacity-40"
          >
            {allowLabel(batch, ids.length, batch.rows.length)}<Kbd>Y</Kbd>
          </button>
        </div>
      </div>
    </section>
  )
}
