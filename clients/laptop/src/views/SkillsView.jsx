import { useEffect, useRef, useState } from 'react'
import { api } from '../lib/rest'
import { useApi } from '../lib/useApi'
import { canApprove, diffLines, riskLabel, riskTone, statusInfo } from '../lib/skills'
import { ViewHeader, Col, Empty, ErrorNote, Loading, Chip, BTN, BTN_SOLID, FIELD } from './parts'

// Skills (R2-15): data-only routines kept in the hub's owner skills folder. Nothing runs until you approve the
// exact file you reviewed here; any edit puts it back to "Needs review". Approval is a screen action only, never voice.
const enc = encodeURIComponent

function Diff({ text }) {
  const lines = diffLines(text)
  if (!lines.length) return null
  const cls = { add: 'text-st-ok', del: 'text-st-fail', hunk: 'text-tx-3', ctx: 'text-tx-2' }
  return (
    <pre tabIndex={0} aria-label="Changes since the version you approved" className="mt-1 max-h-56 overflow-auto rounded-ctl border border-[var(--line)] bg-ink-1 p-2 text-micro leading-relaxed">
      {lines.map((l, i) => <div key={i} className={`${cls[l.kind]} whitespace-pre-wrap [overflow-wrap:anywhere]`}>{l.text}</div>)}
    </pre>
  )
}

function Review({ name, onChanged, onClose }) {
  const d = useApi(`/api/skills/${enc(name)}`)
  const [typed, setTyped] = useState('')
  const [busy, setBusy] = useState(false)
  const [msg, setMsg] = useState(null)
  const head = useRef(null)
  const loaded = !!d.data
  useEffect(() => { if (loaded) head.current?.focus() }, [loaded])
  const s = d.data
  if (d.loading && !s) return <Loading />
  if (!s) return <ErrorNote>{d.error || 'Could not load this skill.'}</ErrorNote>

  const act = async (path, opts) => {
    setBusy(true)
    setMsg(null)
    const r = await api(`/api/skills/${enc(name)}${path}`, opts)
    setBusy(false)
    if (!r.ok) setMsg(r.error)
    else setTyped('')
    d.reload?.()
    onChanged?.()
    return r.ok
  }
  const info = statusInfo(s.status)

  return (
    <section aria-label={`Review ${s.name}`} className="mt-3 space-y-3 border-t border-[var(--line)] pt-3 text-small text-tx-2" data-testid={`skill-review-${s.name}`}>
      <h3 ref={head} tabIndex={-1} className="text-body text-tx outline-none">{s.first_review ? 'First review' : 'Changed since you approved it'}</h3>
      {s.error && <ErrorNote>{s.error}</ErrorNote>}
      {s.description && <p>{s.description}</p>}
      <div>
        <p className="text-tx-3">What it will do</p>
        <ul className="mt-1 list-disc space-y-0.5 pl-5">{s.permissions.map((p, i) => <li key={i}>{p}</li>)}</ul>
        <p className="mt-1 text-tx-3">
          Areas: {s.domains.join(', ') || 'none'} · {s.egress === 'cloud' ? 'sends data to outside services' : 'stays on this computer'}
          {s.paths.length > 0 && <> · files under <code className="[overflow-wrap:anywhere]">{s.paths.join(', ')}</code></>}
        </p>
      </div>
      <div>
        <p className="text-tx-3">Steps, in order</p>
        <ol className="mt-1 space-y-1.5">
          {s.steps.map((st, i) => (
            <li key={i} className="rounded-ctl border border-[var(--line)] p-2" data-testid="skill-step">
              <div className="flex flex-wrap items-center gap-2">
                <span className="text-tx-3">{i + 1}.</span><code className="text-tx">{st.tool}</code>
                <Chip>{st.domain}</Chip><Chip tone={riskTone(st.risk)}>{riskLabel(st.risk)}</Chip>
              </div>
              <pre className="mt-1 whitespace-pre-wrap text-micro text-tx-3 [overflow-wrap:anywhere]">{JSON.stringify(st.args, null, 2)}</pre>
            </li>
          ))}
        </ol>
      </div>
      {Object.keys(s.slots).length > 0 && <p><span className="text-tx-3">Asks you for: </span>{Object.entries(s.slots).map(([k, v]) => v.label || k).join(', ')}</p>}
      {s.snippet && <p><span className="text-tx-3">Extra instruction to IRIS when it runs: </span>"{s.snippet}"</p>}
      <p className="text-tx-3">Say: {s.phrases.map((p) => `"${p}"`).join(', ') || 'no phrase'}</p>
      {!s.first_review && <div><p className="text-tx-3">Diff</p><Diff text={s.diff} /></div>}
      <p className="text-micro text-tx-3">SHA-256 <code className="[overflow-wrap:anywhere]" data-testid="skill-sha">{s.sha256}</code></p>
      {msg && <ErrorNote>{msg}</ErrorNote>}
      {s.status === 'pending' && (
        <form className="space-y-2" onSubmit={(e) => { e.preventDefault(); if (canApprove(s, typed) && !busy) act('/approve', { method: 'POST', body: { sha256: s.sha256, confirm_name: typed } }) }}>
          <label className="block text-tx-3" htmlFor={`confirm-${s.name}`}>Type <code className="text-tx">{s.name}</code> to approve exactly this version</label>
          <div className="flex flex-wrap gap-2">
            <input id={`confirm-${s.name}`} className={`${FIELD} max-w-[16rem]`} value={typed} onChange={(e) => setTyped(e.target.value)} autoComplete="off" spellCheck={false} />
            <button type="submit" className={BTN_SOLID} disabled={busy || !canApprove(s, typed)}>Approve</button>
          </div>
        </form>
      )}
      <div className="flex flex-wrap gap-2">
        {s.status === 'approved' && <button className={BTN} disabled={busy} onClick={() => act('/disable', { method: 'POST' })}>Disable</button>}
        {s.status === 'disabled' && <button className={BTN} disabled={busy} onClick={() => act('/enable', { method: 'POST' })}>Enable</button>}
        <button className={BTN} disabled={busy} onClick={async () => { if (await act('', { method: 'DELETE' })) onClose() }}>Delete skill</button>
        <button className={BTN} onClick={onClose}>Close</button>
      </div>
      <p className="text-micro text-tx-3">{info[2]} Deleting removes the folder from the hub.</p>
    </section>
  )
}

