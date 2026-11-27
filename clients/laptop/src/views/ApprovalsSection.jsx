import { useState } from 'react'
import { api } from '../lib/rest'
import { useStore } from '../lib/store'
import { approvalCanSubmit, approvalView, writeError } from '../lib/refresh'
import { BTN, BTN_SOLID, Chip, OutsideChip, Empty, ErrorNote, Loading, RestNote } from './parts'
import { ApprovalDetails, TypedConfirm, useFetch } from './autonomyParts'

// Pending approvals: the exact tool and arguments the hub froze, plus the hash they are bound to. Approving
// approves THAT call only. A tainted approval (its content came from mail, web, files...) cannot be approved in one
// tap: the owner types the tail of the frozen-args hash first. There is no "approve all".
export default function ApprovalsSection({ writable, onDenied }) {
  const rev = useStore((s) => s.approvals)
  const [res, reload] = useFetch('/api/approvals?status=pending', rev)
  const [err, setErr] = useState('')
  const [busy, setBusy] = useState('')
  const [typing, setTyping] = useState(null)

  const decide = async (a, approve) => {
    setBusy(a.id)
    setErr('')
    const r = await api(`/api/approvals/${encodeURIComponent(a.id)}/decide`, { method: 'POST', body: { approve } })
    setBusy('')
    if (!r.ok) { onDenied(r); setErr(writeError(r)); if ([404, 409, 410].includes(r.status)) reload(); return }
    setTyping(null)
    reload()
  }

  if (!res) return <Loading />
  if (res.status === 403 || res.status === 401) return <Empty title="Approvals are for admin devices" body="This device can watch goals but cannot see or answer approvals. Open IRIS on your admin device." />
  if (!res.ok) return <RestNote res={res} what="Approvals" />
  const list = Array.isArray(res.data?.approvals) ? res.data.approvals : []
  if (!list.length) return <Empty title="Nothing waiting on you" body="When a goal or rule needs to send, delete, buy or touch something sensitive, the exact action appears here for you to approve or deny." />
  return (
    <div>
      <div aria-live="polite">{err && <ErrorNote className="mb-3">{err}</ErrorNote>}</div>
      <p className="mb-3 text-small text-tx-3">Each approval covers one exact action. Approvals that came from outside content need a typed confirmation.</p>
      <ul aria-label="Pending approvals" className="space-y-3">
        {list.slice(0, 50).map((a) => {
          const v = approvalView(a)
          return (
            <li key={v.id} data-approval={v.id} className={`rounded-card border p-4 ${v.ac || v.tainted ? 'border-st-acting/40 bg-st-acting/[0.04]' : 'border-[var(--line)] bg-ink-1'}`}>
              <div className="flex flex-wrap items-center gap-1.5">
                <span className="text-body font-medium text-tx [overflow-wrap:anywhere]">{v.title}</span>
                {v.ac && <Chip tone="fail">always asks</Chip>}
                {v.risk && <Chip tone={v.ac ? 'fail' : 'plain'}>{v.risk}</Chip>}
                {v.tainted && <OutsideChip />}
                {v.parked && <Chip>waiting for you</Chip>}
              </div>
              {v.summary && <p dir="auto" className="mt-2 text-small text-tx-2 [overflow-wrap:anywhere]">{v.summary}</p>}
              <ApprovalDetails v={v} />
              <p className="mt-1 text-micro text-tx-3">{[v.goal && 'from a goal', v.source && `via ${v.source}`, v.expires && `expires ${v.expires}`].filter(Boolean).join(' · ')}</p>
              {writable ? (
                <>
                  <div className="mt-3 flex flex-wrap gap-2">
                    {v.needsTyping ? (
                      <button disabled={!!busy} onClick={() => setTyping(v.id)} className={BTN_SOLID} aria-expanded={typing === v.id}>Review and approve</button>
                    ) : (
                      <button disabled={!!busy} onClick={() => decide(a, true)} className={BTN_SOLID} aria-label={`Approve: ${v.title}`}>Approve</button>
                    )}
                    <button disabled={!!busy} onClick={() => decide(a, false)} className={BTN} aria-label={`Deny: ${v.title}`}>Deny</button>
                  </div>
                  {typing === v.id && v.needsTyping && (
                    <TypedConfirm token={v.token || '(no hash: cannot approve)'} prompt="This came from outside content. To approve exactly this action, type" verb="Approve this action" busy={!!busy}
                      ok={(t) => approvalCanSubmit(a, t)} onConfirm={() => decide(a, true)} onCancel={() => setTyping(null)} />
                  )}
                </>
              ) : <p className="mt-3 text-small text-tx-3">View only.</p>}
            </li>
          )
        })}
      </ul>
      {list.length > 50 && <p className="mt-2 text-small text-tx-3">Showing 50 of {list.length}. Answer these first.</p>}
    </div>
  )
}
