import { useState } from 'react'
import { api } from '../lib/rest'
import { useApi } from '../lib/useApi'
import { showText } from '../lib/preview'
import { Loading, RestNote, Chip, ErrorNote, BTN } from './parts'

// Autonomy health (C26): what IRIS got wrong, recovered from and how the owner is being interrupted. Read-only numbers;
// the one write is "Add to test set": preview the REDACTED item, approve it, and only then it is saved locally.
// It needs the eval-corpus consent switch (Settings); with it off the button explains that instead of reading anything.

export function summarizeDetectors(det) {
  return Object.entries(det || {}).filter(([, v]) => v.flagged > 0).map(([k, v]) => ({ name: k, flagged: v.flagged, recovered: v.recovered }))
}

function FlaggedRow({ f, consent }) {
  const [st, setSt] = useState({ phase: 'idle', item: null, sha: '', error: null })
  const preview = async () => {
    const r = await api('/api/health/autonomy/corpus/preview', { method: 'POST', body: { session_id: f.session_id, turn: f.turn } })
    if (r.ok) setSt({ phase: 'preview', item: r.data.item, sha: r.data.sha, error: null })
    else setSt({ phase: 'idle', item: null, sha: '', error: r.data?.detail || r.error || 'Could not preview.' })
  }
  const add = async () => {
    const r = await api('/api/health/autonomy/corpus', { method: 'POST', body: { session_id: f.session_id, turn: f.turn, sha: st.sha } })
    if (r.ok) setSt({ phase: 'added', item: null, sha: '', error: null })
    else setSt({ ...st, error: r.data?.detail || r.error || 'Could not save.' })
  }
  return (
    <li className="border-t border-[var(--line)] py-3" data-testid="flagged-turn">
      <div className="flex items-center gap-3">
        <Chip>{f.detector}</Chip>
        <p className="min-w-0 flex-1 truncate text-small text-tx-3">{showText(f.detail || '').text}</p>
        {st.phase === 'added' ? <Chip>in test set</Chip> : (
          <button className={BTN} disabled={!consent} title={consent ? '' : 'Turn on the eval corpus in Settings first'} onClick={preview}>Add to test set</button>
        )}
      </div>
      {st.phase === 'preview' && (
        <div className="mt-2 rounded-ctl border border-[var(--line)] p-3 text-small text-tx-2" data-testid="corpus-preview">
          <p className="text-tx-3">This redacted copy is what will be saved on this machine:</p>
          <p className="mt-1">You: {showText(st.item.user).text}</p>
          <p>IRIS: {showText(st.item.assistant).text}</p>
          <div className="mt-2 flex gap-2"><button className={BTN} onClick={add}>Save this</button>
            <button className={BTN} onClick={() => setSt({ phase: 'idle', item: null, sha: '', error: null })}>Cancel</button></div>
        </div>
      )}
      {st.error && <ErrorNote className="mt-2">{showText(String(st.error)).text}</ErrorNote>}
    </li>
  )
}

export default function AutonomyHealthSection() {
  const h = useApi('/api/health/autonomy', { poll: 60000 })
  const fl = useApi('/api/health/autonomy/flagged')
  if (h.loading && !h.data) return <Loading />
  if (h.missing || h.error) return <RestNote res={h} what="Autonomy health" />
  const d = h.data
  const det = summarizeDetectors(d.detectors)
  return (
    <section className="max-w-col px-8 pt-6" data-testid="autonomy-health">
      <h2 className="text-lead text-tx">How IRIS is doing</h2>
      {d.model_server_struggling && <p className="mt-1 text-small text-tx-2">The model server is struggling; background work is paused for a few minutes.</p>}
      <p className="mt-2 text-small text-tx-3">
        Tasks (7 days): {Object.entries(d.outcomes?.mix || {}).map(([k, v]) => `${k} ${v}`).join(', ') || 'none yet'}.
        {' '}Approval prompts per day: {d.approval_prompts_per_day ?? 'n/a'}.
        {' '}Background GPU seconds: {d.background_gpu_s ?? 'n/a'}.
      </p>
      <p className="mt-1 text-small text-tx-3">
        {d.detectors_enabled ? (det.length ? det.map((x) => `${x.name} ${x.flagged} (recovered ${x.recovered})`).join(', ') : 'Self-checks found nothing.') : 'Self-checks are off.'}
      </p>
      {d.self_eval?.count > 0 && <p className="mt-1 text-small text-tx-3">Self-eval average: {Object.entries(d.self_eval.avg).map(([k, v]) => `${k} ${v}`).join(', ')}.</p>}
      <p className="mt-1 text-small text-tx-3">Audit log: {d.audit_chain?.ok ? 'intact' : 'needs a look'}.</p>
      {(fl.data?.flagged || []).length > 0 && (
        <ul className="mt-4">{fl.data.flagged.map((f) => <FlaggedRow key={f.id} f={f} consent={!!fl.data.corpus_consent} />)}</ul>
      )}
    </section>
  )
}
