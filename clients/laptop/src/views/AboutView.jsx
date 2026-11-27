import { useEffect, useRef, useState } from 'react'
import { api } from '../lib/rest'
import { useApi } from '../lib/useApi'
import { skew, parseChangelog, rollbackState, savedText, resultText, updateText } from '../lib/about'
import changelogRaw from '../../CHANGELOG.md?raw'
import RestoreSection from './RestoreSection'
import AboutStatus from './AboutStatus'
import { ViewHeader, Loading, RestNote, Chip, ErrorNote, BTN, BTN_SOLID } from './parts'

// About (R2-13): which version of the app and hub you are running, whether they agree, what changed, and a way back if
// an update left the hub unhappy. Rolling back restores the hub's saved settings copy only (models, MCP list, non-secret
// settings), never your data, and always asks first.
const TONE = { ok: 'ok', warn: 'warn', error: 'fail', unknown: 'plain' }

function Fact({ label, children }) {
  return (
    <div className="grid grid-cols-[130px_1fr] items-baseline gap-x-6 border-t border-[var(--line)] py-3 text-body">
      <dt className="text-small text-tx-3">{label}</dt>
      <dd className="min-w-0 text-tx [overflow-wrap:anywhere]">{children}</dd>
    </div>
  )
}

function Rollback({ v, reload }) {
  const [asking, setAsking] = useState(false)
  const [state, setState] = useState({ busy: false, msg: null, error: null })
  const yes = useRef(null)
  const st = rollbackState(v)
  const lkg = (v?.lkg || []).find((s) => s.id === 'lkg')
  useEffect(() => { if (asking) yes.current?.focus() }, [asking])
  const go = async () => {
    setState({ busy: true, msg: null, error: null })
    const r = await api('/api/version/rollback', { method: 'POST', body: { confirm: true } })
    setAsking(false)
    if (r.ok) setState({ busy: false, msg: r.data?.message || 'Rollback requested; the hub restarts in a few seconds.', error: null })
    else setState({ busy: false, msg: null, error: r.data?.detail || r.error || 'The rollback was not accepted.' })
    reload?.()
  }
  return (
    <section className="mt-8" aria-labelledby="about-rollback">
      <h3 id="about-rollback" className="mb-2 text-small text-tx-3">Roll back the hub</h3>
      <p className="max-w-prose text-small text-tx-3">
        Restores the hub's last good settings copy{lkg ? ` (${savedText(lkg.created)})` : ''}: model setup, MCP list and non-secret settings. Your memory, tasks and secrets are not touched.
      </p>
      {!st.can && <p className="mt-2 text-small text-tx-2" role="status">{st.why}</p>}
      {resultText(v?.rollback?.last_result) && <p className="mt-2 text-small text-tx-2">{resultText(v.rollback.last_result)}</p>}
      {state.msg && <p className="mt-2 text-small text-st-ok" role="status">{state.msg}</p>}
      {state.error && <ErrorNote className="mt-2">{String(state.error)}</ErrorNote>}
      {st.can && !asking && <button className={`${BTN} mt-3`} onClick={() => setAsking(true)} disabled={state.busy}>Roll back…</button>}
      {asking && (
        <div role="alertdialog" aria-labelledby="rb-title" aria-describedby="rb-body" className="mt-3 max-w-prose rounded-card border border-st-acting/40 bg-ink-1 p-4"
          onKeyDown={(e) => { if (e.key === 'Escape') setAsking(false) }}>
          <p id="rb-title" className="text-body text-tx">Roll the hub back to its last good settings?</p>
          <p id="rb-body" className="mt-1 text-small text-tx-2">The hub will stop and restart in a few seconds, so anything it is doing right now ends.</p>
          <div className="mt-3 flex gap-2">
            <button ref={yes} className={BTN_SOLID} onClick={go} disabled={state.busy}>{state.busy ? 'Requesting…' : 'Yes, roll back'}</button>
            <button className={BTN} onClick={() => setAsking(false)}>Cancel</button>
          </div>
        </div>
      )}
    </section>
  )
}

export default function AboutView() {
  const hub = useApi('/api/version', { poll: 20000 })
  const [app, setApp] = useState(null)
  const [upd, setUpd] = useState(null)
  useEffect(() => {
    window.irisApp?.info?.().then(setApp).catch(() => setApp(null))
    window.irisUpdates?.status?.().then(setUpd).catch(() => setUpd(null))
  }, [])
  const check = async () => {
    setUpd({ state: 'checking' })
    try { setUpd(await window.irisUpdates.check()) } catch { setUpd({ state: 'error' }) }
  }
  const clientV = app?.version || '1.0.0'
  const sk = skew(clientV, hub.data)
  const notes = parseChangelog(changelogRaw)
  return (
    <div className="h-full overflow-y-auto pb-10">
      <ViewHeader title="About" note="Versions, what's new, and the way back if an update goes wrong." />
      <div className="max-w-col px-8">
        {hub.loading && !hub.data ? (
          <Loading />
        ) : hub.missing || hub.error ? (
          <>
            <RestNote res={hub} what="Version information" />
            <dl><Fact label="App">{clientV}{app && !app.packaged ? ' (development build)' : ''}</Fact></dl>
          </>
        ) : (
          <>
            <dl>
              <Fact label="App">{clientV}{app && !app.packaged ? ' (development build)' : ''}</Fact>
              <Fact label="Hub">{String(hub.data.version)} <span className="text-small text-tx-3">protocol {String(hub.data.protocol)}, needs app {String(hub.data.min_client_version)} or newer</span></Fact>
              <Fact label="Compatibility"><Chip tone={TONE[sk.level]}>{sk.level === 'ok' ? 'Compatible' : sk.level === 'unknown' ? 'Unknown' : sk.level === 'warn' ? 'Mismatch' : 'Incompatible'}</Chip> <span className="text-small text-tx-2">{sk.message}</span></Fact>
              <Fact label="Updates">
                <span className="text-small text-tx-2">{updateText(upd)}</span>
                {window.irisUpdates && upd?.state !== 'disabled' && <button className={`${BTN} ml-3`} onClick={check} disabled={upd?.state === 'checking'}>Check now</button>}
              </Fact>
            </dl>
            <AboutStatus appVersion={clientV} hubData={hub.data} compat={sk} update={upd} />
            <Rollback v={hub.data} reload={hub.reload} />
            <RestoreSection />
          </>
        )}
        <section className="mt-8" aria-labelledby="about-new">
          <h3 id="about-new" className="mb-2 text-small text-tx-3">What's new</h3>
          {notes.length === 0 ? <p className="text-small text-tx-3">No release notes are bundled with this build.</p> : notes.map((r) => (
            <div key={r.version} className="mb-4">
              <p className="text-body text-tx">{r.version}</p>
              <ul className="mt-1 list-disc space-y-1 pl-5 text-small text-tx-2">{r.items.map((it) => <li key={it}>{it}</li>)}</ul>
            </div>
          ))}
        </section>
      </div>
    </div>
  )
}
