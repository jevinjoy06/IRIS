import { useMemo, useRef, useState } from 'react'
import { useApi, asList } from '../lib/useApi'
import { ViewHeader, Empty, Loading, RestNote, Chip, ErrorNote, BTN, BTN_SOLID, FIELD, SearchField, pillToggle, usePaged, MoreButton } from './parts'
import { api } from '../lib/rest'
import { sanitizeText } from '../lib/util'
import { useStore } from '../lib/store'

function parseTags(t) {
  if (Array.isArray(t)) return t
  if (typeof t === 'string') {
    try {
      const v = JSON.parse(t)
      return Array.isArray(v) ? v : []
    } catch {
      return []
    }
  }
  return []
}

// Where a note came from. The hub records this per fact (hub/memory.py provenance); old rows have none.
export const SOURCE_META = {
  user_said: { label: 'you said this', tone: 'ok' },
  user_confirmed: { label: 'you confirmed', tone: 'ok' },
  inferred: { label: 'IRIS inferred', tone: 'warn' },
}
export const sourceMeta = (src) => SOURCE_META[src] || { label: 'older note', tone: 'plain' }

function FactRow({ f, onSave, onForget }) {
  const raw = f.content || f.fact || f.text || ''
  const text = sanitizeText(raw) || '(empty note)'
  const tags = parseTags(f.tags)
  const [editing, setEditing] = useState(false)
  const [draft, setDraft] = useState(raw)
  const [confirm, setConfirm] = useState(false)
  const src = sourceMeta(f.source)
  const save = () => {
    const v = draft.trim()
    if (!v) return
    setEditing(false)
    if (v !== raw) onSave(f, { content: v })
  }
  return (
    <li className="group border-t border-[var(--line)] py-3.5">
      {editing ? (
        <div>
          <textarea
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Escape') { e.stopPropagation(); setEditing(false) }
              else if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) save()
            }}
            aria-label="Edit fact"
            rows={3}
            autoFocus
            className={`${FIELD} resize-y`}
          />
          <div className="mt-2 flex gap-2">
            <button onClick={save} disabled={!draft.trim()} className={BTN_SOLID}>Save</button>
            <button onClick={() => { setDraft(raw); setEditing(false) }} className={BTN}>Cancel</button>
            <span className="ml-auto self-center text-micro text-tx-3">Ctrl+Enter saves, Esc cancels</span>
          </div>
        </div>
      ) : (
        <p className={`text-lead leading-relaxed [overflow-wrap:anywhere] ${raw ? 'text-tx' : 'text-tx-3'}`}>{text}</p>
      )}
      <div className="mt-1.5 flex flex-wrap items-center gap-2 text-micro text-tx-3">
        {f.tier && <Chip tone={f.tier === 'core' ? 'info' : 'plain'}>{f.tier}</Chip>}
        <Chip tone={src.tone}>{src.label}</Chip>
        {typeof f.importance === 'number' && <span className="tnum">importance {f.importance.toFixed(2)}</span>}
        {tags.map((t) => (
          <span key={t} className="max-w-[16rem] truncate font-mono">#{sanitizeText(String(t))}</span>
        ))}
        {!editing && (
          <span className="ml-auto flex items-center gap-1">
            {confirm ? (
              <>
                <button onClick={() => onForget(f)} className="press rounded-full bg-st-fail/90 px-3 py-0.5 text-small font-medium text-ink-0 hover:bg-st-fail">Forget it</button>
                <button onClick={() => setConfirm(false)} className="press px-2 text-small text-tx-3 hover:text-tx">Keep</button>
              </>
            ) : (
              <>
                {!f.redacted && <button onClick={() => { setDraft(raw); setEditing(true) }} className="press rounded-full px-2.5 py-0.5 text-small text-tx-3 hover:text-tx" aria-label={`Edit: ${text.slice(0, 40)}`}>Edit</button>}
                <button onClick={() => setConfirm(true)} className="press rounded-full px-2.5 py-0.5 text-small text-tx-3 hover:text-st-fail" aria-label={`Forget: ${text.slice(0, 40)}`}>Forget</button>
              </>
            )}
          </span>
        )}
      </div>
    </li>
  )
}

