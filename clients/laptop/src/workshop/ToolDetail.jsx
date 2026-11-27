import { useCallback, useEffect, useState } from 'react'
import { BTN, BTN_SOLID, FIELD, Loading } from '../views/parts'
import ApprovalDialog from './ApprovalDialog'
import { Banner, CodeView, DiffView, Explain, Para, Plain, RiskChips, Section, TierBadge } from './parts'
import { exportBundle, forge, saveBlob } from './forgeApi'
import { EXPLAIN_TEXT, createdByIris, failure, importedBanner, oneLine, plainSummary, taintBanner, testReport, tierInfo, TIERS } from '../lib/workshop'

const DEMOTE_OPTIONS = { approved_per_call: ['quarantined', 'suspended'], approved_for_task: ['approved_per_call', 'quarantined', 'suspended'], trusted: ['approved_for_task', 'approved_per_call', 'quarantined', 'suspended'] }

/** Which owner actions make sense for a tier. The hub is the judge; this only avoids offering the obviously wrong ones. */
export function actionsFor(tier, nextRung) {
  return {
    approve: Boolean(nextRung) && tier !== 'rejected',
    reject: tier === 'draft' || tier === 'quarantined',
    retire: !['retired', 'rejected', 'superseded'].includes(tier),
    demote: DEMOTE_OPTIONS[tier] || [],
    export: tier !== 'rejected',
  }
}

function Fields({ obj, prefix = '' }) {
  if (obj == null) return null
  const rows = []
  const walk = (v, key, depth) => {
    if (key === 'provenance') return
    if (v && typeof v === 'object' && depth < 3) {
      const ents = Array.isArray(v) ? [[key, v.map((x) => (typeof x === 'object' ? JSON.stringify(x) : String(x))).join(', ') || 'none']] : Object.entries(v)
      if (Array.isArray(v)) rows.push(ents[0])
      else ents.forEach(([k, x]) => walk(x, key ? `${key}.${k}` : k, depth + 1))
    } else rows.push([key, v === '' || v == null ? 'none' : String(v)])
  }
  walk(obj, prefix, 0)
  return (
    <dl className="grid grid-cols-[minmax(0,12rem)_1fr] gap-x-4 gap-y-1 text-small max-md:grid-cols-1">
      {rows.slice(0, 60).map(([k, v]) => (
        <div key={k} className="contents max-md:block">
          <dt className="text-tx-3 [overflow-wrap:anywhere]"><Plain max={60}>{k}</Plain></dt>
          <dd className="text-tx [overflow-wrap:anywhere]"><Plain max={300}>{v}</Plain></dd>
        </div>
      ))}
    </dl>
  )
}

