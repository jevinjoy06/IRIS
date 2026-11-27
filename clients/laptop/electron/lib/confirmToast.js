'use strict'
// R3-02a: Approve/Deny actions on the OS notification for a pending confirmation card.
// Only ever offered for ONE pending card of an allow-listed (ordinary) risk class; anything else (destructive,
// outbound, spend, unknown, or flagged forever-gated) gets no toast actions and must be answered on the full card.

const TOAST_RISKS = new Set(['none', 'low', 'medium'])

function clip(v, n) {
  return String(v ?? '').replace(/[\u0000-\u001f\u007f]+/g, ' ').slice(0, n)
}

function toastActionsAllowed({ risk, pendingCount, foreverGated } = {}) {
  if (pendingCount !== 1) return false
  if (foreverGated === true) return false
  return typeof risk === 'string' && TOAST_RISKS.has(risk)
}

// Never put the raw command/body in an OS notification (it shows on the lock screen): tool + risk only.
function buildToast(card) {
  const actions = toastActionsAllowed(card)
  return {
    title: 'IRIS needs your OK',
    body: clip(card?.tool || 'An action', 60) + (card?.risk ? ` (${clip(card.risk, 20)})` : ''),
    requestId: clip(card?.requestId, 100),
    actions: actions ? [{ type: 'button', text: 'Approve' }, { type: 'button', text: 'Deny' }] : [],
  }
}

// Map a toast action index to an answer; anything unexpected is a deny (fail closed).
function answerForAction(index, toast) {
  return { requestId: toast.requestId, approved: toast.actions.length === 2 && index === 0 }
}

module.exports = { toastActionsAllowed, buildToast, answerForAction, TOAST_RISKS }
