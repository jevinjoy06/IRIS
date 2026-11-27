// Owner skills (R2-15 K3): plain-words labels and the diff splitter for the Skills view.
const RISK = {
  none: ['Runs without asking', 'ok'],
  destructive: ['Asks first: can change or delete', 'warn'],
  outbound: ['Asks first: sends something out', 'warn'],
  spend: ['Asks first: can spend money', 'fail'],
}
// Unknown classes fail closed to the strictest wording.
export const riskLabel = (r) => (RISK[r] || RISK.destructive)[0]
export const riskTone = (r) => (RISK[r] || RISK.destructive)[1]

const STATUS = {
  approved: ['Approved', 'ok', 'Runs when you say its phrase.'],
  pending: ['Needs review', 'warn', 'Not running. Review it, then approve.'],
  disabled: ['Disabled', 'plain', 'Turned off. Enable it to use it again.'],
  blocked: ['Blocked', 'warn', 'Blocked while local-only mode is on.'],
  invalid: ['Invalid', 'fail', 'Cannot be approved until the file is fixed.'],
}
export const statusInfo = (s) => STATUS[s] || STATUS.invalid

// Unified diff text -> [{ kind: 'add'|'del'|'hunk'|'ctx', text }]. Headers (---/+++) are dropped.
export function diffLines(diff) {
  if (!diff) return []
  return diff.split('\n').filter((l, i, a) => !(l === '' && i === a.length - 1) && !/^(---|\+\+\+) /.test(l)).map((l) => {
    if (l.startsWith('@@')) return { kind: 'hunk', text: l }
    if (l.startsWith('+')) return { kind: 'add', text: l }
    if (l.startsWith('-')) return { kind: 'del', text: l }
    return { kind: 'ctx', text: l }
  })
}

export const canApprove = (skill, typed) => !!skill && skill.status !== 'invalid' && !!skill.sha256 && typed === skill.name
