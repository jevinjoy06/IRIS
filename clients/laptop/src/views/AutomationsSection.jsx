import { useState } from 'react'
import { api } from '../lib/rest'
import { ruleCanEnable, ruleToken, ruleView, writeError } from '../lib/refresh'
import { BTN, BTN_SOLID, Chip, OutsideChip, Empty, ErrorNote, Loading, RestNote } from './parts'
import { Fenced, TypedConfirm, useFetch } from './autonomyParts'

// Trigger rules ("when X happens, do Y"). A rule only runs when enabled, and enabling is always typed: the owner
// types the exact rule name, so no tap (and no tainted proposal) can switch automation on by itself.
export default function AutomationsSection({ writable, onDenied }) {
  const [res, reload] = useFetch('/api/automations')
  const [err, setErr] = useState('')
  const [busy, setBusy] = useState('')
  const [typing, setTyping] = useState(null)

  const call = async (rule, verb, body) => {
    setBusy(rule.id)
    setErr('')
    const r = await api(`/api/automations/${encodeURIComponent(rule.id)}/${verb}`, { method: 'POST', body: body ?? {} })
    setBusy('')
    if (!r.ok) { onDenied(r); setErr(writeError(r)); if ([404, 409].includes(r.status)) reload(); return }
    setTyping(null)
    reload()
  }

  if (!res) return <Loading />
  if (!res.ok) return <RestNote res={res} what="Automations" />
  const rules = (Array.isArray(res.data?.rules) ? res.data.rules : []).filter((r) => r.status !== 'deleted')
  if (!rules.length) return <Empty title="No automations" body="Rules let IRIS react to things, like a schedule or a new email. When IRIS suggests one it appears here, switched off, until you enable it." />
  const proposed = rules.filter((r) => r.status === 'proposed')
  const others = rules.filter((r) => r.status !== 'proposed')
  const item = (r) => {
    const v = ruleView(r)
    return (
      <li key={v.id} data-rule={v.id} className="rounded-card border border-[var(--line)] bg-ink-1 p-4">
        <div className="flex flex-wrap items-start gap-x-3 gap-y-2">
          <div className="min-w-0 flex-1 basis-56">
            <h4 dir="auto" className="text-body font-medium text-tx [overflow-wrap:anywhere]">{v.name}</h4>
            <p className="mt-1 flex flex-wrap items-center gap-1.5 text-micro text-tx-3">
              <Chip tone={v.tone}>{v.statusLabel}</Chip>
              {v.tainted && <OutsideChip />}
              {v.origin === 'proposal' && <Chip>suggested by IRIS</Chip>}
              <span className="[overflow-wrap:anywhere]">{[v.when, v.act && `then ${v.act}`].filter(Boolean).join(', ')}</span>
            </p>
          </div>
          {writable && (
            <div className="flex flex-wrap gap-2">
              {!v.enabled && <button disabled={!!busy} onClick={() => setTyping(v.id)} className={BTN_SOLID} aria-expanded={typing === v.id} aria-label={`Enable: ${v.name}`}>Enable...</button>}
              {v.enabled && <button disabled={!!busy} onClick={() => call(r, 'disable')} className={BTN} aria-label={`Disable: ${v.name}`}>Disable</button>}
            </div>
          )}
        </div>
        {r.goal_template?.spec && <Fenced text={r.goal_template.spec} max={400} label="What the rule would ask for" className="mt-3" />}
        {writable && typing === v.id && (
          <TypedConfirm token={ruleToken(r)} prompt="To turn this rule on, type its exact name:" verb="Enable rule" busy={!!busy}
            ok={(t) => ruleCanEnable(r, t)} onConfirm={(t) => call(r, 'enable', { confirm_name: t.trim() })} onCancel={() => setTyping(null)} />
        )}
      </li>
    )
  }
  return (
    <div>
      <div aria-live="polite">{err && <ErrorNote className="mb-3">{err}</ErrorNote>}</div>
      {proposed.length > 0 && (
        <>
          <h3 className="mb-2 text-lead text-tx-2">Proposed <span className="tnum text-tx-3">({proposed.length})</span></h3>
          <p className="mb-3 text-small text-tx-3">These are off. Nothing runs until you enable it.</p>
          <ul aria-label="Proposed rules" className="space-y-3">{proposed.slice(0, 50).map(item)}</ul>
        </>
      )}
      {others.length > 0 && (
        <>
          <h3 className={`mb-2 text-lead text-tx-2 ${proposed.length ? 'mt-8' : ''}`}>Rules <span className="tnum text-tx-3">({others.length})</span></h3>
          <ul aria-label="Rules" className="space-y-3">{others.slice(0, 50).map(item)}</ul>
        </>
      )}
    </div>
  )
}
