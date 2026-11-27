import { useState } from 'react'
import { normalizeFactsUsed, chipLabel } from '../lib/memoryChip'
import { sanitizeText } from '../lib/util'

// "I had these in mind": shown under an answer only when the hub reports facts it used. Forget is an explicit click.
export default function MemoryChip({ factsUsed, onForget, defaultOpen = false }) {
  const facts = normalizeFactsUsed(factsUsed)
  const [open, setOpen] = useState(defaultOpen)
  if (facts.length === 0) return null
  return (
    <div className="mt-1" data-testid="memory-chip">
      <button
        type="button"
        onClick={() => setOpen((o) => !o)}
        aria-expanded={open}
        className="press rounded-full border border-[var(--line)] px-2 py-0.5 text-micro text-tx-3 hover:text-tx"
      >
        {chipLabel(facts.length)}
      </button>
      {open && (
        <ul className="mt-1.5 space-y-1.5" aria-label="Facts IRIS had in mind">
          {facts.map((f) => (
            <li key={f.id} className="flex items-start gap-2 text-small">
              <span className="min-w-0 flex-1">
                <span className="text-tx [overflow-wrap:anywhere]">{sanitizeText(f.text)}</span>
                {f.provenance && <span className="ml-1.5 text-micro text-tx-3">{sanitizeText(f.provenance)}</span>}
              </span>
              <button type="button" onClick={() => onForget?.(f.id)} aria-label={`Forget: ${f.text}`} className="press shrink-0 text-micro text-tx-3 hover:text-tx">
                Forget
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}
