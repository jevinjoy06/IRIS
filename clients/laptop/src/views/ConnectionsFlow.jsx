import { useCallback, useEffect, useRef, useState } from 'react'
import { api } from '../lib/rest'
import { egressText, flowOutcome, formatCountdown, normalizeStart, validatePastedUrl, flowError } from '../lib/connectors'
import { sanitizeText } from '../lib/util'
import Icon from '../components/Icon'
import { BTN, BTN_SOLID, FIELD, ErrorNote } from './parts'

// A small accessible modal: focus moves in, Tab stays inside, Esc closes, focus returns to the opener.
export function Modal({ title, onClose, children, label }) {
  const ref = useRef(null)
  useEffect(() => {
    const prev = document.activeElement
    const first = ref.current?.querySelector('[data-autofocus], button, input, a[href]')
    first?.focus()
    const onKey = (e) => {
      if (e.key === 'Escape') {
        e.stopPropagation()
        onClose()
      } else if (e.key === 'Tab') {
        const f = [...(ref.current?.querySelectorAll('button:not([disabled]), input:not([disabled]), a[href], [tabindex="0"]') || [])]
        if (!f.length) return
        const i = f.indexOf(document.activeElement)
        if (e.shiftKey && i <= 0) { e.preventDefault(); f[f.length - 1].focus() }
        else if (!e.shiftKey && i === f.length - 1) { e.preventDefault(); f[0].focus() }
      }
    }
    document.addEventListener('keydown', onKey, true)
    return () => {
      document.removeEventListener('keydown', onKey, true)
      if (prev instanceof HTMLElement) prev.focus()
    }
  }, [onClose])
  return (
    <div className="fixed inset-0 z-50 grid place-items-center bg-black/55 p-4" onMouseDown={(e) => e.target === e.currentTarget && onClose()}>
      <div ref={ref} role="dialog" aria-modal="true" aria-label={label || title} className="rise max-h-[90vh] w-full max-w-[480px] overflow-y-auto rounded-card border border-[var(--line-strong)] bg-ink-1 p-5 shadow-raise">
        <div className="flex items-start gap-3">
          <h3 className="min-w-0 flex-1 text-title text-tx [overflow-wrap:anywhere]">{title}</h3>
          <button onClick={onClose} aria-label="Close" className="press -mr-1 grid h-7 w-7 shrink-0 place-items-center rounded-full text-tx-3 hover:text-tx">
            <Icon name="x" size={14} />
          </button>
        </div>
        {children}
      </div>
    </div>
  )
}

function Spinner({ label }) {
  return (
    <span role="status" className="inline-flex items-center gap-2 text-small text-tx-3">
      <span aria-hidden className="h-3.5 w-3.5 animate-spin rounded-full border-2 border-[var(--line-strong)] border-t-st-idle motion-reduce:animate-none" />
      {label}
    </span>
  )
}

function CopyButton({ text, label }) {
  const [done, setDone] = useState(false)
  return (
    <button
      type="button"
      className={BTN}
      onClick={async () => {
        try {
          await navigator.clipboard.writeText(text)
          setDone(true)
          setTimeout(() => setDone(false), 1500)
        } catch {
          setDone(false)
        }
      }}
    >
      {done ? 'Copied' : label}
    </button>
  )
}

// Counts down from `seconds`; calls onExpired once at zero. 0 = no expiry.
function useCountdown(seconds, active, onExpired) {
  const [left, setLeft] = useState(seconds)
  const cb = useRef(onExpired)
  cb.current = onExpired
  useEffect(() => {
    setLeft(seconds)
    if (!seconds || !active) return
    const end = Date.now() + seconds * 1000
    const t = setInterval(() => {
      const l = Math.max(0, Math.round((end - Date.now()) / 1000))
      setLeft(l)
      if (l <= 0) {
        clearInterval(t)
        cb.current?.()
      }
    }, 500)
    return () => clearInterval(t)
  }, [seconds, active])
  return left
}

function DeviceStep({ start, onPoll, onExpired }) {
  const left = useCountdown(start.expiresIn, true, onExpired)
  useEffect(() => {
    const t = setInterval(onPoll, start.interval * 1000)
    return () => clearInterval(t)
  }, [onPoll, start.interval])
  return (
    <div className="mt-4" data-testid="flow-device">
      <p className="text-body text-tx-2">{start.message ? sanitizeText(start.message) : 'Open the link on any device, sign in, and enter this code.'}</p>
      <p className="mt-4 select-all rounded-card border border-[var(--line-strong)] bg-ink-2 py-3 text-center font-mono text-code tracking-[0.2em] text-tx" aria-label={`Code ${start.userCode.split('').join(' ')}`} data-testid="flow-code">
        {start.userCode}
      </p>
      <p className="mt-3 break-all text-center font-mono text-small text-st-idle">{start.url}</p>
      <div className="mt-3 flex flex-wrap justify-center gap-2">
        <CopyButton text={start.userCode} label="Copy code" />
        {start.url && <CopyButton text={start.url} label="Copy link" />}
        {start.url && (
          <a href={start.url} target="_blank" rel="noopener noreferrer" className={BTN}>
            Open link
          </a>
        )}
      </div>
      <div className="mt-4 flex items-center justify-between gap-3">
        <Spinner label="Waiting for you to finish signing in" />
        {start.expiresIn > 0 && (
          <span className="tnum text-small text-tx-3" role="timer" aria-label="Time left">
            Expires in {formatCountdown(left)}
          </span>
        )}
      </div>
    </div>
  )
}

