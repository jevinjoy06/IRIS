import { useCallback, useEffect, useRef, useState } from 'react'
import { api, isRateLimited } from '../lib/rest'
import { useStore } from '../lib/store'
import { qrPath } from '../lib/qr'
import { fmtClock, formatCode, hubAddresses, laptopCommand, pairState, secondsLeft } from '../lib/pair'
import { sanitizeText } from '../lib/util'

const HEARTBEAT_MS = 15000
const POLL_MS = 2000

function CopyButton({ text, label }) {
  const [done, setDone] = useState(false)
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text)
      setDone(true)
      setTimeout(() => setDone(false), 1500)
    } catch {
      /* clipboard blocked: the text is on screen to type */
    }
  }
  return (
    <button type="button" onClick={copy} aria-label={label} className="press rounded-full border border-[var(--line-strong)] px-2.5 py-0.5 text-micro text-tx-2 hover:text-tx">
      {done ? 'Copied' : 'Copy'}
    </button>
  )
}

export function Qr({ payload }) {
  const qr = qrPath(payload)
  if (!qr) return null
  return (
    <svg role="img" aria-label="QR code with the hub address and this one-time code" viewBox={`0 0 ${qr.size} ${qr.size}`} className="h-[168px] w-[168px] rounded-ctl bg-white p-1" shapeRendering="crispEdges" data-testid="pair-qr">
      <path d={qr.d} fill="#000" />
    </svg>
  )
}

