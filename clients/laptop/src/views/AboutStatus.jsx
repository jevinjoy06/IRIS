import { useState } from 'react'
import { useApi } from '../lib/useApi'
import { config, httpBase } from '../lib/config'
import { authHeaders } from '../lib/auth'
import { clientLogText } from '../lib/clientLog'
import { requestDiagnostics, saveBlob } from '../lib/diagnostics'
import { labsState } from '../lib/labs'
import { channelText, labsLine, pairingState, diagnosticsText, safetyWordsLine } from '../lib/about'
import { Chip, BTN } from './parts'

// About > status block: which update channel you are on, whether this device is paired with this hub (and the safety
// words to compare), whether Labs is on, and a way to hand support the facts. Everything here is read-only except the
// two buttons; the summary never includes addresses, keys or messages.
const TONE = { ok: 'ok', warn: 'warn', error: 'fail', unknown: 'plain' }
const LABEL = { ok: 'Paired', warn: 'Not locked', error: 'Different hub', unknown: 'Unknown' }
const NONCE = () => Array.from(globalThis.crypto.getRandomValues(new Uint8Array(12)), (b) => b.toString(16).padStart(2, '0')).join('')

function Fact({ label, children }) {
  return (
    <div className="grid grid-cols-[130px_1fr] items-baseline gap-x-6 border-t border-[var(--line)] py-3 text-body">
      <dt className="text-small text-tx-3">{label}</dt>
      <dd className="min-w-0 text-tx [overflow-wrap:anywhere]">{children}</dd>
    </div>
  )
}

export default function AboutStatus({ appVersion, hubData, compat, update }) {
  const [nonce] = useState(NONCE)
  const ident = useApi(`/api/hub-identity?nonce=${nonce}`)
  const labsRes = useApi('/api/labs')
  const [msg, setMsg] = useState({ ok: '', error: '', busy: false })
  const labs = labsState(labsRes)
  const pairing = pairingState(ident.data && !ident.error ? ident.data : null, config.hubId)

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(diagnosticsText({ appVersion, hub: hubData, compat, update, labs, pairing }))
      setMsg({ ok: 'Copied. Paste it into a message to whoever helps you with IRIS.', error: '', busy: false })
    } catch {
      setMsg({ ok: '', error: 'IRIS could not use the clipboard. Use Save diagnostics file instead.', busy: false })
    }
  }
  const save = async () => {
    setMsg({ ok: '', error: '', busy: true })
    const r = await requestDiagnostics({ base: httpBase(), headers: await authHeaders(), clientLog: clientLogText() })
    if (!r.ok) return setMsg({ ok: '', error: r.error, busy: false })
    saveBlob(r.blob, r.filename)
    setMsg({ ok: 'Saved. It holds no passwords, addresses or conversations.', error: '', busy: false })
  }

  return (
    <section className="mt-8" aria-labelledby="about-status">
      <h3 id="about-status" className="mb-2 text-small text-tx-3">This device and this hub</h3>
      <dl>
        <Fact label="Update channel"><span className="text-small text-tx-2">{channelText(appVersion)}</span></Fact>
        <Fact label="Pairing">
          <Chip tone={TONE[pairing.level]}>{LABEL[pairing.level]}</Chip> <span className="text-small text-tx-2">{pairing.text}</span>
          {pairing.words.length > 0 && <p className="mt-1 text-body text-tx">{safetyWordsLine(pairing.words)}</p>}
        </Fact>
        <Fact label="Labs"><span className="text-small text-tx-2">{labsLine(labs)}</span></Fact>
      </dl>
      <div className="mt-3 flex flex-wrap items-center gap-2">
        <button className={BTN} onClick={copy}>Copy diagnostics</button>
        <button className={BTN} onClick={save} disabled={msg.busy}>{msg.busy ? 'Making the file…' : 'Save diagnostics file'}</button>
      </div>
      <div aria-live="polite" className="mt-2 text-small">
        {msg.ok && <p className="text-st-ok">{msg.ok}</p>}
        {msg.error && <p role="alert" className="text-st-fail">{msg.error}</p>}
      </div>
    </section>
  )
}
