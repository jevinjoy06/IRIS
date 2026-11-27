import { useCallback, useEffect, useRef, useState } from 'react'
import { BTN, BTN_SOLID, FIELD } from '../views/parts'
import { Banner, Plain, RiskChips, TierBadge } from './parts'
import { forge } from './forgeApi'
import { MAX_WRONG, cardClock, confirmState, failure, oneLine, riskList, taintBanner, tierInfo } from '../lib/workshop'

// Approval flow. Order of events: open the card (the hub starts ITS clock) -> read -> wait out the hub's 5 seconds ->
// type "<tool name> <first 6 characters of the code hash>" -> Approve. The hub re-checks all of it (card, clock, text,
// hash, rate limits); this dialog only mirrors those rules so the owner is not surprised by a refusal.

const NEXT_LABEL = { quarantined: 'Send to be checked', approved_per_call: 'Approve: ask me every time', approved_for_task: 'Approve: allow for a task', trusted: 'Trust it' }
const CARD_GONE = ['card_missing', 'card_used', 'card_expired', 'stale_hash', 'card_mismatch', 'card_not_yours', 'unknown_version', 'tampered']

/** Presentational and static: everything it shows comes in as props, so it renders the same on the server (tests). */
export function ApprovalForm({ name, detail, card, remainingS, typed, onTyped, onConfirm, onCancel, busy = false, wrong = 0, burned = false, expired = false, error = null, headingRef, inputRef, confirmRef }) {
  const phrase = card?.type_to_confirm || ''
  const st = confirmState({ remainingS, typed, phrase, busy, expired, burned })
  const banner = taintBanner(detail)
  const hops = Array.isArray(detail?.manifest?.permissions?.tools) ? detail.manifest.permissions.tools : []
  const to = card?.to || ''
  return (
    <div>
      <h3 ref={headingRef} tabIndex={-1} id="forge-approve-title" className="text-lead font-medium text-tx outline-none [overflow-wrap:anywhere]">
        Review <Plain max={80}>{name}</Plain> before you approve it
      </h3>
      <p id="forge-approve-desc" className="mt-1 text-small text-tx-3">This moves the tool from <b>{tierInfo(card?.from).label}</b> to <b>{tierInfo(to).label}</b>. Forged tools run as dry-run tests only.</p>
      {banner && <div className="mt-3"><Banner tone="fail" title="Written while IRIS was reading outside content" role="alert">{banner}</Banner></div>}
      <dl className="mt-4 grid grid-cols-[auto_1fr] gap-x-4 gap-y-2 text-small">
        <dt className="text-tx-3">Tool</dt><dd className="text-tx"><Plain max={80}>{name}</Plain></dd>
        <dt className="text-tx-3">In IRIS&rsquo;s words</dt><dd className="text-tx"><Plain max={200}>{card?.title}</Plain></dd>
        <dt className="text-tx-3">Version</dt><dd className="font-mono text-tx"><span className="font-bold">{String(card?.hash || '').slice(0, 6)}</span>{String(card?.hash || '').slice(6, 16)}</dd>
        <dt className="text-tx-3">Risk</dt><dd><RiskChips effective={detail?.effective_risk} /></dd>
        <dt className="text-tx-3">Other tools it may use</dt><dd className="text-tx">{hops.length ? hops.map((h) => oneLine(h, 60)).join(', ') : 'None'}</dd>
      </dl>
      <p className="mt-4 text-small text-tx-2">
        {riskList(detail?.effective_risk).length ? 'Check the code and what it can touch on the tool page first. ' : ''}
        You are the only one who can approve this.
      </p>

      <p className="mt-4 text-small text-tx" role="status" aria-live="polite" data-testid="countdown">
        {burned || expired ? '' : remainingS > 0 ? `Read the details. You can confirm in ${remainingS} second${remainingS === 1 ? '' : 's'}.` : 'You can confirm now.'}
      </p>

      <label htmlFor="forge-typed" className="mt-4 block text-small text-tx-2">Type this exactly to confirm</label>
      <p data-testid="phrase" className="mt-1 select-all rounded-ctl border border-[var(--line-strong)] bg-ink-0 px-3 py-2 font-mono text-body text-tx [overflow-wrap:anywhere]">{phrase}</p>
      <input
        id="forge-typed"
        ref={inputRef}
        className={`${FIELD} mt-2 font-mono`}
        value={typed}
        onChange={(e) => onTyped(e.target.value)}
        autoComplete="off"
        autoCapitalize="off"
        spellCheck={false}
        aria-describedby="forge-typed-help"
        disabled={burned || expired}
      />
      <p id="forge-typed-help" className="mt-1 text-micro text-tx-3">Pasting is fine. The tool name and the first 6 characters of the version code, one space between.</p>
      {wrong > 0 && !burned && <p role="alert" className="mt-2 text-small text-st-fail">That was not the right text ({wrong} of {MAX_WRONG} wrong). After {MAX_WRONG} the card is voided.</p>}
      {error && <p role="alert" className="mt-2 text-small text-st-fail">{error.message}{error.detail ? <span className="block text-tx-3"><Plain max={300}>{error.detail}</Plain></span> : null}</p>}
      <div className="mt-5 flex flex-wrap items-center gap-3">
        <button ref={confirmRef} type="button" className={BTN_SOLID} disabled={!st.enabled} aria-disabled={!st.enabled} onClick={onConfirm} data-testid="confirm">
          {NEXT_LABEL[to] || 'Approve'}
        </button>
        <button type="button" className={BTN} onClick={onCancel}>Cancel</button>
        {!st.enabled && <span className="text-small text-tx-3" data-testid="why-disabled">{st.why}</span>}
      </div>
    </div>
  )
}

