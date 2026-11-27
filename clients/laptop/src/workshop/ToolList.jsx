import { Plain, RiskChips, TierBadge } from './parts'
import { oneLine } from '../lib/workshop'

/** One row per tool. The name (a hub-checked identifier) is the heading; IRIS's own words are shown as a quoted line. */
export default function ToolList({ tools, onOpen }) {
  if (!tools.length) return <p className="text-small text-tx-3">No tools yet. When IRIS writes one, or you import one, it shows up here.</p>
  return (
    <ul className="space-y-2" aria-label="Forged tools" data-testid="tool-list">
      {tools.map((t) => (
        <li key={`${t.name}:${t.hash}`} className="rounded-card border border-[var(--line)] bg-ink-1 p-3">
          <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
            <button type="button" className="press min-w-0 max-w-full rounded-ctl text-left text-body font-medium text-tx underline-offset-2 hover:underline [overflow-wrap:anywhere]" onClick={() => onOpen(t.name, t.hash)} aria-label={`Open ${oneLine(t.name, 64)}`}>
              <Plain max={64}>{t.name}</Plain>
            </button>
            <TierBadge tier={t.tier} />
          </div>
          {t.summary ? <p className="mt-1 text-small text-tx-2"><span className="text-tx-3">IRIS says: </span><Plain max={240}>{t.summary}</Plain></p> : null}
          <div className="mt-2"><RiskChips effective={t.effective_risk} /></div>
        </li>
      ))}
    </ul>
  )
}