// Presentational: everything the dialog shows, from plain props (rendered directly by the component test).
export function PairPanel({ ticket, status, remaining, error, onClose, onRevoke, onRestart }) {
  const state = pairState({ ticket, status, remaining, error })
  const addrs = hubAddresses(ticket)
  const code = ticket ? formatCode(ticket.code) : ''
  const plain = (list, n) => (Array.isArray(list) && list.length === n && list.every((w) => typeof w === 'string' && /^[a-z]{3,12}$/.test(w)) ? list : null)
  // six words made from the hub key AND this code (a keypair grinder cannot know them in advance); older hubs send four
  const words = plain(ticket?.pairing_words, 6) || plain(ticket?.words, 4)
  return (
    <div role="dialog" aria-modal="true" aria-labelledby="pair-h" data-state={state} className="pop mt-4 w-full max-w-[560px] rounded-card border border-[var(--line-strong)] bg-ink-2 p-5 shadow-raise">
      <div className="flex items-center gap-3">
        <h4 id="pair-h" className="text-title text-tx">
          Pair a device
        </h4>
        <button type="button" onClick={onClose} className="press ml-auto rounded-full border border-[var(--line-strong)] px-3 py-1 text-small text-tx-2 hover:text-tx">
          Close
        </button>
      </div>

      {state === 'error' && (
        <p role="alert" className="mt-3 text-small text-st-fail">
          {sanitizeText(error)}
        </p>
      )}
      {state === 'creating' && <p className="mt-3 text-small text-tx-3">Making a one-time code...</p>}

      {ticket && state === 'waiting' && (
        <div>
          <p className="mt-3 text-small leading-relaxed text-tx-3">On your other device, install IRIS and choose <span className="text-tx-2">Connect to my hub</span>. Check that it shows the same {words && words.length === 6 ? 'six' : 'four'} words, then type the code. The code works once and only while this window is open.</p>
          <div className="mt-4 flex flex-wrap items-start gap-5">
            <div className="min-w-0 flex-1 basis-56">
              <p className="text-micro text-tx-3">Code</p>
              <div className="mt-1 flex items-center gap-3">
                <span data-testid="pair-code" className="font-mono text-code tracking-[0.16em] text-tx" aria-label={`Pairing code ${code.split('').join(' ')}`}>
                  {code}
                </span>
                <CopyButton text={code} label="Copy the pairing code" />
              </div>
              {words && (
                <>
                  <p className="mt-3 text-micro text-tx-3">Safety words</p>
                  <p data-testid="pair-words" className="mt-1 text-title text-tx" aria-label={`Safety words ${words.join(', ')}`}>
                    {words.map((w, i) => (<span key={i}>{i > 0 && <span aria-hidden="true"> &middot; </span>}{w}</span>))}
                  </p>
                </>
              )}
              {ticket.hub_display_name && <p className="mt-2 text-micro text-tx-3">Your other device will list this PC as <span className="text-tx-2">{sanitizeText(ticket.hub_display_name)}</span>.</p>}
              {ticket.listening_beyond_loopback === false && (
                <p className="mt-2 text-micro leading-relaxed text-st-attention">Other devices cannot reach this PC yet. Turn on <span className="text-tx">Let my other devices reach IRIS</span> in Settings, then make a new code.</p>
              )}
              <details className="mt-3">
                <summary className="cursor-pointer text-micro text-tx-3 hover:text-tx-2">Details (for helpers)</summary>
                {ticket.hub_fingerprint && (
                  <p className="mt-2 text-micro text-tx-3">
                    Hub fingerprint <span data-testid="pair-fingerprint" className="font-mono text-tx-2">{ticket.hub_fingerprint}</span>
                  </p>
                )}
                <p className="mt-2 text-micro text-tx-3">Hub address</p>
                {addrs.length ? (
                  <ul className="mt-1 space-y-1">
                    {addrs.map((a) => (
                      <li key={a} className="flex items-center gap-2">
                        <span className="font-mono text-small text-tx [overflow-wrap:anywhere]">{sanitizeText(a)}</span>
                        <CopyButton text={a} label={`Copy ${a}`} />
                      </li>
                    ))}
                  </ul>
                ) : (
                  <p className="mt-1 text-small text-tx-3">This hub did not report a network address.</p>
                )}
                <p className="mt-2 text-micro text-tx-3">Without the app, run <span className="font-mono text-tx-2">{laptopCommand(ticket)}</span> on the other device.</p>
              </details>
            </div>
            <Qr payload={ticket.qr_payload} />
          </div>
        </div>
      )}

      <div className="mt-4 flex flex-wrap items-center gap-3" aria-live="polite">
        {state === 'waiting' && (
          <>
            <span className="h-1.5 w-1.5 rounded-full bg-st-idle sheen" />
            <span data-testid="pair-status" className="text-small text-tx-2">
              Waiting for the device...
            </span>
            <span data-testid="pair-countdown" className="tnum ml-auto font-mono text-small text-tx-3">
              expires in {fmtClock(remaining)}
            </span>
            <button type="button" onClick={onRevoke} className="press rounded-full border border-[var(--line-strong)] px-3 py-1 text-small text-tx-2 hover:border-st-fail/50 hover:text-st-fail">
              Cancel code
            </button>
          </>
        )}
        {state === 'connected' && (
          <span data-testid="pair-status" className="text-body text-st-ok">
            Device connected: {sanitizeText(status?.device_name || 'new device')}
          </span>
        )}
        {state === 'expired' && (
          <>
            <span data-testid="pair-status" className="text-small text-tx-3">
              This code expired.
            </span>
            <button type="button" onClick={onRestart} className="press rounded-full bg-tx px-4 py-1.5 text-small font-medium text-ink-0 hover:opacity-90">
              Make a new code
            </button>
          </>
        )}
        {state === 'cancelled' && (
          <>
            <span data-testid="pair-status" className="text-small text-tx-3">
              Code cancelled. It no longer works.
            </span>
            <button type="button" onClick={onRestart} className="press rounded-full bg-tx px-4 py-1.5 text-small font-medium text-ink-0 hover:opacity-90">
              Make a new code
            </button>
          </>
        )}
        {state === 'error' && (
          <button type="button" onClick={onRestart} className="press rounded-full bg-tx px-4 py-1.5 text-small font-medium text-ink-0 hover:opacity-90">
            Try again
          </button>
        )}
      </div>
    </div>
  )
}