export default function ToolDetail({ name, hash, onBack, onChanged, onSelectVersion, initial = null }) {
  const [res, setRes] = useState(initial) // `initial` lets a test render a loaded tool without a hub
  const [msg, setMsg] = useState(null)
  const [dialog, setDialog] = useState(null) // { to }
  const [confirming, setConfirming] = useState(null) // 'reject' | 'retire' | 'demote:<tier>'
  const [busy, setBusy] = useState(false)
  const [pw, setPw] = useState('')

  const load = useCallback(async (runTests = false) => {
    const r = await forge.tool(name, { hash, runTests })
    setRes(r)
    return r
  }, [name, hash])
  useEffect(() => { if (initial) return; setRes(null); setMsg(null); load() }, [load]) // eslint-disable-line react-hooks/exhaustive-deps

  if (!res) return <Loading flush />
  if (!res.ok) {
    const f = failure(res)
    return (
      <div className="px-8 max-md:px-4">
        <button type="button" className={BTN} onClick={onBack}>Back to the list</button>
        <p role="alert" className="mt-3 text-small text-st-fail">{f.message}</p>
      </div>
    )
  }
  const d = res.data
  const tier = d.tier
  const act = actionsFor(tier, d.next_rung)
  const banner = taintBanner(d)
  const imported = importedBanner(d)
  const report = testReport(d.test_report)
  const hops = Array.isArray(d.manifest?.permissions?.tools) ? d.manifest.permissions.tools : []
  const curHash = d.hash

  const tighten = async (kind, to) => {
    setBusy(true); setMsg(null)
    const r = kind === 'reject' ? await forge.reject(name, curHash) : kind === 'retire' ? await forge.retire(name, curHash) : await forge.demote(name, curHash, to)
    setBusy(false); setConfirming(null)
    if (r.ok) { setMsg({ ok: true, text: kind === 'reject' ? 'Sent back. This version will not be offered again.' : kind === 'retire' ? 'Retired.' : 'Moved down.' }); onChanged?.(); load() } else setMsg({ ok: false, ...failure(r) })
  }
  const doExport = async () => {
    setBusy(true); setMsg(null)
    const r = await exportBundle(name, curHash, { password: pw || undefined })
    setBusy(false)
    if (r.ok) { const saved = saveBlob(`${name.replace(/[^A-Za-z0-9_]/g, '').slice(0, 40)}-${curHash.slice(0, 8)}.irisforge`, r.blob); setMsg({ ok: saved, text: saved ? 'Saved. The file is signed by this hub and can only be imported on a device that trusts it.' : 'Could not save the file.' }) } else setMsg({ ok: false, ...failure(r) })
  }
  const runChecks = async () => {
    setBusy(true); setMsg(null)
    const r = await load(true)
    setBusy(false)
    if (!r.ok) setMsg({ ok: false, ...failure(r) })
  }

  return (
    <article className="max-w-col px-8 pb-12 max-md:px-4" data-testid="tool-detail" aria-labelledby="tool-title">
      <button type="button" className={`${BTN} mb-3`} onClick={onBack}>Back to the list</button>
      <h3 id="tool-title" className="text-display text-tx [overflow-wrap:anywhere]"><Plain max={64}>{d.name}</Plain></h3>
      <p className="mt-1 flex flex-wrap items-center gap-2 text-small text-tx-3">
        <TierBadge tier={tier} /><Explain text={tierInfo(tier).explain + ' ' + EXPLAIN_TEXT.tier} />
        {createdByIris(d) && <span className="rounded-full border border-[var(--line-strong)] px-2 py-[1px] text-micro text-tx-2">Created by IRIS</span>}
      </p>
      <div className="mt-4 space-y-3">
        {banner && <Banner tone="fail" title="Written while IRIS was reading outside content" role="alert">{banner}</Banner>}
        {imported && <Banner tone="warn" title="Not written on this hub">{imported}</Banner>}
        {d.integrity_ok === false && <Banner tone="fail" title="Failed its safety check" role="alert">This version does not match what was stored. It cannot be approved or run.</Banner>}
      </div>

      <Section title="What it does">
        <p className="mb-1 text-micro text-tx-3">In IRIS&rsquo;s words{d.title ? <>, titled &ldquo;<Plain max={120}>{d.title}</Plain>&rdquo;</> : null}</p>
        <Para className="text-body text-tx">{plainSummary(d) || 'No description.'}</Para>
      </Section>

      <Section title="What it can touch">
        <ul className="list-disc space-y-1 pl-5 text-small text-tx">
          {(Array.isArray(d.what_it_can_touch) ? d.what_it_can_touch : []).slice(0, 12).map((t, i) => <li key={i}><Plain max={300}>{t}</Plain></li>)}
        </ul>
        <p className="mt-2 text-small text-tx-2">Other IRIS tools it may use: {hops.length ? hops.map((h) => oneLine(h, 60)).join(', ') : 'none'}.</p>
      </Section>

      <Section title="How risky">
        <RiskChips effective={d.effective_risk} />
        <Explain text={EXPLAIN_TEXT.risk} />
        <ul className="mt-2 space-y-1 text-small text-tx-2">
          {(Array.isArray(d.effective_risk) ? d.effective_risk : []).map((r) => <li key={r}><Plain max={200}>{({ destructive: 'It could change or delete things.', outbound: 'It could send things to others.', spend: 'It could cost money.' })[r] || r}</Plain></li>)}
        </ul>
      </Section>

      <Section title="Checks">
        {report ? (
          <div role="group" aria-label="Test report">
            <p className={`text-small font-medium ${report.passed ? 'text-st-ok' : 'text-st-fail'}`}>{report.passed ? '✓ Its own checks pass' : '✕ Its own checks do not pass'}</p>
            <p className="mt-1 text-small text-tx-2">{report.cases} test case{report.cases === 1 ? '' : 's'} ran. {report.mutation}.</p>
            {report.reasons.length > 0 && <ul className="mt-1 list-disc pl-5 text-small text-tx-2">{report.reasons.map((r, i) => <li key={i}><Plain max={300}>{r}</Plain></li>)}</ul>}
          </div>
        ) : <p className="text-small text-tx-3">No check results yet.</p>}
        <button type="button" className={`${BTN} mt-2`} disabled={busy || d.integrity_ok === false} onClick={runChecks}>Run the checks</button>
      </Section>

      <Section title="Details">
        <Fields obj={d.manifest} />
      </Section>

      <Section title="Code (read only)">
        <p className="mb-2 text-small text-tx-3">Plain text only. Nothing here runs or opens a link.</p>
        <CodeView code={d.code} label="Code" truncatedByHub={d.truncated === true} />
        {d.tests && <details className="mt-3"><summary className="cursor-pointer text-small text-tx-2">Its test code</summary><div className="mt-2"><CodeView code={d.tests} label="Test code" initial={60} /></div></details>}
      </Section>

      <Section title="What changed">
        {d.diff ? (
          <>
            <p className="text-small text-tx-2">Compared with the previous version <span className="font-mono">{String(d.diff.against || '').slice(0, 8)}</span>.</p>
            <details className="mt-2" open={false}><summary className="cursor-pointer text-small text-tx-2">Settings changes</summary><div className="mt-2"><DiffView text={d.diff.manifest} label="Settings changes" /></div></details>
            <details className="mt-2"><summary className="cursor-pointer text-small text-tx-2">Code changes</summary><div className="mt-2"><DiffView text={d.diff.code} label="Code changes" /></div></details>
            {d.diff.truncated && <p className="mt-1 text-small text-tx-3">The hub cut the comparison short.</p>}
          </>
        ) : <p className="text-small text-tx-3">This is the first version, or there is nothing to compare with.</p>}
      </Section>

      {Array.isArray(d.versions) && d.versions.length > 1 && (
        <Section title="Versions">
          <ul className="space-y-1 text-small">
            {d.versions.map((v) => (
              <li key={v.hash} className="flex flex-wrap items-center gap-2">
                <button type="button" className="font-mono text-tx-2 underline underline-offset-2 hover:text-tx" aria-current={v.hash === curHash ? 'true' : undefined} onClick={() => onSelectVersion?.(v.hash)}>{String(v.hash).slice(0, 8)}</button>
                <TierBadge tier={v.tier} />
              </li>
            ))}
          </ul>
        </Section>
      )}

      <Section title="What you can do">
        <div className="flex flex-wrap items-center gap-2">
          {act.approve && <button type="button" className={BTN_SOLID} disabled={busy || d.integrity_ok === false} onClick={() => setDialog({ to: d.next_rung })}>Review and approve ({tierInfo(d.next_rung).label})</button>}
          {act.reject && <button type="button" className={BTN} disabled={busy} onClick={() => setConfirming('reject')}>Send back</button>}
          {act.retire && <button type="button" className={BTN} disabled={busy} onClick={() => setConfirming('retire')}>Retire</button>}
          {act.demote.map((t) => <button key={t} type="button" className={BTN} disabled={busy} onClick={() => setConfirming(`demote:${t}`)}>{t === 'suspended' ? 'Switch off' : `Move down to "${TIERS[t].label}"`}</button>)}
        </div>
        {confirming && (
          <div role="alertdialog" aria-label="Confirm" className="mt-3 rounded-card border-2 border-st-acting px-4 py-3 text-small text-tx">
            <p>{confirming === 'reject' ? 'Send this version back? It will not be offered again.' : confirming === 'retire' ? 'Retire this tool? It stops being offered.' : 'Move this tool down? It will have less freedom.'}</p>
            <div className="mt-2 flex gap-2">
              <button type="button" className={BTN_SOLID} disabled={busy} autoFocus onClick={() => (confirming.startsWith('demote:') ? tighten('demote', confirming.slice(7)) : tighten(confirming))}>Yes, do it</button>
              <button type="button" className={BTN} onClick={() => setConfirming(null)}>No</button>
            </div>
          </div>
        )}
        {act.export && (
          <div className="mt-4 flex flex-wrap items-end gap-2">
            <label className="text-small text-tx-2">Password for the file (optional)
              <input type="password" autoComplete="new-password" className={`${FIELD} mt-1 max-w-xs`} value={pw} onChange={(e) => setPw(e.target.value)} />
            </label>
            <button type="button" className={BTN} disabled={busy} onClick={doExport}>Export</button>
          </div>
        )}
        <div aria-live="polite" className="mt-3">
          {msg && <p role={msg.ok ? 'status' : 'alert'} className={`text-small ${msg.ok ? 'text-st-ok' : 'text-st-fail'}`}>{msg.text || msg.message}{msg.detail ? <span className="block text-tx-3"><Plain max={300}>{msg.detail}</Plain></span> : null}</p>}
        </div>
      </Section>

      {dialog && (
        <ApprovalDialog
          name={name} hash={curHash} to={dialog.to} detail={d}
          onClose={() => setDialog(null)}
          onDone={() => { setDialog(null); setMsg({ ok: true, text: 'Done. The tool moved to the next step.' }); onChanged?.(); load() }}
        />
      )}
    </article>
  )
}
