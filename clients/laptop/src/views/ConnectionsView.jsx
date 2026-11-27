import { useState } from 'react'
import { api } from '../lib/rest'
import { actions, useStore } from '../lib/store'
import { useApi } from '../lib/useApi'
import { normalizeMcp, statusTone } from '../lib/mcp'
import { localOnlyImpact, normalizeAudit, normalizeConnectors, summarize } from '../lib/connectors'
import { ViewHeader, Col, Empty, ErrorNote, Chip, Switch, BTN, BTN_SOLID } from './parts'
import ConnectionsCard from './ConnectionsCard'
import ConnectDialog, { Modal } from './ConnectionsFlow'

function CardSkeleton() {
  return (
    <div className="space-y-3" aria-busy="true" aria-label="Loading connections">
      {[0, 1, 2].map((i) => (
        <div key={i} className="rounded-card border border-[var(--line)] bg-ink-2 p-4">
          <div className="sheen h-4 w-40 rounded-full bg-ink-3" />
          <div className="sheen mt-2 h-3 w-64 max-w-full rounded-full bg-ink-3" />
          <div className="sheen mt-4 h-3 w-full rounded-full bg-ink-3" />
          <div className="sheen mt-2 h-3 w-4/5 rounded-full bg-ink-3" />
        </div>
      ))}
    </div>
  )
}

function LocalOnlyBar({ on, busy, onRequest }) {
  return (
    <section aria-label="Local-only mode" data-testid="local-only" className={`mb-5 flex flex-wrap items-center gap-x-4 gap-y-2 rounded-card border px-4 py-3 ${on ? 'border-st-idle/40 bg-st-idle/[0.07]' : 'border-[var(--line)] bg-ink-2'}`}>
      <div className="min-w-0 flex-1 basis-64">
        <p className="text-lead text-tx">Local-only mode {on && <Chip tone="info">on</Chip>}</p>
        <p className="mt-0.5 max-w-prose text-small leading-relaxed text-tx-3">
          {on ? 'Nothing leaves this machine. Cloud connectors, web search and web fetches are paused.' : 'Pause everything that sends data to another company in one switch. The model already runs on your hub either way.'}
        </p>
      </div>
      <Switch on={on} disabled={busy} label="Local-only mode" onChange={onRequest} />
    </section>
  )
}

function LocalOnlyConfirm({ turningOn, impact, onCancel, onConfirm, busy }) {
  return (
    <Modal title={turningOn ? 'Turn on local-only mode?' : 'Turn off local-only mode?'} onClose={onCancel}>
      {turningOn ? (
        <div className="mt-3" data-testid="local-only-confirm">
          <p className="text-body leading-relaxed text-tx-2">Anything that sends data to another company stops working until you turn this off.</p>
          <ul className="mt-3 list-disc space-y-1 pl-5 text-body text-tx-2">
            <li>Calendar, mail and task signals stop, so no meeting heads-ups or briefings from those accounts.</li>
            <li>Web search and fetching web pages stop.</li>
            <li>Tools from cloud connectors disappear from IRIS's list until you turn it back off.</li>
          </ul>
          {impact.length > 0 && <p className="mt-3 text-small text-tx-3">Paused now: {impact.join(', ')}.</p>}
          <p className="mt-3 text-body text-tx-2">Still working: chat, voice, memory, local files and apps, and any MCP server that runs only on this machine.</p>
        </div>
      ) : (
        <p className="mt-3 text-body leading-relaxed text-tx-2">Connected accounts start syncing again and web search comes back. Your connections stay as they were.</p>
      )}
      <div className="mt-5 flex justify-end gap-2">
        <button className={BTN} onClick={onCancel} data-autofocus>Cancel</button>
        <button className={BTN_SOLID} onClick={onConfirm} disabled={busy}>{turningOn ? 'Turn on' : 'Turn off'}</button>
      </div>
    </Modal>
  )
}

function SimpleCard({ id, title, status, tone, children, action }) {
  return (
    <article data-testid={`connector-${id}`} aria-label={title} className="rounded-card border border-[var(--line)] bg-ink-2 p-4">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
        <div className="flex min-w-0 flex-1 basis-56 flex-wrap items-center gap-2">
          <h3 className="text-lead font-medium text-tx">{title}</h3>
          <Chip tone={tone}>{status}</Chip>
        </div>
        {action}
      </div>
      {children}
    </article>
  )
}