function LoopbackStep({ start, onPoll, onExpired }) {
  const left = useCountdown(start.expiresIn, true, onExpired)
  useEffect(() => {
    const t = setInterval(onPoll, start.interval * 1000)
    return () => clearInterval(t)
  }, [onPoll, start.interval])
  return (
    <div className="mt-4" data-testid="flow-loopback">
      <p className="text-body text-tx-2">{start.message ? sanitizeText(start.message) : 'Your browser opens the provider\'s sign-in page. Approve the access there; IRIS finishes on its own.'}</p>
      <div className="mt-3 flex flex-wrap gap-2">
        <a href={start.url} target="_blank" rel="noopener noreferrer" className={BTN_SOLID}>
          Open sign-in page
        </a>
        <CopyButton text={start.url} label="Copy link" />
      </div>
      <div className="mt-4 flex items-center justify-between gap-3">
        <Spinner label="Waiting for the browser" />
        {start.expiresIn > 0 && <span className="tnum text-small text-tx-3">Expires in {formatCountdown(left)}</span>}
      </div>
    </div>
  )
}

function PasteStep({ start, onSubmit, busy }) {
  const [text, setText] = useState('')
  const [touched, setTouched] = useState(false)
  const v = validatePastedUrl(text, start.state)
  return (
    <form
      className="mt-4"
      data-testid="flow-paste"
      onSubmit={(e) => {
        e.preventDefault()
        setTouched(true)
        if (v.ok) onSubmit(text.trim(), v)
      }}
    >
      <ol className="list-decimal space-y-1.5 pl-5 text-body text-tx-2">
        <li>
          <a href={start.url} target="_blank" rel="noopener noreferrer" className="text-st-idle underline underline-offset-2">Open the sign-in page</a> in your browser and press Allow.
        </li>
        <li>The browser then lands on a page that fails to load. That is expected.</li>
        <li>Copy that page's full address and paste it here.</li>
      </ol>
      <label htmlFor="paste-url" className="mt-4 block text-small text-tx-3">
        Address from the browser
      </label>
      <input
        id="paste-url"
        data-autofocus
        value={text}
        onChange={(e) => setText(e.target.value)}
        onBlur={() => setTouched(true)}
        placeholder="http://127.0.0.1:…/?code=…&state=…"
        autoComplete="off"
        spellCheck={false}
        aria-invalid={touched && !v.ok}
        aria-describedby="paste-hint"
        className={`${FIELD} mt-1 font-mono text-small`}
      />
      <p id="paste-hint" className={`mt-1.5 min-h-[1.25rem] text-small ${touched && !v.ok ? 'text-st-fail' : 'text-tx-3'}`} role={touched && !v.ok ? 'alert' : undefined}>
        {touched && !v.ok ? v.reason : text && v.ok ? 'Looks right.' : ''}
      </p>
      <div className="mt-2 flex justify-end">
        <button disabled={busy || !text.trim()} className={BTN_SOLID}>
          {busy ? 'Checking…' : 'Finish connecting'}
        </button>
      </div>
    </form>
  )
}

function KeyStep({ onSubmit, busy }) {
  const [key, setKey] = useState('')
  return (
    <form className="mt-4" data-testid="flow-key" onSubmit={(e) => { e.preventDefault(); if (key.trim()) onSubmit(key.trim()) }}>
      <label htmlFor="conn-key" className="block text-small text-tx-3">Access token or API key</label>
      <input id="conn-key" data-autofocus type="password" autoComplete="off" value={key} onChange={(e) => setKey(e.target.value)} className={`${FIELD} mt-1 font-mono`} />
      <p className="mt-1.5 text-small text-tx-3">Stored in the hub's secret store. It is never shown again and never sent to the model.</p>
      <div className="mt-3 flex justify-end">
        <button disabled={busy || !key.trim()} className={BTN_SOLID}>{busy ? 'Saving…' : 'Save and connect'}</button>
      </div>
    </form>
  )
}

function FlowError({ err, onRetry, onClose }) {
  return (
    <div className="mt-4" data-testid="flow-error" data-code={err.code}>
      <ErrorNote>
        <span className="font-medium">{err.title}.</span> {err.body}
      </ErrorNote>
      <p className="mt-3 text-body text-tx-2">{err.fix}</p>
      <div className="mt-4 flex justify-end gap-2">
        <button className={BTN} onClick={onClose}>Close</button>
        {err.code !== 'blocked' && <button className={BTN_SOLID} onClick={onRetry}>Try again</button>}
      </div>
    </div>
  )
}

