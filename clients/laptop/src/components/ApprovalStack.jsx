import { useState } from 'react'
import { actions } from '../lib/store'
import { sanitizeForDisplay } from '../lib/util'
import { kindOf, KIND_LINE, sentenceFor, pillLabel } from '../lib/approval'
import ConfirmCard from './ConfirmCard'
import { stackLayout } from '../lib/approvalStack'

// First card expanded (every gate on it unchanged), the others one line each with Deny and Review. Approve exists only on
// an expanded card: the exact-details, must-scroll and arming rules cannot be skipped from a collapsed row.
export default function ApprovalStack({ confirmations, compact = true }) {
  const [focusId, setFocusId] = useState(null)
  const { stacked, open, rest } = stackLayout(confirmations, focusId)
  return (
    <>
      {stacked && (
        <p className="sticky top-0 z-10 bg-ink-1 px-1 py-0.5 text-small font-medium text-st-acting" data-testid="approval-count" role="status">
          {confirmations.length} waiting for you · {rest.length} more below
        </p>
      )}
      {open.map((c) => (
        <div key={c.requestId} className="max-w-prose-card">
          <ConfirmCard c={c} compact={compact} />
        </div>
      ))}
      {rest.length > 0 && (
        <ul className="max-w-prose-card space-y-1.5" aria-label="More approvals waiting" data-testid="approval-collapsed">
          {rest.map((c) => (
            <li key={c.requestId} className="flex items-center gap-2 rounded-ctl border border-st-acting/30 bg-ink-2 px-3 py-1.5 text-small" data-testid="approval-row">
              <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-st-acting" aria-hidden="true" />
              <span className="min-w-0 flex-1 truncate text-tx" title={sanitizeForDisplay(sentenceFor(c))}>
                <span className="font-medium text-st-acting">{KIND_LINE[kindOf(c)]}</span>
                <span className="text-tx-3"> · {sanitizeForDisplay(pillLabel(c) || c.command || '')}</span>
              </span>
              <button type="button" onClick={() => actions.respondToConfirmation(c.requestId, false)} className="press shrink-0 rounded-full border border-[var(--line-strong)] px-3 py-1 text-micro text-tx-2 hover:text-tx [@media(pointer:coarse)]:min-h-11">Deny</button>
              <button type="button" onClick={() => setFocusId(c.requestId)} className="press shrink-0 rounded-full border border-st-acting/40 px-3 py-1 text-micro text-st-acting hover:bg-st-acting/10 [@media(pointer:coarse)]:min-h-11">Review</button>
            </li>
          ))}
        </ul>
      )}
    </>
  )
}
