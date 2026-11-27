import { useCallback, useEffect, useState } from 'react'
import { LEVELS, clampLevel, describeAudit, domainLabel, domainNote, grantMeta, grantSentence, normalizeState } from '../lib/autonomy'
import { api } from '../lib/rest'
import { useStore } from '../lib/store'
import { Chip, BTN, pillToggle } from './parts'

// Settings -> Autonomy, on the hub's real state (GET /api/autonomy/state). Writes need the admin scope: a 403 is
// shown in plain words and the control snaps back. Audit text can come from tainted sources, so it is shown as
// inert plain text in a <pre> (no links, no markdown).
export default function AutonomyPanel() {
  const rev = useStore((s) => s.autonomy.rev)
  const [a, setA] = useState(null) // normalized hub state
  const [loadErr, setLoadErr] = useState('')
  const [err, setErr] = useState('')
  const [busy, setBusy] = useState(false)
  const [rows, setRows] = useState(null)
  const [auditErr, setAuditErr] = useState('')
  const [verify, setVerify] = useState(null)

  const load = useCallback(async () => {
    const r = await api('/api/autonomy/state')
    if (r.ok) {
      setA(normalizeState(r.data))
      setLoadErr('')
    } else setLoadErr(r.missing ? 'This hub does not have autonomy controls yet.' : r.error)
  }, [])
  useEffect(() => {
    load()
  }, [load, rev]) // rev bumps when the hub announces a pause, resume or presence change

  const write = async (path, opts, onOk) => {
    setBusy(true)
    setErr('')
    const r = await api(path, opts)
    setBusy(false)
    if (!r.ok) return setErr(r.error || 'The hub refused that change.'), false
    onOk?.(r.data)
    return true
  }
  const setLevel = (d, level) => {
    const to = clampLevel(d, level)
    if (to === d.level) return
    const before = a
    setA((s) => ({ ...s, domains: s.domains.map((x) => (x.id === d.id ? { ...x, level: to } : x)) })) // optimistic
    write('/api/autonomy/dial', { method: 'PATCH', body: { domain: d.id, level: to } }, (data) => setA(normalizeState(data))).then((ok) => {
      if (!ok) setA(before)
    })
  }
  const setPaused = (paused) => write(`/api/autonomy/${paused ? 'pause' : 'resume'}`, { method: 'POST', body: {} }, (data) => setA(normalizeState(data)))
  const setExecutor = (enabled) => write('/api/autonomy/executor', { method: 'PATCH', body: { enabled } }, (data) => setA(normalizeState(data)))
  const revoke = (id) => write(`/api/autonomy/grants/${encodeURIComponent(id)}`, { method: 'DELETE' }, () => setA((s) => ({ ...s, grants: s.grants.filter((g) => g.id !== id) })))
  const loadAudit = async () => {
    setAuditErr('')
    const r = await api('/api/audit?limit=20')
    if (r.ok) setRows(Array.isArray(r.data?.rows) ? r.data.rows : [])
    else setAuditErr(r.error || 'Could not load the audit log.')
  }
  const runVerify = async () => {
    const r = await api('/api/audit/verify')
    if (r.ok) setVerify(r.data)
    else setAuditErr(r.error || 'Could not verify the audit log.')
  }

  const paused = !!a?.paused
  return (
    <section data-setting="Autonomy" className="border-t border-[var(--line)] py-6" aria-labelledby="autonomy-h">
      <div className="flex flex-wrap items-center gap-3">
        <h3 id="autonomy-h" className="text-title text-tx">Autonomy</h3>
        <Chip tone="warn">experimental</Chip>
        {a && (
          <button
            onClick={() => setPaused(!paused)}
            disabled={busy || a.byEnv}
            aria-pressed={paused}
            className={`press ml-auto rounded-full px-4 py-1.5 text-small font-medium disabled:opacity-50 ${paused ? 'bg-st-fail/90 text-ink-0' : 'border border-st-fail/50 text-st-fail hover:bg-st-fail/10'}`}
          >
            {paused ? 'Autonomy paused. Resume' : 'Pause all autonomy'}
          </button>
        )}
      </div>
      <p className="mt-1.5 max-w-[62ch] text-small leading-relaxed text-tx-3">
        How much IRIS may do on its own, per kind of action. This only governs work IRIS starts itself or does while you are away; things you ask for directly are unchanged.
        Deleting, sending, spending and home security always ask you each time.
      </p>
      {a?.byEnv && <p className="mt-2 text-small text-st-acting">Autonomy is switched off by the hub environment (IRIS_AUTONOMY=0); it cannot be resumed from here.</p>}
      <div aria-live="polite">
        {err && <p role="alert" className="mt-3 rounded-ctl border border-st-fail/40 px-3 py-2 text-small text-st-fail">{err}</p>}
        {loadErr && (
          <p role="alert" className="mt-3 text-small text-st-fail">
            {loadErr} <button onClick={load} className="underline">Retry</button>
          </p>
        )}
      </div>
      {!a && !loadErr && <p className="mt-4 text-small text-tx-3">Loading...</p>}

      {a && (
        <>
          <ul className={`mt-4 ${paused ? 'opacity-50' : ''}`} aria-label="Autonomy levels by domain">
            {a.domains.map((d) => (
              <li key={d.id} className="grid grid-cols-[minmax(0,1fr)_auto] items-center gap-x-6 gap-y-1 border-t border-[var(--line)] py-3">
                <div className="min-w-0">
                  <p className="text-body text-tx">{domainLabel(d.id)}{d.risky && <span className="ml-2 text-micro text-st-acting">capped at Ask first</span>}</p>
                  <p className="text-micro text-tx-3">{domainNote(d.id)}</p>
                </div>
                <Dial d={d} disabled={paused || busy} onPick={(l) => setLevel(d, l)} />
              </li>
            ))}
          </ul>

          <h4 className="mt-6 text-lead text-tx">Background goals</h4>
          <p className="mt-2 max-w-[62ch] text-small text-st-acting">
            Warning: when on, IRIS works on goals by itself while you are away, using the model and your computer. It still asks before deleting, sending, spending or touching home security, but it can run commands and change files within the levels above. Off by default. Takes effect the next time the hub starts.
          </p>
          <label className="mt-2 flex items-center gap-2 text-body text-tx">
            <input type="checkbox" checked={a.executor.enabled || a.executor.byEnv} disabled={busy || a.executor.byEnv} onChange={(e) => setExecutor(e.target.checked)} />
            Let IRIS work on goals in the background{a.executor.byEnv ? ' (forced on by IRIS_GOAL_EXECUTOR=1)' : ''}
          </label>

          <h4 className="mt-6 text-lead text-tx">Standing permissions</h4>
          {a.grants.length === 0 ? (
            <p className="mt-2 text-small text-tx-3">None. IRIS asks each time.</p>
          ) : (
            <ul className="mt-2 max-w-[640px]">
              {a.grants.map((g) => (
                <li key={g.id} className="flex items-center gap-4 border-t border-[var(--line)] py-3">
                  <div className="min-w-0 flex-1">
                    <p className="text-body text-tx [overflow-wrap:anywhere]">{grantSentence(g)}</p>
                    <p className="text-micro text-tx-3">{grantMeta(g)}</p>
                  </div>
                  <button onClick={() => revoke(g.id)} disabled={busy} className={BTN} aria-label={`Revoke: ${grantSentence(g)}`}>Revoke</button>
                </li>
              ))}
            </ul>
          )}

          <div className="mt-6 flex flex-wrap items-center gap-3">
            <h4 className="text-lead text-tx">Audit log</h4>
            <button onClick={loadAudit} className={BTN}>{rows ? 'Refresh' : 'Show recent activity'}</button>
            <button onClick={runVerify} className={BTN}>Verify log integrity</button>
          </div>
          <div aria-live="polite" className="mt-2">
            {verify && (
              <p className={`text-small ${verify.ok ? 'text-st-ok' : 'text-st-fail'}`} data-testid="audit-verify">
                {verify.ok ? `Log intact (${verify.count} entries).` : `Log was altered: ${verify.reason || 'chain broken'}${verify.bad_seq ? ` (entry ${verify.bad_seq})` : ''}.`}
              </p>
            )}
            {auditErr && <p role="alert" className="text-small text-st-fail">{auditErr}</p>}
          </div>
          {rows && (rows.length === 0 ? <p className="mt-2 text-small text-tx-3">Nothing recorded yet.</p> : (
            <ul className="mt-2 max-w-[760px]" aria-label="Recent audit entries">
              {rows.map((r) => {
                const x = describeAudit(r)
                return (
                  <li key={x.key} className="border-t border-[var(--line)] py-2">
                    <p className="text-small text-tx [overflow-wrap:anywhere]">
                      <span className="text-tx-3">{x.ts}</span> {x.line}
                      {x.decision && <span className="ml-2 text-micro text-tx-3">{x.decision}</span>}
                      {x.tainted && <span className="ml-2 text-micro text-st-acting">from outside IRIS</span>}
                    </p>
                    {x.detail && <pre className="mt-1 whitespace-pre-wrap rounded-ctl border border-[var(--line)] px-2 py-1 font-mono text-micro text-tx-3 [overflow-wrap:anywhere]">{x.detail}</pre>}
                  </li>
                )
              })}
            </ul>
          ))}
        </>
      )}
    </section>
  )
}

