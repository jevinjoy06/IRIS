import { actions } from '../lib/store'
import { useApi } from '../lib/useApi'
import { normalizeConnectors, summarize } from '../lib/connectors'
import { Chip, BTN } from './parts'

// Compact entry in Settings: a one-line state and a button to the full Connections view.
export default function ConnectionsSummary() {
  const res = useApi('/api/connectors', { poll: 10000 })
  const { localOnly, connectors } = normalizeConnectors(res.data)
  const sum = summarize(connectors)
  return (
    <section data-setting="Connections" aria-label="Connections" className="mt-6 border-t border-[var(--line)] pt-5">
      <div className="flex items-center gap-4">
        <div className="min-w-0 flex-1">
          <h3 className="text-lead text-tx">Connections</h3>
          <p className="mt-1 max-w-[56ch] text-small leading-relaxed text-tx-3">
            Google, Microsoft 365, GitHub and other accounts: what IRIS may read or change, and where the data goes.
          </p>
          <p className="mt-2 flex flex-wrap items-center gap-2 text-small text-tx-2" data-testid="connections-summary">
            {res.missing ? 'Not available on this hub yet.' : res.loading ? 'Checking...' : res.error ? res.error : `${sum.connected} of ${sum.total} connected`}
            {sum.attention > 0 && <Chip tone="warn">{sum.attention} need attention</Chip>}
            {localOnly && <Chip tone="info">local-only</Chip>}
          </p>
        </div>
        <button className={BTN} onClick={() => actions.goto('connections')}>Open Connections</button>
      </div>
    </section>
  )
}