// Stateful dialog. The ticket is bound to this component: it heartbeats while mounted and is cancelled on unmount,
// so closing the dialog (or the window) kills the code on the hub.
export default function PairDialog({ onClose }) {
  const [ticket, setTicket] = useState(null)
  const [status, setStatus] = useState(null)
  const [error, setError] = useState(null)
  const [remaining, setRemaining] = useState(0)
  const [gen, setGen] = useState(0)
  const idRef = useRef(null)
  const doneRef = useRef(false)
  const grantsRev = useStore((s) => s.grantsRev)
  const pairRedeemed = useStore((s) => s.pairRedeemed)

  const cancel = useCallback(() => {
    const id = idRef.current
    if (id && !doneRef.current) api(`/api/oauth/pair_tickets/${encodeURIComponent(id)}`, { method: 'DELETE' })
    idRef.current = null
  }, [])

  useEffect(() => {
    let alive = true
    doneRef.current = false
    setTicket(null)
    setStatus(null)
    setError(null)
    const sid = typeof crypto !== 'undefined' && crypto.randomUUID ? crypto.randomUUID() : String(Date.now())
    api('/api/oauth/pair_tickets', { method: 'POST', body: { session_id: sid } }).then((r) => {
      if (!alive) {
        if (r.ok && r.data?.id) api(`/api/oauth/pair_tickets/${encodeURIComponent(r.data.id)}`, { method: 'DELETE' })
        return
      }
      if (!r.ok || !r.data?.id) {
        setError(r.status === 429 ? (isRateLimited(429, r.data?.detail || r.data?.error) ? r.error : 'Too many open pairing windows. Close one and try again.') : r.missing ? 'This hub build has no pairing API yet. Update and restart the hub.' : r.error || 'Could not make a code.')
        return
      }
      idRef.current = r.data.id
      setTicket(r.data)
      setRemaining(secondsLeft(r.data.expires_at))
    })
    return () => {
      alive = false
      cancel()
    }
  }, [gen, cancel])

  // countdown (local clock), heartbeat + status poll (hub is the authority)
  useEffect(() => {
    if (!ticket) return undefined
    const tick = setInterval(() => setRemaining(secondsLeft(ticket.expires_at)), 1000)
    const beat = setInterval(() => {
      if (!doneRef.current) api(`/api/oauth/pair_tickets/${encodeURIComponent(ticket.id)}/heartbeat`, { method: 'POST' })
    }, HEARTBEAT_MS)
    const poll = async () => {
      const r = await api(`/api/oauth/pair_tickets/${encodeURIComponent(ticket.id)}`)
      if (r.ok && r.data) {
        setStatus(r.data)
        if (r.data.status !== 'waiting') doneRef.current = true
      }
    }
    const pollTimer = setInterval(poll, POLL_MS)
    return () => {
      clearInterval(tick)
      clearInterval(beat)
      clearInterval(pollTimer)
    }
  }, [ticket])

  // the hub also pushes grants_changed the moment a device redeems: look right away
  useEffect(() => {
    if (!ticket || !grantsRev || doneRef.current) return
    api(`/api/oauth/pair_tickets/${encodeURIComponent(ticket.id)}`).then((r) => {
      if (r.ok && r.data) {
        setStatus(r.data)
        if (r.data.status !== 'waiting') doneRef.current = true
      }
    })
  }, [grantsRev, ticket])

  // the hub's own push names the device the instant the code is redeemed (no waiting for the next poll)
  useEffect(() => {
    if (ticket && pairRedeemed && pairRedeemed.ticket_id === ticket.id) {
      doneRef.current = true
      setStatus({ status: 'connected', device_name: pairRedeemed.device_name })
    }
  }, [pairRedeemed, ticket])

  const revoke = async () => {
    if (!ticket) return
    await api(`/api/oauth/pair_tickets/${encodeURIComponent(ticket.id)}`, { method: 'DELETE' })
    doneRef.current = true
    setStatus({ status: 'cancelled' })
  }

  return <PairPanel ticket={ticket} status={status} remaining={remaining} error={error} onClose={onClose} onRevoke={revoke} onRestart={() => setGen((g) => g + 1)} />
}
