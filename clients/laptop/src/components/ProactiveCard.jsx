import { useEffect, useState } from 'react'
import { actions } from '../lib/store'
import CommandBox from './CommandBox'
import ConnectorPreview from './ConnectorPreview'
import { connectorPreview } from '../lib/preview'
import Icon from './Icon'
import { sanitizeForDisplay, sanitizeText } from '../lib/util'
import { openAllowed } from '../lib/cards'

const LEVEL = {
  info: { dot: 'bg-st-idle', label: 'FYI' },
  suggest: { dot: 'bg-st-thinking', label: 'Suggestion' },
  warn: { dot: 'bg-st-acting', label: 'Heads up' },
}

export default function ProactiveCard({ card, live = true, showWhy = true }) {
  const lv = LEVEL[card.level] || LEVEL.info
  // Unattended-task confirmations: the body is the command awaiting approval,
  // so it gets the same anti-spoofing treatment as the in-chat ConfirmCard.
  const isConfirm = card.kind === 'confirmation'
  const [cmdOk, setCmdOk] = useState(true)
  const [prevOk, setPrevOk] = useState(true)
  // Same arming delay as the approval card: an approve click that lands before the card has been on screen for 700 ms
  // (or after its contents changed) does nothing.
  const [armed, setArmed] = useState(!isConfirm)
  useEffect(() => {
    if (!isConfirm) return
    setArmed(false)
    const t = setTimeout(() => setArmed(true), 700)
    return () => clearTimeout(t)
  }, [isConfirm, card.id, card.title, card.body, card.tool])
  const reviewed = cmdOk && prevOk && armed
  const preview = isConfirm ? connectorPreview({ tool: card.tool, preview: card.preview, command: card.body }) : null
  const [why, setWhy] = useState(false)
  // Links are only offered for allow-listed hosts; any other 'open' action is shown as plain text.
  const shown = (card.actions || []).filter((a) => !a.url || openAllowed(a.url))
  const textLinks = (card.actions || []).filter((a) => a.url && !openAllowed(a.url))
  return (
    <article className={`${live ? 'rise' : ''} relative w-full rounded-card border border-[var(--line)] bg-ink-2 p-4`}>
      <div className="flex items-center gap-2 pr-6 text-small text-tx-3">
        <span className={`h-1.5 w-1.5 rounded-full ${lv.dot}`} />
        <span>{lv.label}</span>
      </div>
      <h3 className="mt-1.5 text-lead font-medium leading-snug text-tx [overflow-wrap:anywhere]">{(isConfirm ? sanitizeForDisplay : sanitizeText)(String(card.title))}</h3>
      {card.reason && (
        <p className="mt-2 text-lead text-tx-2 [overflow-wrap:anywhere]">Because {(isConfirm ? sanitizeForDisplay : sanitizeText)(String(card.reason)).replace(/^because\s+/i, '')}</p>
      )}
      {card.body && isConfirm ? (
        <>
          {preview && <ConnectorPreview preview={preview} onReviewed={setPrevOk} compact />}
          <CommandBox text={String(card.body)} onReviewed={setCmdOk} compact caption={preview ? 'Exact arguments sent' : ''} />
        </>
      ) : (
        card.body && <p className="mt-1 whitespace-pre-line text-body leading-relaxed text-tx-2 [overflow-wrap:anywhere]">{sanitizeText(String(card.body))}</p>
      )}
      {live && shown.length > 0 && (
        <div className="mt-3 flex flex-wrap gap-2">
          {shown.map((a, i) => (
            <button
              key={a.id}
              onClick={() => actions.proactiveAction(card.id, a.id)}
              disabled={isConfirm && a.id !== 'deny' && !reviewed}
              title={isConfirm && a.id !== 'deny' && !reviewed ? (armed ? 'Review the whole command first' : 'Read it first') : undefined}
              className={`press disabled:cursor-not-allowed disabled:opacity-40 rounded-full px-3.5 py-1.5 text-small ${
                i === 0
                  ? 'bg-tx text-ink-0 font-medium hover:opacity-90'
                  : 'border border-[var(--line-strong)] text-tx-2 hover:text-tx hover:border-wash/30'
              }`}
            >
              {a.label}
            </button>
          ))}
        </div>
      )}
      {textLinks.map((a) => (
        <p key={a.id} className="mt-1 text-micro text-tx-3 [overflow-wrap:anywhere]">{sanitizeText(a.label)}: {sanitizeText(String(a.url))}</p>
      ))}
      {live && card.play && (
        <div className="mt-3 flex flex-wrap items-center gap-1 text-micro text-tx-3" data-testid="nudge-feedback">
          {showWhy && <button onClick={() => setWhy((v) => !v)} aria-expanded={why} className="press rounded-full px-2.5 py-1 hover:text-tx">Why am I seeing this?</button>}
          <button onClick={() => actions.nudgeFeedback(card, 'less')} className="press rounded-full px-2.5 py-1 hover:text-tx">Less of this</button>
          <button onClick={() => actions.nudgeFeedback(card, 'never')} className="press rounded-full px-2.5 py-1 hover:text-tx">Never</button>
        </div>
      )}
      {live && card.play && why && (
        <p className="mt-1 rounded-ctl bg-ink-1 px-3 py-2 text-small leading-relaxed text-tx-2" data-testid="card-why">
          {sanitizeText(String(card.why || card.reason || 'IRIS did not record a reason for this one.'))}
        </p>
      )}
      {!live && card.handled && <p className="mt-2 text-micro text-tx-3">Chosen: {card.actions?.find((a) => a.id === card.handled)?.label || card.handled}</p>}
      {live && (
        <button
          onClick={() => (isConfirm ? actions.proactiveAction(card.id, 'deny') : actions.dismissCard(card.id))}
          className="press absolute right-2 top-2 grid h-7 w-7 place-items-center rounded-full text-tx-3 hover:text-tx"
          aria-label={isConfirm ? 'Close and deny' : 'Dismiss'}
        >
          <Icon name="x" size={14} />
        </button>
      )}
    </article>
  )
}
