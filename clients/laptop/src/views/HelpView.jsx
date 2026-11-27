import { useMemo, useState } from 'react'
import { useStore } from '../lib/store'
import { httpBase } from '../lib/config'
import { authHeaders } from '../lib/auth'
import { clientLogText } from '../lib/clientLog'
import { requestDiagnostics, saveBlob } from '../lib/diagnostics'
import { checkSummary } from '../lib/healthDot'
import { searchTopics, topicsFromFiles } from '../lib/help'
import { useHealthIssues } from '../components/HealthBanner'
import { ViewHeader, BTN, BTN_SOLID } from './parts'

// Bundled at build time: Help works with no network (V1-13).
const FILES = import.meta.glob('../../help/*.md', { query: '?raw', import: 'default', eager: true })
const TOPICS = topicsFromFiles(FILES)
const SUPPORT = import.meta.env?.VITE_IRIS_SUPPORT_EMAIL || ''

function Inline({ nodes }) {
  return nodes.map((n, i) => {
    if (n.t === 'b') return <strong key={i} className="text-tx">{n.v}</strong>
    if (n.t === 'code') return <code key={i} className="rounded bg-ink-2 px-1 font-mono text-small">{n.v}</code>
    if (n.t === 'a') return <a key={i} href={n.href} target="_blank" rel="noopener noreferrer" className="text-st-idle underline">{n.v}</a>
    return <span key={i}>{n.v}</span>
  })
}

function Page({ topic }) {
  return (
    <article className="max-w-prose space-y-3 text-body text-tx-2" aria-label={topic.title}>
      {topic.blocks.map((b, i) => {
        if (b.t === 'h') return b.level === 1
          ? <h2 key={i} className="text-lead text-tx">{<Inline nodes={b.inline} />}</h2>
          : <h3 key={i} className="mt-4 text-body font-medium text-tx"><Inline nodes={b.inline} /></h3>
        if (b.t === 'ul') return <ul key={i} className="list-disc space-y-1 pl-5">{b.items.map((it, j) => <li key={j}><Inline nodes={it} /></li>)}</ul>
        if (b.t === 'ol') return <ol key={i} className="list-decimal space-y-1 pl-5">{b.items.map((it, j) => <li key={j}><Inline nodes={it} /></li>)}</ol>
        return <p key={i}><Inline nodes={b.inline} /></p>
      })}
    </article>
  )
}

export default function HelpView() {
  const connected = useStore((s) => s.connected)
  const { issues } = useHealthIssues()
  const [q, setQ] = useState('')
  const [open, setOpen] = useState(TOPICS[0]?.id)
  const [checked, setChecked] = useState(false)
  const [diag, setDiag] = useState({ busy: false, msg: '', error: '' })
  const shown = useMemo(() => searchTopics(TOPICS, q), [q])
  const topic = TOPICS.find((t) => t.id === open) || shown[0]
  const sum = checkSummary(issues)

  const make = async () => {
    setDiag({ busy: true, msg: '', error: '' })
    const r = await requestDiagnostics({ base: httpBase(), headers: await authHeaders(), clientLog: clientLogText() })
    if (!r.ok) return setDiag({ busy: false, msg: '', error: r.error })
    saveBlob(r.blob, r.filename)
    setDiag({ busy: false, msg: 'Saved. Open the zip to see what is in it before you send it. It holds no passwords, addresses or conversations.', error: '' })
  }

  return (
    <div className="h-full overflow-y-auto pb-10">
      <ViewHeader title="Help" note="Answers, a health check and a file for support." />
      <section className="mt-2 flex px-8 flex-wrap items-start gap-3" aria-label="Fix a problem">
        <button className={BTN_SOLID} onClick={() => setChecked(true)}>Check IRIS</button>
        <button className={BTN} onClick={make} disabled={diag.busy || !connected}>{diag.busy ? 'Making the file…' : 'Create diagnostics file'}</button>
        <p className="min-w-[16rem] flex-1 text-small text-tx-3">
          {SUPPORT ? <>Need a person? Write to <a className="text-st-idle underline" href={`mailto:${SUPPORT}`}>{SUPPORT}</a> and attach the diagnostics file.</> : 'Need a person? Send the diagnostics file to whoever set IRIS up for you.'}
        </p>
      </section>
      <div aria-live="polite" className="mt-3 px-8 space-y-2 text-small">
        {checked && (sum.ok
          ? <p className="text-st-ok">Everything looks fine.</p>
          : sum.lines.map((l, i) => <p key={i}><span className="text-tx">{l.title}.</span> <span className="text-tx-3">{l.body}</span></p>))}
        {!connected && <p className="text-tx-3">This device is not connected to the hub, so the diagnostics file cannot be made from here.</p>}
        {diag.msg && <p className="text-st-ok">{diag.msg}</p>}
        {diag.error && <p role="alert" className="text-st-fail">{diag.error}</p>}
      </div>

      <div className="mt-6 grid gap-8 px-8 md:grid-cols-[220px_1fr]">
        <nav aria-label="Help topics">
          <label className="block text-micro uppercase tracking-wide text-tx-3" htmlFor="help-search">Search help</label>
          <input id="help-search" value={q} onChange={(e) => setQ(e.target.value)} className="mt-1 w-full rounded-ctl border border-[var(--line)] bg-ink-1 px-3 py-2 text-body text-tx" />
          <ul className="mt-3 space-y-1">
            {shown.map((t) => (
              <li key={t.id}>
                <button onClick={() => setOpen(t.id)} aria-current={topic?.id === t.id ? 'page' : undefined}
                  className={`press hov w-full rounded-ctl px-3 py-2 text-left text-body ${topic?.id === t.id ? 'bg-wash/[0.07] text-tx' : 'text-tx-2'}`}>
                  {t.title}
                </button>
              </li>
            ))}
            {!shown.length && <li className="px-3 text-small text-tx-3">No page matches that.</li>}
          </ul>
        </nav>
        <div>{topic ? <Page topic={topic} /> : null}</div>
      </div>
    </div>
  )
}