function McpCard({ localOnly }) {
  const labsOn = useStore((s) => s.labsEnabled) // /api/mcp is a Labs route: not polled while Labs is off
  const res = useApi('/api/mcp', { poll: 6000, enabled: labsOn })
  if (res.missing || res.error || res.loading) return null
  const mcp = normalizeMcp(res.data)
  const up = mcp.servers.filter((s) => s.status === 'connected').length
  const failed = mcp.servers.filter((s) => s.status === 'failed').length
  const status = !mcp.enabled ? 'Disabled' : mcp.servers.length === 0 ? 'None set up' : failed ? `${up} of ${mcp.servers.length} connected` : `${up} connected`
  return (
    <SimpleCard
      id="mcp"
      title="MCP servers"
      status={status}
      tone={!mcp.enabled ? 'plain' : failed ? 'warn' : up ? 'ok' : 'plain'}
      action={
        <div className="flex items-center gap-2">
          <button className={BTN} onClick={() => actions.goto('settings', { scrollTo: 'Integrations (MCP)' })}>Manage servers</button>
          <Switch on={mcp.enabled} label="Enable MCP servers" onChange={async (v) => { await api('/api/mcp', { method: 'PATCH', body: { enabled: v } }); res.reload() }} />
        </div>
      }
    >
      <p className="mt-3 max-w-prose text-small leading-relaxed text-tx-2" data-testid="egress">
        Each server is a program you set up in hub/mcp.json. What leaves your machine depends on the server: a local file server sends nothing, a hosted one sends what you ask it about. IRIS treats everything they return as untrusted, and every tool that changes something asks first.
      </p>
      {localOnly && <p className="mt-2 text-small text-tx-3">Local-only mode is on: only servers that run on this machine should be in use.</p>}
      {mcp.servers.length > 0 && (
        <ul className="mt-3 flex flex-wrap gap-2" aria-label="MCP servers">
          {mcp.servers.map((s) => (
            <li key={s.name}><Chip tone={statusTone(s.status)}>{s.name}: {s.status}</Chip></li>
          ))}
        </ul>
      )}
    </SimpleCard>
  )
}

function WebCard({ localOnly }) {
  return (
    <SimpleCard id="web" title="Web search" status={localOnly ? 'Blocked by local-only mode' : 'On'} tone={localOnly ? 'fail' : 'ok'}>
      <p className="mt-3 max-w-prose text-small leading-relaxed text-tx-2" data-testid="egress">
        When you ask about something current, your search words are sent to Tavily, and pages IRIS opens see the hub's address. IRIS's own model runs locally and your memory and conversations are not sent. Results are treated as untrusted text.
      </p>
      <p className="mt-2 text-small text-tx-3">Turn on local-only mode above to stop this entirely.</p>
    </SimpleCard>
  )
}

export default function ConnectionsView() {
  const res = useApi('/api/connectors', { poll: 5000 })
  const auditRes = useApi('/api/connectors/audit?limit=100', { poll: 8000 })
  const [dialog, setDialog] = useState(null) // { conn, write }
  const [confirm, setConfirm] = useState(null) // true = turning on
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')

  // A failed call still carries the error body in `data`; never read connectors out of it.
  const data = res.error ? null : res.data
  const { localOnly, connectors } = normalizeConnectors(data)
  const audit = normalizeAudit(auditRes.error ? null : auditRes.data)
  const impact = localOnlyImpact(connectors)
  const sum = summarize(connectors)

  const setLocalOnly = async () => {
    setBusy(true)
    setErr('')
    const r = await api('/api/connectors', { method: 'PATCH', body: { local_only: confirm === true } })
    setBusy(false)
    setConfirm(null)
    if (!r.ok) setErr(r.missing ? 'This hub cannot change local-only mode yet.' : r.error || 'Could not change local-only mode.')
    res.reload()
  }

  return (
    <div className="h-full overflow-y-auto pb-10">
      <ViewHeader
        title="Connections"
        note={connectors.length ? `${sum.connected} connected${sum.attention ? `, ${sum.attention} need${sum.attention === 1 ? 's' : ''} attention` : ''}. Accounts and services IRIS can reach, what each may do, and where your data goes.` : 'Accounts and services IRIS can reach, what each may do, and where your data goes.'}
      />
      <Col className="space-y-3">
        {res.loading && !data && !res.error && <CardSkeleton />}
        {res.error && <ErrorNote>{res.error} <button className="press ml-1 underline" onClick={res.reload}>Try again</button></ErrorNote>}
        {err && <ErrorNote>{err}</ErrorNote>}
        {!res.loading && (data || res.missing) && (
          <LocalOnlyBar on={localOnly} busy={busy} onRequest={(v) => setConfirm(v)} />
        )}
        {res.missing && (
          <Empty title="This hub has no connector support yet" body="Accounts like Google and Microsoft 365 will appear here once the hub is updated. MCP servers and web search are shown below." />
        )}
        {connectors.map((c) => (
          <ConnectionsCard
            key={c.id}
            conn={c}
            localOnly={localOnly}
            audit={audit.filter((a) => a.connector === c.id).slice(0, 6)}
            onChanged={res.reload}
            onConnect={(conn, write) => setDialog({ conn, write })}
          />
        ))}
        {!res.loading && !res.error && connectors.length === 0 && !res.missing && <Empty title="No connectors installed" body="Nothing is available to connect on this hub yet." />}
        {!res.loading && (data || res.missing) && (
          <>
            <McpCard localOnly={localOnly} />
            <WebCard localOnly={localOnly} />
          </>
        )}
      </Col>
      {dialog && (
        <ConnectDialog
          conn={dialog.conn}
          write={dialog.write}
          onClose={() => { setDialog(null); res.reload(); auditRes.reload() }}
          onDone={res.reload}
        />
      )}
      {confirm !== null && <LocalOnlyConfirm turningOn={confirm} impact={impact} busy={busy} onCancel={() => setConfirm(null)} onConfirm={setLocalOnly} />}
    </div>
  )
}
