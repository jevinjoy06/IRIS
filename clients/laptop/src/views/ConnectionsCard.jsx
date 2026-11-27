import { useState } from 'react'
import { api } from '../lib/rest'
import { fmtAgo, sanitizeText } from '../lib/util'
import { decisionTone, egressText, isReadOnly, needsAttention, riskLabel, riskTone, statusMeta, stricterOptions, writeCapabilities } from '../lib/connectors'
import { Chip, Switch, BTN, BTN_SOLID, ErrorNote } from './parts'

const patch = (id, body) => api(`/api/connectors/${encodeURIComponent(id)}`, { method: 'PATCH', body })

function Section({ title, children, id }) {
  return (
    <div className="mt-4">
      <h4 id={id} className="text-micro text-tx-3">{title}</h4>
      <div className="mt-1.5">{children}</div>
    </div>
  )
}

function Capabilities({ conn, busy, onToggle, onReadOnly }) {
  if (!conn.capabilities.length) return null
  const writers = writeCapabilities(conn)
  const readOnly = isReadOnly(conn)
  return (
    <Section title="What IRIS can do here" id={`caps-${conn.id}`}>
      {writers.length > 0 && (
        <div className="mb-2 flex items-center gap-3 rounded-ctl bg-wash/[0.04] px-3 py-2">
          <p className="min-w-0 flex-1 text-small text-tx-2">
            <span className="text-tx">Read-only.</span> {readOnly ? 'IRIS can look but cannot change anything here.' : 'Turn on to stop IRIS changing anything here; it can still read.'}
          </p>
          <Switch on={readOnly} disabled={busy} label={`Read-only for ${conn.name}`} onChange={onReadOnly} />
        </div>
      )}
      <table className="w-full text-small" aria-labelledby={`caps-${conn.id}`}>
        <thead className="sr-only">
          <tr><th scope="col">Capability</th><th scope="col">Read</th><th scope="col">Write</th></tr>
        </thead>
        <tbody>
          {conn.capabilities.map((c) => (
            <tr key={c.name} className="border-t border-[var(--line)]" data-capability={c.name}>
              <th scope="row" className="py-2 pr-3 text-left font-normal text-tx [overflow-wrap:anywhere]">{c.label}</th>
              <td className="w-28 py-2 pr-3">
                <span className="flex items-center justify-end gap-2 text-tx-3">
                  Read
                  <Switch on={c.read} disabled={busy || conn.status !== 'connected'} label={`${c.label}: read`} onChange={(v) => onToggle(c, 'read', v)} />
                </span>
              </td>
              <td className="w-28 py-2">
                {c.hasWrite ? (
                  <span className="flex items-center justify-end gap-2 text-tx-3">
                    Write
                    <Switch on={c.write} disabled={busy || conn.status !== 'connected'} label={`${c.label}: write`} onChange={(v) => onToggle(c, 'write', v)} />
                  </span>
                ) : (
                  <span className="block text-right text-tx-3">read only</span>
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </Section>
  )
}

function ToolTable({ conn, busy, onRisk }) {
  if (!conn.tools.length) return null
  return (
    <Section title="Tools and when they ask" id={`tools-${conn.id}`}>
      <ul aria-labelledby={`tools-${conn.id}`} className="space-y-1">
        {conn.tools.map((t) => (
          <li key={t.name} className="flex flex-wrap items-center gap-x-3 gap-y-1 border-t border-[var(--line)] py-1.5 text-small" data-tool={t.name}>
            <span className="min-w-0 flex-1 truncate font-mono text-tx-2" title={t.name}>{t.name}</span>
            <Chip tone={t.cap === 'write' ? 'warn' : 'plain'}>{t.cap}</Chip>
            <label className="flex items-center gap-1.5">
              <span className="sr-only">Policy for {t.name}</span>
              <Chip tone={riskTone(t.risk)}>{riskLabel(t.risk)}</Chip>
              <select
                aria-label={`Policy for ${t.name}`}
                value={t.risk}
                disabled={busy}
                onChange={(e) => onRisk(t, e.target.value)}
                className="press rounded-ctl border border-[var(--line-strong)] bg-ink-2 px-1.5 py-0.5 text-micro text-tx-2"
              >
                {stricterOptions(t.risk).map((r) => (
                  <option key={r} value={r}>{r === 'auto' ? 'Runs freely' : r === 'ask' ? 'Ask me first' : 'Never allow'}</option>
                ))}
              </select>
            </label>
          </li>
        ))}
      </ul>
      <p className="mt-1.5 text-micro text-tx-3">You can make a tool stricter here. Loosening a change tool is only possible through standing permissions in Autonomy.</p>
    </Section>
  )
}

function Activity({ entries }) {
  return (
    <Section title="Recent activity">
      {entries.length === 0 ? (
        <p className="text-small text-tx-3">Nothing yet. Every call IRIS makes through this connector is listed here.</p>
      ) : (
        <ul className="space-y-1" aria-label="Recent activity">
          {entries.map((e, i) => (
            <li key={i} className="flex flex-wrap items-center gap-x-2.5 gap-y-0.5 text-small">
              <span className="tnum w-16 shrink-0 text-tx-3">{fmtAgo(e.ts)}</span>
              <span className="min-w-0 flex-1 truncate font-mono text-tx-2" title={e.tool}>{e.tool}</span>
              <Chip tone={e.cap === 'write' ? 'warn' : 'plain'}>{e.cap}</Chip>
              <Chip tone={decisionTone(e.decision)}>{e.decision}</Chip>
            </li>
          ))}
        </ul>
      )}
    </Section>
  )
}

export default function ConnectionsCard({ conn, localOnly, audit, onChanged, onConnect }) {
  const [open, setOpen] = useState(false)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')
  const [confirmOff, setConfirmOff] = useState(false)
  const [test, setTest] = useState(null)
  const meta = statusMeta(conn.status)
  const attention = needsAttention(conn)
  const connected = conn.status === 'connected' || conn.status === 'degraded'
  const blocked = conn.status === 'blocked'

  const run = async (fn) => {
    setBusy(true)
    setErr('')
    const r = await fn()
    setBusy(false)
    if (!r.ok) setErr(r.missing || r.status === 422 ? 'This hub version cannot change that yet.' : r.error || 'Request failed')
    onChanged()
    return r
  }

  const toggleCap = async (c, which, value) => {
    if (which === 'write' && value && !c.writeGranted) return onConnect(conn, true) // needs a new consent
    await run(() => patch(conn.id, { capabilities: { [c.name]: { [which]: value } } }))
  }
  const setReadOnly = async (on) => {
    const writers = writeCapabilities(conn)
    if (!on && writers.some((c) => !c.writeGranted)) return onConnect(conn, true)
    await run(() => patch(conn.id, { capabilities: Object.fromEntries(writers.map((c) => [c.name, { write: !on }])) }))
  }
  const disconnect = async () => {
    setConfirmOff(false)
    await run(() => api(`/api/connectors/${encodeURIComponent(conn.id)}/disconnect`, { method: 'POST' }))
  }
  const testConn = async () => {
    setTest({ busy: true })
    const r = await api(`/api/connectors/${encodeURIComponent(conn.id)}/test`, { method: 'POST' })
    if (r.missing) setTest({ ok: connected, text: connected ? 'No problems reported.' : 'Not connected.' })
    else if (!r.ok) setTest({ ok: false, text: r.error || 'The test could not run.' })
    else setTest({ ok: r.data?.ok !== false, text: sanitizeText(String(r.data?.detail || (r.data?.ok === false ? 'The test failed.' : 'Working.'))) })
    onChanged()
  }

  return (
    <article data-testid={`connector-${conn.id}`} data-status={conn.status} className="rounded-card border border-[var(--line)] bg-ink-2 p-4" aria-label={conn.name}>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
        <div className="min-w-0 flex-1 basis-56">
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="text-lead font-medium text-tx [overflow-wrap:anywhere]">{conn.name}</h3>
            <span data-testid="status-chip"><Chip tone={meta.tone}>{meta.label}</Chip></span>
            {!conn.egress.local && <Chip>{localOnly ? 'cloud' : 'sends data out'}</Chip>}
          </div>
          <p className="mt-0.5 text-small text-tx-3 [overflow-wrap:anywhere]">
            {conn.account ? <>{conn.status === 'needs_reconnect' ? 'Was signed in as' : 'Signed in as'} <span className="text-tx-2">{sanitizeText(conn.account)}</span></> : connected ? 'Signed in' : 'No account connected'}
            {conn.lastOk ? <> · last worked {fmtAgo(conn.lastOk)}</> : null}
          </p>
        </div>
        <div className="flex flex-wrap items-center justify-end gap-2">
          {connected || conn.status === 'needs_reconnect' ? (
            <>
              {conn.status === 'needs_reconnect' ? (
                <button className={BTN_SOLID} onClick={() => onConnect(conn, false)} disabled={busy}>Reconnect</button>
              ) : (
                <button className={BTN} onClick={testConn} disabled={busy || test?.busy}>Test connection</button>
              )}
              {conn.status !== 'needs_reconnect' && <button className={BTN} onClick={() => onConnect(conn, false)} disabled={busy}>Reconnect</button>}
              <button className={BTN} onClick={() => setConfirmOff(true)} disabled={busy}>Disconnect</button>
            </>
          ) : (
            <button className={BTN_SOLID} onClick={() => onConnect(conn, false)} disabled={busy || blocked || conn.status === 'connecting'} title={blocked ? 'Turn off local-only mode to connect' : undefined}>
              {conn.status === 'connecting' ? 'Connecting…' : 'Connect'}
            </button>
          )}
          <Switch on={conn.enabled} disabled={busy} label={`Enable ${conn.name}`} onChange={(v) => run(() => patch(conn.id, { enabled: v }))} />
        </div>
      </div>

      {confirmOff && (
        <div role="alertdialog" aria-label={`Disconnect ${conn.name}`} className="mt-3 rounded-ctl border border-st-attention/30 bg-st-attention/[0.05] px-3.5 py-3">
          <p className="text-body text-tx [overflow-wrap:anywhere]">Disconnect {conn.name}?</p>
          <p className="mt-1 text-small text-tx-2">IRIS revokes its access at the provider where that is possible and forgets the saved sign-in. Its activity history stays in the audit log.</p>
          <div className="mt-3 flex gap-2">
            <button className={BTN} onClick={() => setConfirmOff(false)} data-autofocus>Cancel</button>
            <button className="press rounded-full bg-st-fail/90 px-4 py-1.5 text-small font-medium text-ink-0 hover:opacity-90" onClick={disconnect}>Disconnect now</button>
          </div>
        </div>
      )}

      {blocked && <p className="mt-3 text-small text-st-fail">{conn.blockedReason ? sanitizeText(conn.blockedReason) : `Local-only mode is on, so IRIS will not contact ${conn.name}.`} Nothing is sent.</p>}
      {attention && !blocked && (
        <div className="mt-3" role="status">
          <ErrorNote className={conn.status === 'needs_reconnect' ? '' : '!border-st-acting/30 !bg-st-acting/[0.05] !text-st-acting'}>
            {sanitizeText(attention)}
            {conn.hint && <span className="mt-1 block text-tx-2">Fix: {sanitizeText(conn.hint)}</span>}
          </ErrorNote>
        </div>
      )}
      {!attention && conn.lastError && !blocked && connected && <p className="mt-3 text-small text-tx-3">Last error: {sanitizeText(conn.lastError)}</p>}
      {err && <ErrorNote className="mt-3">{err}</ErrorNote>}
      {test && (
        <p role="status" className={`mt-3 text-small ${test.busy ? 'text-tx-3' : test.ok ? 'text-st-ok' : 'text-st-fail'}`} data-testid="test-result">
          {test.busy ? 'Testing…' : test.text}
        </p>
      )}

      <Section title="Where your data goes">
        <p className="max-w-prose text-small leading-relaxed text-tx-2" data-testid="egress">{egressText(conn)}</p>
      </Section>

      {connected && <Capabilities conn={conn} busy={busy} onToggle={toggleCap} onReadOnly={setReadOnly} />}

      {(conn.tools.length > 0 || connected) && (
        <>
          <button className="press mt-4 text-small text-st-idle underline underline-offset-2" aria-expanded={open} aria-controls={`more-${conn.id}`} onClick={() => setOpen((o) => !o)}>
            {open ? 'Hide details' : 'Tools and recent activity'}
          </button>
          {open && (
            <div id={`more-${conn.id}`}>
              <ToolTable conn={conn} busy={busy} onRisk={(t, risk) => run(() => patch(conn.id, { tools: { [t.name]: risk } }))} />
              <Activity entries={audit} />
            </div>
          )}
        </>
      )}
    </article>
  )
}