export default function SkillsView() {
  const list = useApi('/api/skills')
  const [open, setOpen] = useState(null)
  if (list.missing) return <Col><ViewHeader title="Skills" /><Empty title="This hub has no skills support yet" body="Update the hub to use them." /></Col>
  const skills = list.data?.skills || []
  const pending = skills.filter((s) => s.status === 'pending').length

  return (
    <Col>
      <ViewHeader title="Skills" note="Your own routines, kept as plain data files in the hub's skills folder. A new or edited skill stays off until you review and approve it here. Voice cannot approve a skill." />
      {list.error && <ErrorNote>{list.error}</ErrorNote>}
      {pending > 0 && <p role="status" className="mb-3 text-small text-st-acting">{pending} {pending === 1 ? 'skill needs' : 'skills need'} your review.</p>}
      {skills.length === 0 && !list.loading ? (
        <Empty title="No skills yet" body="Put a folder with a skill.json file in the hub's skills folder, then reopen this page." />
      ) : skills.map((s) => {
        const [label, tone] = statusInfo(s.status)
        const isOpen = open === s.name
        return (
          <article key={s.name} className="mb-3 rounded-card border border-[var(--line)] bg-ink-2 p-4" data-testid={`skill-${s.name}`}>
            <div className="flex flex-wrap items-center gap-2">
              <h2 className="min-w-0 text-lead text-tx [overflow-wrap:anywhere]">{s.title}</h2>
              <Chip tone={tone}>{label}</Chip>
              {s.failures > 0 && <Chip tone="fail">{s.failures} failed {s.failures === 1 ? 'run' : 'runs'}</Chip>}
              <button className={`${BTN} ml-auto`} aria-expanded={isOpen} aria-controls={`rv-${s.name}`} onClick={() => setOpen(isOpen ? null : s.name)}>
                {isOpen ? 'Hide' : s.status === 'pending' ? 'Review' : 'Details'}<span className="sr-only"> {s.title}</span>
              </button>
            </div>
            {s.error && !isOpen && <p className="mt-1 text-small text-tx-3 [overflow-wrap:anywhere]">{s.error}</p>}
            <div id={`rv-${s.name}`}>
              {isOpen && <Review name={s.name} onChanged={list.reload} onClose={() => { setOpen(null); list.reload?.() }} />}
            </div>
          </article>
        )
      })}
    </Col>
  )
}
