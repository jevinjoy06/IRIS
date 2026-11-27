import { useEffect, useState } from 'react'
import { api } from '../lib/rest'
import { actions, useStore } from '../lib/store'
import { useApi, asList } from '../lib/useApi'
import { sanitizeText } from '../lib/util'
import { Chip } from './parts'
import { ago, day, grantLabel, grantState, splitGrants, tzHint } from '../lib/grants'
import PairDialog from '../components/PairDialog'
import { remoteAccessView } from '../lib/remoteAccess'

function ManualEntry() {
  const [code, setCode] = useState('')
  const [msg, setMsg] = useState(null)
  const [busy, setBusy] = useState(false)

  const submit = async (e) => {
    e.preventDefault()
    if (!code.trim()) return
    setBusy(true)
    setMsg(null)
    const r = await actions.decideDevice(code.trim(), true)
    setBusy(false)
    if (r.ok) {
      setCode('')
      setMsg({ ok: true, text: `Approved ${sanitizeText(r.data?.request?.device_name || 'the device')}.` })
    } else setMsg({ ok: false, text: r.status === 429 ? r.error : /ADMINISTRATOR/.test(String(r.error || '')) ? 'That device asks for ADMINISTRATOR access. Approve it from its own card above, where you type ADMIN to confirm.' : r.status === 404 ? 'No pending device has that code (it may have expired).' : r.error || 'Could not reach the hub' })
  }

  return (
    <form onSubmit={submit} className="mt-3 flex flex-wrap items-center gap-2">
      <label className="text-small text-tx-2" htmlFor="user-code">
        Have a code?
      </label>
      <input
        id="user-code"
        value={code}
        onChange={(e) => setCode(e.target.value.toUpperCase())}
        placeholder="XXXX-XXXX"
        maxLength={12}
        autoComplete="off"
        spellCheck={false}
        className="w-[150px] rounded-ctl border border-[var(--line-strong)] bg-ink-2 px-3 py-1.5 font-mono text-lead tracking-[0.14em] text-tx outline-none focus:border-st-idle/60"
      />
      <button disabled={busy || !code.trim()} className="press rounded-full bg-tx px-4 py-1.5 text-small font-medium text-ink-0 hover:opacity-90 disabled:opacity-40">
        Approve device
      </button>
      {msg && <span className={`text-small ${msg.ok ? 'text-st-ok' : 'text-st-fail'}`}>{msg.text}</span>}
    </form>
  )
}

export function GrantRow({ g, onRevoked }) {
  const [confirm, setConfirm] = useState(false)
  const [err, setErr] = useState(null)

  const revoke = async () => {
    const r = await api(`/api/oauth/grants/${encodeURIComponent(g.id)}`, { method: 'DELETE' })
    if (r.ok || r.status === 404) onRevoked()
    else setErr(r.error || 'Failed')
  }

  return (
    <li className="grid grid-cols-[minmax(0,1fr)_auto] items-center gap-x-6 border-t border-[var(--line)] py-4">
      <div className="min-w-0">
        <div className="flex flex-wrap items-center gap-2">
          <p className="truncate text-lead text-tx">{sanitizeText(g.name)}</p>
          <Chip tone={g.kind === 'agent' ? 'info' : 'plain'}>{grantLabel(g)}</Chip>
          {['expired', 'unused', 'stale'].includes(grantState(g)) && <Chip tone="warn">{grantState(g)}</Chip>}
          {g.scope.includes('admin') && <Chip tone="warn">admin</Chip>}
          {g.current && (
            <span className="text-small text-st-ok" title="This is the device you are using">
              ✓ this device
            </span>
          )}
          <span data-testid="presence" data-live={g.live ? 'true' : 'false'} className={`inline-flex items-center gap-1.5 text-small ${g.live ? 'text-st-ok' : 'text-tx-3'}`}>
            <span className={`h-1.5 w-1.5 shrink-0 rounded-full ${g.live ? 'bg-st-ok' : 'bg-tx-3'}`} aria-hidden="true" />
            {g.live ? 'connected' : 'offline'}
          </span>
        </div>
        <p className="mt-1 text-small text-tx-3">
          {g.last_seen && g.last_seen - g.created >= 2 ? `last used ${ago(g.last_seen)}` : 'never used'} · paired {day(g.created)}
          {g.ip ? ` from ${sanitizeText(g.ip)}` : ''}
          {g.expires ? ` · expires ${day(g.expires)} unless used` : ''}
        </p>
        {err && <p className="mt-1 text-small text-st-fail">{sanitizeText(err)}</p>}
      </div>
      {confirm ? (
        <div className="flex items-center gap-2">
          <button onClick={revoke} className="press rounded-full bg-st-fail/90 px-3.5 py-1 text-small font-medium text-ink-0 hover:bg-st-fail">
            Revoke now
          </button>
          <button onClick={() => setConfirm(false)} className="press text-small text-tx-3 hover:text-tx">
            Cancel
          </button>
        </div>
      ) : (
        <button onClick={() => setConfirm(true)} className="press rounded-full border border-[var(--line-strong)] px-3.5 py-1 text-small text-tx-2 hover:border-st-fail/50 hover:text-st-fail">
          Revoke
        </button>
      )}
    </li>
  )
}

