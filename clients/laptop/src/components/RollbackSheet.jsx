import { useEffect, useRef, useState } from 'react'
import { api } from '../lib/rest'
import { useApi } from '../lib/useApi'
import { BTN, BTN_SOLID, ErrorNote, Loading } from '../views/parts'
import {
  GROUPS, canRollBack, canTick, groupPreview, keptText, middleTruncate, resolveTicks, resultLine, rollbackError, rollbackLabel, rollbackRequest,
  tickedRows, toggleTick, undoOutcome,
} from '../lib/checkpoints'
import { ROLLBACK_UNDO_MS, showUndo } from '../lib/undoToast'

const enc = encodeURIComponent

// "Undo the rollback": the hub kept a snapshot of what the rollback overwrote (pre_rollback_id). Undoing is another rollback,
// of exactly the preview the hub gives for that snapshot.
async function undoRollback(preId) {
  const pv = await api(`/api/checkpoints/${enc(preId)}`)
  if (!pv.ok || !pv.data?.preview_hash) return undoOutcome({ ok: false })
  return undoOutcome(await api(`/api/checkpoints/${enc(preId)}/rollback`, { method: 'POST', body: { preview_hash: pv.data.preview_hash } }))
}

// Rollback preview (r7 5.5): a right side sheet on desktop, a bottom sheet on a phone. It shows exactly what would change,
// grouped by outcome. Conflict rows (files you changed since) start unticked; the button counts the ticks.
export default function RollbackSheet({ checkpoint, onClose, onDone }) {
  const pv = useApi(`/api/checkpoints/${enc(checkpoint.id)}`)
  const [saved, setSaved] = useState(null) // {hash, set}: the owner's ticks, valid for that one preview only
  const [stale, setStale] = useState(false) // a 409 happened and the fresh preview has not arrived yet
  const [state, setState] = useState({ busy: false, error: '', result: null })
  const ref = useRef(null)

  useEffect(() => {
    const prev = document.activeElement
    ref.current?.focus()
    return () => { if (prev && document.contains(prev)) prev.focus?.() }
  }, [])

  const data = pv.data?.rows ? pv.data : null
  const set = resolveTicks(data, saved)
  const groups = data ? groupPreview(data) : null
  const n = data ? tickedRows(data, set).length : 0

  const onKey = (e) => {
    if (e.key === 'Escape') { e.stopPropagation(); onClose() }
    if (e.key !== 'Tab') return
    const f = [...ref.current.querySelectorAll('button:not([disabled]),input:not([disabled])')]
    if (!f.length) return
    const first = f[0]
    const last = f[f.length - 1]
    if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus() }
    else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus() }
  }

  const run = async () => {
    setState((s) => ({ ...s, busy: true, error: '' }))
    const r = await api(`/api/checkpoints/${enc(checkpoint.id)}/rollback`, { method: 'POST', body: rollbackRequest(data, set) })
    if (r.ok) {
      setState({ busy: false, error: '', result: r.data })
      onDone?.(r.data)
      const pre = r.data?.pre_rollback_id
      showUndo({ text: resultLine(r.data), ms: ROLLBACK_UNDO_MS, onUndo: pre ? () => undoRollback(pre) : undefined })
      return
    }
    // 409: the files moved on. Stay locked until the NEW preview is in. Ticks belong to one preview hash, so the new
    // preview starts from its own defaults (a file that is now "changed since" comes back unticked) and the old one is never sent again.
    setState({ busy: false, error: rollbackError(r.status, r.error), result: null })
    if (r.status === 409) {
      setStale(true)
      setSaved(null)
      try { await pv.reload() } finally { setStale(false) }
    }
  }

  return (
    <div className="fixed inset-0 z-40 flex justify-end max-md:items-end" data-testid="rollback-sheet">
      <div className="absolute inset-0 bg-black/40 md:bg-transparent" onClick={onClose} aria-hidden="true" />
      <div
        ref={ref}
        role="dialog"
        aria-modal="true"
        aria-labelledby="rollback-title"
        tabIndex={-1}
        onKeyDown={onKey}
        className="sheet-in relative flex h-full w-[min(440px,100vw)] flex-col border-l border-[var(--line-strong)] bg-ink-1 shadow-[0_16px_40px_-16px_rgba(0,0,0,0.6)] outline-none max-md:h-[85dvh] max-md:w-full max-md:rounded-t-card max-md:border-l-0 max-md:border-t"
      >
        <header className="flex items-start gap-3 px-5 pb-3 pt-5">
          <div className="min-w-0 flex-1">
            <h3 id="rollback-title" className="text-title text-tx">Roll back this task</h3>
            <p className="mt-1 text-small text-tx-3">{keptText(data?.checkpoint || checkpoint)}</p>
          </div>
          <button type="button" onClick={onClose} className={`${BTN} [@media(pointer:coarse)]:min-h-11`}>Close</button>
        </header>
        <div className="min-h-0 flex-1 overflow-y-auto px-5 pb-4">
          {pv.loading && !data && <Loading />}
          {pv.error && <ErrorNote>{pv.error}</ErrorNote>}
          {pv.missing && <p className="text-body text-tx-3">This hub does not offer rollback yet.</p>}
          {state.error && <div role="alert"><ErrorNote>{state.error}</ErrorNote></div>}
          {state.result && <p role="status" className="mb-3 text-body text-tx">{resultLine(state.result)}</p>}
          {groups && GROUPS.map((g) => {
            const rows = groups[g.id]
            if (!rows.length) return null
            return (
              <section key={g.id} className="mt-4" aria-label={g.title}>
                <h4 className="text-small font-medium text-tx-2">{g.title} <span className="tnum text-tx-3">({rows.length})</span></h4>
                {g.hint && <p className="text-micro text-tx-3">{g.hint}</p>}
                <ul className="mt-1.5 space-y-1">
                  {rows.slice(0, 200).map((r) => (
                    <li key={r.path_key}>
                      <label className={`flex items-start gap-2.5 rounded-ctl px-1 py-1.5 [@media(pointer:coarse)]:min-h-11 ${canTick(r) ? '' : 'opacity-70'}`}>
                        <input type="checkbox" checked={set.has(r.path_key)} disabled={!canTick(r) || state.busy || stale || !!state.result} onChange={() => setSaved({ hash: data.preview_hash, set: toggleTick(set, r) })} className="mt-1 h-4 w-4 shrink-0" />
                        <span className="min-w-0 flex-1">
                          <span className="block font-mono text-small text-tx [overflow-wrap:anywhere]" title={r.display}>{middleTruncate(r.display)}</span>
                          {r.detail && <span className="block text-micro text-tx-3">{r.detail}</span>}
                        </span>
                      </label>
                    </li>
                  ))}
                </ul>
                {rows.length > 200 && <p className="text-micro text-tx-3">And {rows.length - 200} more.</p>}
              </section>
            )
          })}
          {data && Array.isArray(data.not_covered) && data.not_covered.length > 0 && (
            <section className="mt-5" aria-label="Cannot be rolled back">
              <h4 className="text-small font-medium text-tx-2">Can't roll back</h4>
              <ul className="mt-1 space-y-1 text-small text-tx-3">{data.not_covered.map((p, i) => <li key={i} className="[overflow-wrap:anywhere]">{p}</li>)}</ul>
            </section>
          )}
          {groups && !state.result && !groups.restore.length && !groups.remove.length && !groups.conflict.length && <p className="mt-4 text-body text-tx-3">There is nothing left to put back.</p>}
          {data?.limits && <p className="mt-5 text-micro text-tx-3">{data.limits}</p>}
        </div>
        <footer className="flex items-center gap-2 border-t border-[var(--line)] px-5 py-3">
          {state.result ? (
            <button type="button" onClick={onClose} className={`${BTN_SOLID} ml-auto`}>Done</button>
          ) : (
            <>
              <button type="button" onClick={onClose} className={BTN}>Cancel</button>
              <button type="button" onClick={run} disabled={!canRollBack({ pv: data, ticks: set, busy: state.busy, stale })} className={`${BTN_SOLID} ml-auto [@media(pointer:coarse)]:min-h-11`}>
                {state.busy ? 'Rolling back...' : rollbackLabel(n)}
              </button>
            </>
          )}
        </footer>
      </div>
    </div>
  )
}
