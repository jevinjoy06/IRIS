// More than this many pending approvals collapse into a stack so the conversation is not pushed off screen.
export const STACK_AFTER = 2

// Pure: which cards are expanded and which are one-liners. `focusId` (a row the owner chose to review) is promoted.
export function stackLayout(confirmations, focusId = null) {
  const list = Array.isArray(confirmations) ? confirmations : []
  if (list.length <= STACK_AFTER) return { stacked: false, open: list, rest: [] }
  const top = list.find((c) => c.requestId === focusId) || list[0]
  return { stacked: true, open: [top], rest: list.filter((c) => c !== top) }
}
