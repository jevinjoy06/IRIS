import { actions } from '../lib/store'
import { sanitizeForDisplay } from '../lib/util'
import { waitingLine } from '../lib/nav'

// One amber line under the window bar on views that are not Today, Ask or Needs you (r7 section 2.1): pending approvals
// no longer push every view down. It is a pointer, not a decision surface: Allow/Deny only exist on the card itself
// (Needs you, or inline on Today and Ask), so every safety rule on the card is untouched.
export default function ApprovalBar({ confirmations, deviceRequests, className = '' }) {
  const w = waitingLine(confirmations, deviceRequests)
  if (!w) return null
  return (
    <div data-testid="approval-bar" className={`shrink-0 px-8 pb-2 ${className}`}>
      <div className="flex min-h-[40px] items-center gap-3 rounded-ctl border border-attn/40 bg-ink-alert px-3 py-1.5 text-small">
        <span className="h-2 w-2 shrink-0 rounded-full bg-attn" aria-hidden="true" />
        <p className="min-w-0 flex-1 truncate text-tx">
          <span className="font-medium text-attn">IRIS is waiting for you: </span>
          {sanitizeForDisplay(w.what)}
          {w.count > 1 && <span className="text-tx-3 tnum"> (+{w.count - 1} more)</span>}
        </p>
        <button onClick={() => actions.setView('needs')} className="press hov shrink-0 rounded-full border border-attn/40 px-3 py-1 text-small font-medium text-attn [@media(pointer:coarse)]:min-h-11">
          Review
        </button>
      </div>
    </div>
  )
}
