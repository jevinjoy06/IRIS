import { useState } from 'react'
import { api } from '../lib/rest'
import { useApi } from '../lib/useApi'
import { gatingLabel, gatingTone, normalizeMcp, statusTone, toolSummary, trustLabel } from '../lib/mcp'
import { Chip, Switch, BTN } from './parts'

function ServerRow({ server, onChange }) {
  const [open, setOpen] = useState(false)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')

  const run = async (path, method, body) => {
    setBusy(true)
    setErr('')
    const r = await api(path, { method, body })
    setBusy(false)
    if (!r.ok) setErr(r.missing ? 'This hub has no MCP support.' : r.error || 'Request failed')
    onChange()
  }

  return (
    <div className="border-t border-[var(--line)] py-4" data-testid={`mcp-server-${server.name}`}>
      <div className="flex items-center gap-4">
        <button className="min-w-0 flex-1 text-left" onClick={() => setOpen((o) => !o)} aria-expanded={open}>
          <span className="flex flex-wrap items-center gap-2">
            <span className="font-mono text-body text-tx">{server.name}</span>
            <Chip tone={statusTone(server.status)}>{server.status}</Chip>
            <Chip>{server.transport}</Chip>
            <Chip tone={server.trust === 'trusted-readonly' ? 'info' : 'plain'}>{trustLabel(server.trust)}</Chip>
          </span>
          <span className="mt-1 block text-small text-tx-3">
            {server.status === 'connected' ? toolSummary(server) : server.status === 'disabled' ? 'Switched off' : server.status === 'connecting' ? 'Connecting…' : 'Not connected'}
          </span>
        </button>
        {server.status === 'failed' && (
          <button className={BTN} disabled={busy} onClick={() => run(`/api/mcp/${encodeURIComponent(server.name)}/reconnect`, 'POST')}>
            Reconnect
          </button>
        )}
        <Switch on={server.enabled} disabled={busy} label={`Enable ${server.name}`} onChange={(v) => run(`/api/mcp/${encodeURIComponent(server.name)}`, 'PATCH', { enabled: v })} />
      </div>
      {server.lastError && server.status !== 'connected' && server.status !== 'disabled' && (
        <p className="mt-2 break-words font-mono text-micro leading-relaxed text-st-fail">{server.lastError}</p>
      )}
      {err && <p className="mt-2 text-small text-st-fail">{err}</p>}
      {open && server.tools.length > 0 && (
        <ul className="mt-3 space-y-1.5">
          {server.tools.map((t) => (
            <li key={t.name} className="flex items-center gap-3 text-small">
              <span className="min-w-0 flex-1 truncate font-mono text-tx-2" title={t.name}>{t.raw_name}</span>
              <Chip tone={gatingTone(t.gating)}>{gatingLabel(t.gating)}</Chip>
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}

export default function McpSection() {
  const res = useApi('/api/mcp', { poll: 4000 })
  if (res.missing) return null // older hub without MCP: show nothing
  const mcp = normalizeMcp(res.data)

  return (
    <section data-setting="Integrations (MCP)" className="mt-6 border-t border-[var(--line)] pt-5" aria-label="Integrations (MCP)">
      <div className="flex items-center gap-4">
        <div className="min-w-0 flex-1">
          <h3 className="text-lead text-tx">Integrations (MCP)</h3>
          <p className="mt-1 max-w-[56ch] text-small leading-relaxed text-tx-3">
            Tools from external servers set up in hub/mcp.json. Anything marked <em>asks</em> needs your approval every time; their replies are never treated as instructions.
          </p>
        </div>
        <Switch
          on={mcp.enabled}
          label="Enable MCP integrations"
          onChange={async (v) => { await api('/api/mcp', { method: 'PATCH', body: { enabled: v } }); res.reload() }}
        />
      </div>
      {res.error && <p className="mt-3 text-small text-st-fail">{res.error}</p>}
      {!res.loading && mcp.servers.length === 0 && !res.error && (
        <p className="mt-3 text-small text-tx-3">No servers configured. Copy hub/mcp.json.example to hub/mcp.json (see docs/MCP.md).</p>
      )}
      <div className="mt-2">
        {mcp.servers.map((s) => <ServerRow key={s.name} server={s} onChange={res.reload} />)}
      </div>
    </section>
  )
}