// Connect / Reconnect dialog for one connector. `write` asks for the write scopes (incremental consent).
export default function ConnectDialog({ conn, write = false, onClose, onDone }) {
  const [phase, setPhase] = useState('ack') // ack | starting | flow | error | done
  const [acked, setAcked] = useState(conn.egress.local)
  const [start, setStart] = useState(null)
  const [err, setErr] = useState(null)
  const [busy, setBusy] = useState(false)
  const alive = useRef(true)
  const pollBusy = useRef(false)
  useEffect(() => () => { alive.current = false }, [])

  const base = `/api/connectors/${encodeURIComponent(conn.id)}`

  const begin = async () => {
    setPhase('starting')
    setErr(null)
    const r = await api(`${base}/connect/start`, { method: 'POST', body: { write, acknowledged_egress: acked } })
    if (!alive.current) return
    if (!r.ok) {
      setErr(r.missing ? flowError('error', 'This hub cannot connect this service yet.') : flowOutcome(r).error)
      return setPhase('error')
    }
    const s = normalizeStart(r.data)
    setStart(s)
    if (s.flow === 'none') return finish(s, {})
    setPhase('flow')
  }

  const settle = (out) => {
    if (!alive.current) return
    if (out === 'done') {
      setPhase('done')
      onDone?.()
      return
    }
    if (out && out.error) {
      setErr(out.error)
      setPhase('error')
    }
  }

  const finish = async (s, extra) => {
    setBusy(true)
    const r = await api(`${base}/connect/finish`, { method: 'POST', body: { state: s.state, ...extra } })
    if (!alive.current) return
    setBusy(false)
    const out = flowOutcome(r)
    // Pasted address / key are answered once; "not yet" here is a failure to explain, not something to wait on.
    settle(out === 'pending' ? { error: flowError('error', 'The sign-in is not complete yet. Check that you approved access, then try again.') } : out)
  }

  // Device and loopback flows poll finish; 'pending' keeps waiting.
  const poll = useCallback(async () => {
    if (pollBusy.current || !start) return
    pollBusy.current = true
    const r = await api(`${base}/connect/finish`, { method: 'POST', body: { state: start.state } })
    pollBusy.current = false
    const out = flowOutcome(r)
    if (out !== 'pending') settle(out)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [start, base])

  const expired = useCallback(() => settle({ error: flowError('expired') }), [])

  const title = `${conn.status === 'connected' || conn.status === 'needs_reconnect' ? 'Reconnect' : 'Connect'} ${conn.name}${write ? ' (allow changes)' : ''}`

  return (
    <Modal title={title} onClose={onClose}>
      {phase === 'ack' && (
        <div className="mt-3" data-testid="flow-ack">
          <p className="text-body leading-relaxed text-tx-2">{egressText(conn)}</p>
          {write && <p className="mt-2 text-body leading-relaxed text-tx-2">This asks for permission to change things as well as read. IRIS still asks you before every change.</p>}
          {!conn.egress.local && (
            <label className="mt-4 flex cursor-pointer items-start gap-2.5 text-body text-tx">
              <input type="checkbox" checked={acked} onChange={(e) => setAcked(e.target.checked)} className="mt-1 h-4 w-4 accent-[rgb(var(--st-idle))]" />
              <span>I understand what is sent to {conn.name.split(' ')[0]}.</span>
            </label>
          )}
          <div className="mt-5 flex justify-end gap-2">
            <button className={BTN} onClick={onClose}>Cancel</button>
            <button className={BTN_SOLID} disabled={!acked} onClick={begin} data-autofocus>
              Continue
            </button>
          </div>
        </div>
      )}
      {phase === 'starting' && (
        <div className="mt-6 pb-2">
          <Spinner label="Starting…" />
        </div>
      )}
      {phase === 'flow' && start?.flow === 'device' && <DeviceStep start={start} onPoll={poll} onExpired={expired} />}
      {phase === 'flow' && start?.flow === 'loopback' && <LoopbackStep start={start} onPoll={poll} onExpired={expired} />}
      {phase === 'flow' && start?.flow === 'paste_url' && (
        <PasteStep
          start={start}
          busy={busy}
          onSubmit={(url, v) => (v.error ? settle({ error: flowError(v.error) }) : finish(start, { redirect_url: url }))}
        />
      )}
      {phase === 'flow' && start?.flow === 'api_key' && <KeyStep busy={busy} onSubmit={(k) => finish(start, { api_key: k })} />}
      {phase === 'error' && err && <FlowError err={err} onRetry={() => setPhase('ack')} onClose={onClose} />}
      {phase === 'done' && (
        <div className="mt-4" data-testid="flow-done">
          <p role="status" className="rounded-card border border-st-ok/30 bg-st-ok/[0.06] px-4 py-3 text-body text-st-ok">
            {conn.name} is connected.
          </p>
          <div className="mt-4 flex justify-end">
            <button className={BTN_SOLID} onClick={onClose} data-autofocus>Done</button>
          </div>
        </div>
      )}
    </Modal>
  )
}
