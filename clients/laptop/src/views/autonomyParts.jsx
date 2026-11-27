import { useCallback, useEffect, useRef, useState } from 'react'
import { plainText } from '../lib/autonomy'
import { api } from '../lib/rest'
import { BTN, BTN_SOLID, FIELD } from './parts'

// Untrusted text (email, web, file, tool output, model notes) is only ever shown through this: a <pre> of text with
// control and bidi characters removed. No links, no formatting, no HTML. dir="auto" so RTL text reads correctly.
export function Fenced({ text, max = 600, label = 'Untrusted text', className = '' }) {
  const t = plainText(text, max)
  if (!t) return null
  return (
    <pre
      dir="auto"
      aria-label={label}
      className={`whitespace-pre-wrap rounded-ctl border border-[var(--line)] bg-ink-1 px-2.5 py-1.5 font-mono text-micro leading-relaxed text-tx-2 [overflow-wrap:anywhere] ${className}`}
    >
      {t}
    </pre>
  )
}

// GET helper that reloads when `rev` changes (the store bumps slices on hub pushes). Never throws.
export function useFetch(path, rev = 0) {
  const [res, setRes] = useState(null)
  const alive = useRef(true)
  const load = useCallback(async () => {
    const r = await api(path)
    if (alive.current) setRes(r)
    return r
  }, [path])
  useEffect(() => {
    alive.current = true
    load()
    return () => { alive.current = false }
  }, [load, rev])
  return [res, load]
}

// "Type X to confirm": the confirm button stays disabled until the typed text matches. Esc cancels.
export function TypedConfirm({ token, prompt, verb, ok, busy, onConfirm, onCancel, danger = false }) {
  const [typed, setTyped] = useState('')
  const ref = useRef(null)
  useEffect(() => { ref.current?.focus() }, [])
  return (
    <form
      className="mt-3 rounded-card border border-st-acting/35 bg-st-acting/[0.05] p-3"
      onSubmit={(e) => { e.preventDefault(); if (ok(typed) && !busy) onConfirm(typed) }}
      onKeyDown={(e) => { if (e.key === 'Escape') { e.stopPropagation(); onCancel() } }}
    >
      <label className="block text-small text-tx-2">
        {prompt} <code className="rounded bg-ink-3 px-1.5 py-0.5 font-mono text-tx [overflow-wrap:anywhere]" dir="auto">{token}</code>
        <input ref={ref} value={typed} onChange={(e) => setTyped(e.target.value)} autoComplete="off" autoCapitalize="off" spellCheck={false} className={`${FIELD} mt-2`} aria-label={`Type to confirm: ${plainText(token, 80)}`} />
      </label>
      <div className="mt-3 flex flex-wrap gap-2">
        <button type="submit" disabled={!ok(typed) || busy} className={`${BTN_SOLID} ${danger ? 'bg-st-fail/20' : ''}`}>{verb}</button>
        <button type="button" onClick={onCancel} className={BTN}>Cancel</button>
      </div>
    </form>
  )
}

export function ViewOnlyNote() {
  return <p className="mt-2 text-small text-tx-3" data-testid="view-only">View only: this device does not have admin access, so it cannot change anything here.</p>
}

// Power-user facts of an approval (raw tool id, exact arguments, frozen hash) behind one disclosure. Open by default when
// the action came from outside content, because the typed confirmation is about exactly these facts.
export function ApprovalDetails({ v, open = false }) {
  return (
    <details open={open || v.needsTyping} className="mt-2 text-micro text-tx-3" data-testid="approval-details">
      <summary className="cursor-pointer select-none text-small text-tx-2 hover:text-tx">Details</summary>
      <p className="mt-1.5 [overflow-wrap:anywhere]">Tool id <code className="font-mono text-tx-2">{v.tool}</code></p>
      <h4 className="mt-2 text-micro text-tx-3">Exact arguments</h4>
      <Fenced text={v.argsText} max={2000} label="Arguments to be run" className="mt-1 max-h-48 overflow-auto" />
      <p className="mt-2 [overflow-wrap:anywhere]">Frozen hash <code className="font-mono text-tx-2" data-testid="args-hash">{v.hash || 'missing'}</code></p>
    </details>
  )
}
