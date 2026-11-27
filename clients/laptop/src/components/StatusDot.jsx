import { actions, useStore } from '../lib/store'
import { dotState, sideDown } from '../lib/healthDot'
import { useApi } from '../lib/useApi'
import { useHealthIssues } from './HealthBanner'

const COLOR = { ok: 'bg-st-ok', warn: 'bg-st-acting', bad: 'bg-st-fail', idle: 'bg-tx-3' }

// One dot plus one word, so the state is never carried by colour alone. Opens Help, where "Check IRIS" explains it.
export default function StatusDot() {
  const connected = useStore((s) => s.connected)
  const { issues } = useHealthIssues()
  const health = useApi('/api/health', { poll: 30000, enabled: connected })
  const summary = health.data && !health.missing ? health.data : null
  const s = dotState({ connected, issues, summary })
  const side = sideDown({ connected, summary })
  return (
    <button
      type="button"
      onClick={() => actions.setView('help')}
      title={`${side ? side.text : s.words} Open Help.`}
      aria-label={`IRIS status: ${s.label}. ${side ? side.text : s.words} Opens Help.`}
      data-testid="status-dot"
      data-state={s.id}
      className="press hov inline-flex items-center gap-1.5 rounded-full px-2 py-1 text-micro text-tx-2"
    >
      <span aria-hidden="true" className={`h-2 w-2 rounded-full ${COLOR[s.tone]}`} />
      <span>{s.label}</span>
    </button>
  )
}