function focusables(root) {
  return [...root.querySelectorAll('button, [href], input, [tabindex]:not([tabindex="-1"])')].filter((n) => !n.disabled && n.offsetParent !== null)
}

/** The modal: loads the card, runs the display countdown from the hub's clock, posts the approval. */
export default function ApprovalDialog({ name, hash, to, detail, onClose, onDone }) {
  const [card, setCard] = useState(null)
  const [fresh, setFresh] = useState(null) // the tool as the hub describes it right now (risk, hops, provenance)
  const [loadErr, setLoadErr] = useState(null)
  const [typed, setTyped] = useState('')
  const [wrong, setWrong] = useState(0)
  const [busy, setBusy] = useState(false)
  const [burned, setBurned] = useState(false)
  const [error, setError] = useState(null)
  const [, setTick] = useState(0)
  const arrived = useRef(0)
  const holdUntil = useRef(0)
  const root = useRef(null)
  const heading = useRef(null)
  const opener = useRef(typeof document !== 'undefined' ? document.activeElement : null)

  const open = useCallback(async () => {
    setLoadErr(null); setError(null); setTyped(''); setWrong(0); setBurned(false); setCard(null)
    const r = await forge.card(name, hash, to)
    if (!r.ok || !r.data?.card?.card) { setLoadErr(failure(r)); return }
    const d = r.data.card // the card is nested: { card: <nonce>, shown_at, hash, to, from, min_wait_s, ... }
    setFresh(r.data)
    arrived.current = performance.now()
    holdUntil.current = 0
    setCard({ card: d.card, shown_at: d.shown_at, hash: d.hash, to: d.to, from: d.from, min_wait_s: d.min_wait_s, expires_in_s: d.expires_in_s, server_now: d.server_now, type_to_confirm: d.type_to_confirm, title: d.title })
  }, [name, hash, to])

  useEffect(() => { open() }, [open])
  useEffect(() => { heading.current?.focus() }, [card, loadErr])
  useEffect(() => {
    const t = setInterval(() => setTick((n) => n + 1), 250)
    return () => clearInterval(t)
  }, [])
  useEffect(() => () => { try { opener.current?.focus?.() } catch { /* the opener is gone */ } }, [])

  const now = performance.now()
  const clock = card ? cardClock(card, now - arrived.current) : { remainingS: 5, expired: false }
  const hold = Math.max(0, Math.ceil((holdUntil.current - now) / 1000)) // the hub said "not yet" (425): wait what it asked
  const remainingS = Math.max(clock.remainingS, hold)

  const confirm = async () => {
    if (!card || busy) return
    setBusy(true); setError(null)
    const r = await forge.approve(name, { hash: card.hash, to: card.to, typed_confirm: typed, shown_at: card.shown_at, card: card.card })
    setBusy(false)
    if (r.ok && r.data?.ok !== false) { onDone?.(r.data); return }
    const f = failure(r)
    if (f.code === 'title_mismatch') {
      const n = wrong + 1
      setWrong(n)
      if (n >= MAX_WRONG || /void/i.test(f.detail)) setBurned(true)
      return
    }
    if (f.status === 425) holdUntil.current = performance.now() + (f.retryAfterS ?? 5) * 1000 + 250
    if (CARD_GONE.includes(f.code)) setBurned(true)
    setError(f)
  }

  const onKeyDown = (e) => {
    if (e.key === 'Escape') { e.stopPropagation(); onClose?.(); return }
    if (e.key !== 'Tab' || !root.current) return
    const f = focusables(root.current)
    if (!f.length) return
    const first = f[0]
    const last = f[f.length - 1]
    if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus() }
    else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus() }
  }

  return (
    <div className="fixed inset-0 z-50 flex items-start justify-center overflow-y-auto bg-black/60 p-4 max-md:p-2" onKeyDown={onKeyDown}>
      <div ref={root} role="dialog" aria-modal="true" aria-labelledby="forge-approve-title" aria-describedby="forge-approve-desc" className="my-6 w-full max-w-xl rounded-card border-2 border-[var(--line-strong)] bg-ink-2 p-5 max-md:p-4">
        {loadErr ? (
          <div>
            <h3 ref={heading} tabIndex={-1} id="forge-approve-title" className="text-lead font-medium text-tx outline-none">Could not open the review card</h3>
            <p id="forge-approve-desc" role="alert" className="mt-2 text-small text-st-fail">{loadErr.message}</p>
            <div className="mt-4 flex gap-3"><button type="button" className={BTN} onClick={open}>Try again</button><button type="button" className={BTN} onClick={onClose}>Close</button></div>
          </div>
        ) : !card ? (
          <p role="status" className="flex items-center gap-2 text-small text-tx-3">Opening the review card... <TierBadge tier={detail?.tier} /></p>
        ) : (
          <>
            <ApprovalForm
              name={name} detail={fresh || detail} card={card} remainingS={remainingS} typed={typed} onTyped={setTyped} onConfirm={confirm}
              onCancel={onClose} busy={busy} wrong={wrong} burned={burned} expired={clock.expired} error={error} headingRef={heading}
            />
            {(burned || clock.expired) && <div className="mt-3"><button type="button" className={BTN} onClick={open}>Open a fresh card</button></div>}
          </>
        )}
      </div>
    </div>
  )
}