function ProcedureRow({ p }) {
  const goal = p.goal || p.name || p.title || 'Procedure'
  let steps = p.steps
  if (typeof steps === 'string') {
    try {
      steps = JSON.parse(steps)
    } catch {
      steps = [steps]
    }
  }
  steps = Array.isArray(steps) ? steps : []
  const uses = p.uses ?? p.success_count ?? p.use_count
  return (
    <li className="border-t border-[var(--line)] py-4">
      <div className="flex items-baseline gap-3">
        <p className="min-w-0 text-lead text-tx [overflow-wrap:anywhere]">{sanitizeText(String(goal))}</p>
        {uses != null && <span className="ml-auto text-micro text-tx-3 tnum">used {uses}x</span>}
      </div>
      {steps.length > 0 && (
        <ol className="mt-2 space-y-1 pl-0">
          {steps.map((s, i) => (
            <li key={i} className="flex gap-3 text-small leading-relaxed text-tx-2">
              <span className="w-4 shrink-0 text-right font-mono text-tx-3">{i + 1}</span>
              <span className="min-w-0 [overflow-wrap:anywhere]">{sanitizeText(typeof s === 'string' ? s : s.title || s.tool || JSON.stringify(s))}</span>
            </li>
          ))}
        </ol>
      )}
    </li>
  )
}

export default function MemoryView() {
  const [tab, setTab] = useState('facts')
  const vp = useStore((s) => s.viewParam)
  const [q, setQ] = useState(vp.q || '')
  const facts = useApi('/api/facts')
  const procs = useApi('/api/procedures')
  const res = tab === 'facts' ? facts : procs
  // Optimistic edits: applied on top of the server list at once, rolled back (with a message) if the hub refuses.
  const [local, setLocal] = useState({ patch: {}, gone: [] })
  const [err, setErr] = useState('')
  const seq = useRef(0)
  const mutate = async (f, apply, call, failText) => {
    const id = f.id
    const before = local
    setErr('')
    setLocal((l) => apply(l))
    const r = await call()
    if (!r.ok && !(r.status === 404)) {
      setLocal(before)
      setErr(`${failText} ${r.error || ''}`.trim())
    } else {
      seq.current += 1
      facts.reload()
    }
    return id
  }
  const saveFact = (f, patch) =>
    mutate(f, (l) => ({ ...l, patch: { ...l.patch, [f.id]: { ...l.patch[f.id], ...patch } } }), () => api(`/api/facts/${f.id}`, { method: 'PATCH', body: patch }), 'Could not save that note, so it was put back.')
  const forgetFact = (f) =>
    mutate(f, (l) => ({ ...l, gone: [...l.gone, f.id] }), () => api(`/api/facts/${f.id}`, { method: 'DELETE' }), 'Could not forget that note, so it is still here.')
  const items = useMemo(() => {
    let list = asList(res.data, tab)
    if (tab === 'facts') list = list.filter((x) => !local.gone.includes(x.id)).map((x) => (local.patch[x.id] ? { ...x, ...local.patch[x.id] } : x))
    const needle = q.trim().toLowerCase()
    return needle ? list.filter((x) => JSON.stringify(x).toLowerCase().includes(needle)) : list
  }, [res.data, tab, q, local])
  const pg = usePaged(items, `${tab}|${q}`)

  return (
    <div className="flex h-full min-h-0 flex-col">
      <ViewHeader title="Memory" note="What IRIS remembers about you, and the procedures it has learned by doing.">
        <SearchField value={q} onChange={setQ} label="Filter memory" />
      </ViewHeader>
      <div className="flex max-w-col gap-1 px-8 pb-3" role="tablist">
        {[
          ['facts', 'Facts'],
          ['procedures', 'Procedures'],
        ].map(([id, label]) => (
          <button
            key={id}
            role="tab"
            aria-selected={tab === id}
            onClick={() => setTab(id)}
            className={pillToggle(tab === id)}
          >
            {label}
          </button>
        ))}
      </div>
      {err && (
        <div className="max-w-col px-8 pb-3">
          <ErrorNote>{err}</ErrorNote>
        </div>
      )}
      <div className="min-h-0 flex-1 overflow-y-auto pb-10">
        {res.loading && !res.data ? (
          <Loading />
        ) : res.missing || res.error ? (
          <RestNote res={res} what={tab === 'facts' ? 'Facts' : 'Procedures'} />
        ) : items.length === 0 ? (
          <Empty title={q ? 'Nothing matches that filter' : tab === 'facts' ? 'No facts stored yet' : 'No procedures learned yet'} body={!q && tab === 'procedures' ? 'After IRIS completes a task it distills what worked, so repeat tasks go faster.' : undefined} />
        ) : (
          <div className="max-w-col px-8">
            <ul>{pg.shown.map((x, i) => (tab === 'facts' ? <FactRow key={x.id ?? i} f={x} onSave={saveFact} onForget={forgetFact} /> : <ProcedureRow key={x.id ?? i} p={x} />))}</ul>
            <MoreButton rest={pg.rest} onMore={pg.more} />
          </div>
        )}
      </div>
    </div>
  )
}