// Radio group with roving focus: arrow keys move and select (skipping levels above the cap).
function Dial({ d, disabled, onPick }) {
  const allowed = LEVELS.filter((l) => clampLevel(d, l.id) === l.id)
  const onKey = (e) => {
    const step = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[e.key]
    if (!step || disabled) return
    e.preventDefault()
    const i = allowed.findIndex((l) => l.id === d.level)
    const next = allowed[Math.min(allowed.length - 1, Math.max(0, i + step))]
    onPick(next.id)
    const group = e.currentTarget.parentElement // currentTarget is null once the handler returns
    requestAnimationFrame(() => group?.querySelector(`[data-level="${next.id}"]`)?.focus())
  }
  return (
    <div role="radiogroup" aria-label={`${domainLabel(d.id)} level`} className="flex gap-1">
      {LEVELS.map((l) => {
        const blocked = clampLevel(d, l.id) !== l.id
        const on = d.level === l.id
        return (
          <button
            key={l.id}
            data-level={l.id}
            role="radio"
            aria-checked={on}
            tabIndex={on ? 0 : -1}
            disabled={blocked || disabled}
            onClick={() => onPick(l.id)}
            onKeyDown={onKey}
            title={`${l.name}: ${l.note}`}
            className={`${pillToggle(on)} disabled:cursor-not-allowed disabled:opacity-35`}
          >
            {l.id} <span className="hidden sm:inline">{l.name}</span>
          </button>
        )
      })}
    </div>
  )
}
