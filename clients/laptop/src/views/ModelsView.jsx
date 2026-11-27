import { useApi } from '../lib/useApi'
import { useStore } from '../lib/store'
import { ollamaHealth } from '../lib/status'
import { normalize, fmtVram } from '../lib/models'
import { ViewHeader, Loading, RestNote, Empty, Chip, ErrorNote } from './parts'

const ROLE_NOTE = {
  fast: 'Triage, chit-chat, fact extraction',
  agent: 'Planning and tool use',
  vision: 'Reads screenshots and images',
  code: 'Writes scripts it will run',
}
function fmtExpiry(iso) {
  const t = Date.parse(iso)
  if (!t) return null
  const mins = Math.round((t - Date.now()) / 60000)
  if (mins < 1) return 'unloads soon'
  return mins < 60 ? `unloads in ${mins}m` : `unloads in ${Math.round(mins / 60)}h`
}

function ModelStatus({ m, reachable }) {
  if (m.loaded) return <Chip tone="ok">loaded</Chip>
  if (!reachable) return <Chip>unknown</Chip>
  if (m.installed) return <Chip tone="info">installed</Chip>
  return <Chip tone="fail">not installed</Chip>
}

// Degraded / stalled Ollama (from the hub's /status stall guard) with the exact fix text.
function OllamaStatus() {
  const health = useStore((s) => s.health.status)
  const o = ollamaHealth(health)
  if (o.level !== 'degraded') return null
  return (
    <div className="max-w-col px-8 pb-3">
      <div role="alert" className="rounded-card border border-st-acting/35 bg-st-acting/[0.05] px-4 py-3">
        <p className="text-body font-medium text-st-acting">{o.label}</p>
        {o.detail && <p className="mt-1 text-small text-tx-2">{o.detail}</p>}
        {o.fix && (
          <>
            <p className="mt-2 text-micro text-tx-3">How to fix it</p>
            <p className="mt-1 select-text font-mono text-micro leading-relaxed text-tx-2 [overflow-wrap:anywhere]">{o.fix}</p>
          </>
        )}
      </div>
    </div>
  )
}

export default function ModelsView() {
  const res = useApi('/api/models', { poll: 15000 })
  const m = normalize(res.data)

  return (
    <div className="h-full overflow-y-auto pb-10">
      <ViewHeader title="Models" note="Which local model fills each role, and whether it is ready." />
      {res.loading && !res.data ? (
        <Loading />
      ) : res.missing || res.error ? (
        <RestNote res={res} what="Model roles" />
      ) : !m || m.roles.length === 0 ? (
        <Empty title="No model roles reported" />
      ) : (
        <>
          <OllamaStatus />
          {!m.reachable && (
            <div className="max-w-col px-8 pb-3"><ErrorNote>Ollama is not reachable{m.error ? `: ${m.error}` : ''}. Load state is unknown.</ErrorNote></div>
          )}
          <ul className="max-w-col px-8">
            {m.roles.map((r) => (
              <li key={r.role} className="grid grid-cols-[120px_minmax(0,1fr)] items-baseline gap-x-6 border-t max-md:grid-cols-1 max-md:gap-y-2 border-[var(--line)] py-4">
                <div>
                  <p className="text-lead capitalize text-tx">{r.role}</p>
                  {ROLE_NOTE[r.role] && <p className="mt-0.5 text-micro text-tx-3">{ROLE_NOTE[r.role]}</p>}
                </div>
                {r.chain.length === 0 ? (
                  <p className="font-mono text-body text-tx-3">unassigned</p>
                ) : (
                  <ol className="min-w-0 space-y-2">
                    {r.inherited && <li className="text-micro text-tx-3">Not set; uses the Agent models.</li>}
                    {r.chain.map((c, i) => (
                      <li key={c.name} className="flex min-w-0 flex-wrap items-baseline gap-x-3 gap-y-1">
                        <span className="w-[68px] shrink-0 text-micro text-tx-3">{i === 0 ? 'Primary' : `Fallback ${i}`}</span>
                        <span className={`min-w-0 truncate font-mono text-body ${i === 0 ? 'text-tx' : 'text-tx-2'}`}>{c.name}</span>
                        <span className="ml-auto flex shrink-0 items-baseline gap-3">
                          {c.loaded && (
                            <span className="tnum text-micro text-tx-3">
                              {[fmtVram(c.loaded.vram) && `${fmtVram(c.loaded.vram)} VRAM`, fmtExpiry(c.loaded.expires_at)].filter(Boolean).join(' · ')}
                            </span>
                          )}
                          <ModelStatus m={c} reachable={m.reachable} />
                        </span>
                      </li>
                    ))}
                  </ol>
                )}
              </li>
            ))}
          </ul>
          <p className="mt-4 max-w-col px-8 text-micro text-tx-3">
            {m.installed.length} installed · {m.loaded.length} loaded
          </p>
        </>
      )}
    </div>
  )
}