// Opt-in (never silent): pin the tailnet login that may pair phones through `tailscale serve`.
export function TailscaleOwner({ st, busy, error, onConfirm }) {
  if (!st || !st.detected) return null
  if (st.matches) return <p data-testid="ts-owner" className="mt-3 text-small text-st-ok">Phone pairing over Tailscale is limited to {sanitizeText(st.detected)}.</p>
  return (
    <div data-testid="ts-owner" className="mt-3 max-w-[60ch] rounded-ctl border border-[var(--line-strong)] px-3.5 py-3">
      <p className="text-small text-tx-2">
        To pair phones over Tailscale, IRIS needs to know which Tailscale account is yours. This hub machine is signed in as <span className="font-mono text-tx">{sanitizeText(st.detected)}</span>.
      </p>
      <p className="mt-1 text-micro text-tx-3">This writes IRIS_TAILSCALE_OWNER to the hub env file (a backup is kept). Pairing laptops with a code does not need it.</p>
      {error && <p className="mt-1 text-small text-st-fail">{sanitizeText(error)}</p>}
      <button type="button" disabled={busy} onClick={onConfirm} className="press mt-2 rounded-full border border-[var(--line-strong)] px-3.5 py-1 text-small text-tx-2 hover:text-tx disabled:opacity-40">
        Use {sanitizeText(st.detected)} as the owner
      </button>
    </div>
  )
}

// R4-01c: the switch that makes the hub listen on this PC AND its Tailscale address (never the LAN, never 0.0.0.0).
// Presentational: `ra` is GET /api/setup/remote_access.
export function RemoteAccessSwitch({ ra, busy, error, onChange }) {
  const v = remoteAccessView(ra)
  if (!v) return null
  return (
    <div data-testid="remote-access" className="mt-3 max-w-[60ch] rounded-ctl border border-[var(--line-strong)] px-3.5 py-3">
      <label className={`flex items-center gap-2.5 text-body text-tx ${v.canToggle ? '' : 'opacity-60'}`}>
        <input type="checkbox" checked={v.on} disabled={!v.canToggle || busy} onChange={(e) => onChange(e.target.checked)} />
        Let my other devices reach IRIS (over Tailscale only)
      </label>
      <p className="mt-1 text-small text-tx-3">{v.text}</p>
      {v.button && (
        <a href="https://tailscale.com/download" target="_blank" rel="noopener noreferrer" className="press mt-2 inline-block rounded-full border border-[var(--line-strong)] px-3.5 py-1 text-small text-tx-2 hover:text-tx">
          {v.button}
        </a>
      )}
      {v.restart && <p data-testid="remote-restart" className="mt-1 text-small text-st-attention">{v.restart}</p>}
      {error && <p className="mt-1 text-small text-st-fail">{sanitizeText(error)}</p>}
    </div>
  )
}

