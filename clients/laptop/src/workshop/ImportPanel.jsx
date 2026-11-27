import { useRef, useState } from 'react'
import { BTN, BTN_SOLID, FIELD } from '../views/parts'
import { Banner, Plain } from './parts'
import { forge } from './forgeApi'
import { MAX_IMPORT_BYTES, importOutcome, phraseMatches, pinnedKeyStatus, toBase64 } from '../lib/workshop'

/** Import a signed bundle from another of your devices. It always arrives as "Ready for you to check", never approved. */
export default function ImportPanel({ onImported }) {
  const fileRef = useRef(null)
  const [file, setFile] = useState(null)
  const [b64, setB64] = useState('')
  const [pw, setPw] = useState('')
  const [busy, setBusy] = useState(false)
  const [out, setOut] = useState(null)
  const [typed, setTyped] = useState('')
  const [keyNote, setKeyNote] = useState(null)

  const pick = async (e) => {
    const f = e.target.files?.[0]
    setOut(null); setTyped(''); setKeyNote(null); setB64(''); setFile(null)
    if (!f) return
    if (f.size > MAX_IMPORT_BYTES) { setOut({ kind: 'error', text: 'That file is too big to be a tool bundle.' }); return }
    try {
      const bytes = new Uint8Array(await f.arrayBuffer())
      setFile(f.name); setB64(toBase64(bytes))
    } catch { setOut({ kind: 'error', text: 'Could not read that file.' }) }
  }
  const run = async (allow) => {
    setBusy(true)
    const r = await forge.importBundle(b64, { password: pw, allowNewVersion: allow, addVersionConfirm: allow ? typed : undefined })
    setBusy(false)
    const o = importOutcome(r)
    setOut(o)
    setKeyNote(pinnedKeyStatus(r))
    if (o.kind === 'ok') { setTyped(''); onImported?.() }
  }
  const needType = out?.kind === 'confirm'
  const typedOk = needType && phraseMatches(typed, out.phrase, { caseSensitive: true })

  return (
    <section aria-labelledby="ws-import" className="mt-6">
      <h3 id="ws-import" className="text-small font-medium text-tx-2">Import a tool from another of your devices</h3>
      <p className="mt-1 max-w-prose text-small text-tx-3">Only files signed by this hub or by a key you pinned are accepted. An imported tool never keeps an approval from elsewhere: it starts as &ldquo;Ready for you to check&rdquo;.</p>
      <div className="mt-2 flex flex-wrap items-end gap-3">
        <label className="text-small text-tx-2">Bundle file
          <input ref={fileRef} type="file" accept=".irisforge,application/octet-stream" className="mt-1 block text-small text-tx" onChange={pick} />
        </label>
        <label className="text-small text-tx-2">Password (if the file has one)
          <input type="password" autoComplete="off" className={`${FIELD} mt-1 max-w-xs`} value={pw} onChange={(e) => setPw(e.target.value)} />
        </label>
        <button type="button" className={BTN} disabled={busy || !b64} onClick={() => run(false)}>Import</button>
      </div>
      {file && <p className="mt-1 text-micro text-tx-3">Chosen: <Plain max={80}>{file}</Plain></p>}
      <div aria-live="polite" className="mt-3 max-w-prose">
        {out?.kind === 'ok' && (
          <Banner tone="ok" title={`Imported: ${out.name}`}>
            {out.text}
            {out.exporter && <span className="block">Exported by: <Plain max={40}>{out.exporter}</Plain></span>}
            {keyNote && <span className="block">{keyNote.text}</span>}
            {out.warnings.map((w, i) => <span key={i} className="block">{w}</span>)}
          </Banner>
        )}
        {out?.kind === 'error' && (
          <Banner tone="fail" role="alert" title="Not imported">
            {out.text}{out.detail ? <span className="block"><Plain max={300}>{out.detail}</Plain></span> : null}
            {keyNote && <span className="block">{keyNote.text}</span>}
          </Banner>
        )}
        {out?.kind === 'collision' && (
          <Banner tone="warn" title={`You already have ${out.name}`}>
            {out.text}
            <button type="button" className={`${BTN} mt-2 block`} disabled={busy} onClick={() => run(true)}>Add as a new version...</button>
          </Banner>
        )}
        {needType && (
          <Banner tone="warn" role="alert" title={`Add a new version of ${out.name}?`}>
            {out.text}
            <span className="mt-2 block font-mono text-tx" data-testid="add-version-phrase">{out.phrase}</span>
            <label htmlFor="ws-add-version" className="mt-2 block text-tx-2">Type it exactly</label>
            <input id="ws-add-version" className={`${FIELD} mt-1 font-mono`} value={typed} onChange={(e) => setTyped(e.target.value)} autoComplete="off" spellCheck={false} />
            <button type="button" className={`${BTN_SOLID} mt-2`} disabled={busy || !typedOk} onClick={() => run(true)}>Add the new version</button>
          </Banner>
        )}
      </div>
    </section>
  )
}
