import { useCallback, useEffect, useState } from 'react'
import { ViewHeader, Empty, ErrorNote, Loading, BTN } from './parts'
import { useLabs } from './LabsSection'
import { useStore } from '../lib/store'
import ToolList from '../workshop/ToolList'
import ToolDetail from '../workshop/ToolDetail'
import Proposals from '../workshop/Proposals'
import ImportPanel from '../workshop/ImportPanel'
import { Banner } from '../workshop/parts'
import { forge } from '../workshop/forgeApi'
import { NOTICE, failure, forgeOff, workshopAllowed } from '../lib/workshop'

// Tool Workshop (Labs `tool_forge`). Present only for the owner while Labs is on and the hub says the forge is live:
// until the hub's owner-only status route answers 200 this view renders nothing, so a non-owner or a Labs-off device
// sees no trace of it. Every string from the hub is shown as inert text (see src/workshop/parts.jsx).

/** The always-visible dry-run notice (UD-F2). Exported for tests. */
export function DryRunNotice() {
  return (
    <div className="max-w-col px-8 pb-2 max-md:px-4">
      <Banner tone="info" title={NOTICE} role="note">Nothing a forged tool does here can touch your files, messages or accounts. You decide what each tool may do next.</Banner>
    </div>
  )
}

/** Presentational shell, so tests can render each state without a hub. */
export function WorkshopShell({ state, tools, proposals, children, onRetry }) {
  if (state === 'hidden') return null
  return (
    <div className="h-full overflow-y-auto pb-10" data-testid="workshop">
      <ViewHeader title="Tool Workshop" note="Small helper tools IRIS has written. Read each one before you let it do anything." />
      <DryRunNotice />
      {state === 'loading' && <Loading />}
      {state === 'off' && <Empty title="The Workshop is off" body="Turn it on in Settings, then Labs. While it is off, no tool can be written, shown or run." />}
      {state === 'error' && <div className="max-w-col px-8 max-md:px-4"><ErrorNote title="Could not load the Workshop" body="Nothing was changed." onRetry={onRetry} /></div>}
      {state === 'ready' && children}
      <span hidden data-count={(tools || []).length + (proposals || []).length} />
    </div>
  )
}

export default function WorkshopView() {
  const labs = useLabs()
  const viewParam = useStore((s) => s.viewParam)
  const connected = useStore((s) => s.connected)
  const [state, setState] = useState('loading') // loading | hidden | off | error | ready
  const [tools, setTools] = useState([])
  const [proposals, setProposals] = useState([])
  const [open, setOpen] = useState(null) // { name, hash }
  const [err, setErr] = useState(null)

  const load = useCallback(async () => {
    const st = await forge.status()
    if (!workshopAllowed(labs.enabled, st)) { setState(labs.loading ? 'loading' : 'hidden'); return }
    if (forgeOff(st.data)) { setState('off'); return }
    const [t, p] = await Promise.all([forge.tools(), forge.proposals()])
    if (!t.ok) { setErr(failure(t)); setState(t.missing ? 'hidden' : 'error'); return }
    setErr(null)
    setTools(Array.isArray(t.data?.tools) ? t.data.tools : [])
    setProposals(p.ok && Array.isArray(p.data?.proposals) ? p.data.proposals : [])
    setState('ready')
  }, [labs.enabled, labs.loading])

  useEffect(() => { if (connected !== false) load() }, [load, connected])
  // A link from Needs you carries the tool name: "tool:<name>".
  useEffect(() => {
    const q = viewParam?.q || ''
    if (q.startsWith('tool:')) setOpen({ name: q.slice(5), hash: undefined })
  }, [viewParam?.n]) // eslint-disable-line react-hooks/exhaustive-deps

  return (
    <WorkshopShell state={state} tools={tools} proposals={proposals} onRetry={load}>
      {open ? (
        <ToolDetail
          name={open.name}
          hash={open.hash}
          onBack={() => { setOpen(null); load() }}
          onChanged={load}
          onSelectVersion={(hash) => setOpen({ name: open.name, hash })}
        />
      ) : (
        <div className="max-w-col px-8 max-md:px-4">
          {err && <p role="alert" className="mb-3 text-small text-st-fail">{err.message}</p>}
          <section aria-labelledby="ws-tools">
            <div className="flex items-center gap-3">
              <h3 id="ws-tools" className="text-small font-medium text-tx-2">Your tools</h3>
              <button type="button" className={BTN} onClick={load}>Refresh</button>
            </div>
            <div className="mt-2"><ToolList tools={tools} onOpen={(name, hash) => setOpen({ name, hash })} /></div>
          </section>
          <Proposals proposals={proposals} onDecided={load} />
          <ImportPanel onImported={load} />
        </div>
      )}
    </WorkshopShell>
  )
}