// Settings -> "Devices & access": pending approvals, paired devices with Revoke, manual code entry.
export default function AccessPanel() {
  const rev = useStore((s) => s.grantsRev)
  const requests = useStore((s) => s.deviceRequests)
  const [pairing, setPairing] = useState(false)
  const [ts, setTs] = useState(null)
  const [tsBusy, setTsBusy] = useState(false)
  const [tsErr, setTsErr] = useState(null)
  useEffect(() => {
    api('/api/oauth/tailscale_owner').then((r) => r.ok && setTs(r.data))
  }, [])
  const confirmTs = async () => {
    setTsBusy(true)
    setTsErr(null)
    const r = await api('/api/oauth/tailscale_owner', { method: 'POST', body: { confirm: true } })
    setTsBusy(false)
    if (r.ok) setTs(r.data)
    else setTsErr(r.data?.error_description || r.error || 'Could not save')
  }
  const [ra, setRa] = useState(null)
  const [raBusy, setRaBusy] = useState(false)
  const [raErr, setRaErr] = useState(null)
  useEffect(() => {
    // answered only on the hub PC itself; a remote device gets 403 and simply does not show the switch
    api('/api/setup/remote_access').then((r) => r.ok && setRa(r.data))
  }, [])
  const setRemote = async (on) => {
    setRaBusy(true)
    setRaErr(null)
    const r = await api('/api/setup/remote_access', { method: 'POST', body: { mode: on ? 'tailscale' : 'off' } })
    setRaBusy(false)
    if (r.ok) setRa(r.data)
    else setRaErr(r.error || 'Could not change this right now.')
  }
  const res = useApi('/api/oauth/grants', { poll: 20000 })
  const reload = res.reload
  useEffect(() => {
    if (rev) reload()
  }, [rev, reload])

  const grants = asList(res.data, 'grants')
  const split = splitGrants(grants)
  const mode = res.data?.auth_mode

  return (
    <section data-setting="Devices & access" className="border-t border-[var(--line)] py-6" aria-labelledby="access-h">
      <div className="flex items-center gap-3">
        <h3 id="access-h" className="text-title text-tx">
          Devices &amp; access
        </h3>
        {mode && <Chip tone={mode === 'oauth_only' ? 'ok' : 'plain'}>{mode === 'oauth_only' ? 'OAuth only' : 'OAuth + shared token'}</Chip>}
        <button type="button" onClick={() => setPairing(true)} disabled={pairing} className="press ml-auto rounded-full bg-tx px-4 py-1.5 text-small font-medium text-ink-0 hover:opacity-90 disabled:opacity-40">
          Pair a device
        </button>
      </div>
      <RemoteAccessSwitch ra={ra} busy={raBusy} error={raErr} onChange={setRemote} />
      <TailscaleOwner st={ts} busy={tsBusy} error={tsErr} onConfirm={confirmTs} />
      {pairing && <PairDialog onClose={() => { setPairing(false); reload() }} />}
      <p className="mt-1.5 max-w-[60ch] text-small leading-relaxed text-tx-3">
        Each device signs in with its own revocable grant instead of a copied token. Revoking one disconnects it immediately.
      </p>

      <p className="mt-3 text-small text-tx-3">
        {requests.length > 0
          ? `${requests.length} device${requests.length > 1 ? 's are' : ' is'} waiting: approve or deny at the top of this window.`
          : 'When a new device asks to connect, an approval card with its code appears at the top of this window.'}
      </p>
      <ManualEntry />

      {res.missing ? (
        <p className="mt-5 text-body text-tx-3">This hub build has no device-access API yet.</p>
      ) : res.status === 429 ? (
        <p role="alert" data-testid="rate-limited" className="mt-5 max-w-[60ch] rounded-ctl border border-[var(--line-strong)] px-3.5 py-3 text-body text-st-attention">
          {sanitizeText(res.error)}
        </p>
      ) : res.error ? (
        <p className="mt-5 text-body text-tx-3">
          {res.error.includes('403') || /admin/i.test(res.error) ? 'This device does not have admin access, so it cannot manage other devices.' : `Could not load devices: ${sanitizeText(res.error)}`}
        </p>
      ) : grants.length === 0 && !res.loading ? (
        <p className="mt-5 text-body text-tx-3">No devices are paired yet. Everything connected today uses the shared token.</p>
      ) : (
        <>
          <p className="mt-4 text-small text-tx-3" data-testid="grant-tz">Dates are in your local time{tzHint() ? ` (${tzHint()})` : ''}.</p>
          <ul className="mt-2 max-w-[640px]">
            {split.active.map((g) => (
              <GrantRow key={g.id} g={g} onRevoked={reload} />
            ))}
          </ul>
          {split.idle.length > 0 && (
            <details data-testid="idle-grants" className="mt-3 max-w-[640px]">
              <summary className="cursor-pointer text-small text-tx-2 hover:text-tx">
                Expired, unused or stale ({split.idle.length})
              </summary>
              <ul>
                {split.idle.map((g) => (
                  <GrantRow key={g.id} g={g} onRevoked={reload} />
                ))}
              </ul>
            </details>
          )}
        </>
      )}
    </section>
  )
}
