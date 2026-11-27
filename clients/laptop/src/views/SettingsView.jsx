import { useEffect, useRef, useState } from 'react'
import { actions, useStore } from '../lib/store'
import { useApi } from '../lib/useApi'
import { api } from '../lib/rest'
import { cleanOwnerName, OWNER_NAME_MAX } from '../lib/ownerName'
import { config, isElectron } from '../lib/config'
import { ViewHeader, Switch, BTN } from './parts'
import AccessPanel from './AccessPanel'
import Icon from '../components/Icon'
import McpSection from './McpSection'
import LabsSection, { useLabs } from './LabsSection'
import AutonomyPanel from './AutonomyPanel'
import LexiconPanel from './LexiconPanel'
import ConnectionsSummary from './ConnectionsSummary'
import { accessView } from '../lib/accessState'

// Sign-in method AND reachability in one place: "Paired (OAuth)" must never sit next to "Can't reach your hub".
function AccessState() {
  const connected = useStore((s) => s.connected)
  const [authIssue, setAuthIssue] = useState(null)
  useEffect(() => {
    // SA2-03: the main process remembers why the last token refresh failed (e.g. the hub does not recognise this address)
    if (!window.irisAuth || !window.irisAuth.status) return undefined
    let alive = true
    const poll = () => window.irisAuth.status().then((st) => alive && setAuthIssue((st && st.lastError) || null), () => {})
    poll()
    const t = setInterval(poll, 10000)
    return () => { alive = false; clearInterval(t) }
  }, [connected])
  const v = accessView({ auth: config.auth, hasToken: Boolean(config.hubToken), connected, hubUrl: config.hubUrl, isHub: config.isHub, authIssue })
  const tone = v.tone === 'ok' ? 'text-st-ok' : v.tone === 'warn' ? 'text-st-acting' : 'text-st-fail'
  return (
    <div data-testid="access-state" data-tone={v.tone} className="flex max-w-[44ch] shrink-0 flex-col items-end gap-2 text-right max-md:items-start max-md:text-left">
      <span className={`text-small ${tone}`}>{v.label}</span>
      {v.detail && <span className="text-small text-tx-3">{v.detail}</span>}
      {v.checks.length > 0 && (
        <ul data-testid="access-checks" className="list-disc pl-4 text-left text-small text-tx-3">
          {v.checks.map((c) => <li key={c}>{c}</li>)}
        </ul>
      )}
      {v.retry && <button type="button" className={BTN} onClick={actions.reconnect}>Retry</button>}
    </div>
  )
}

function Seg({ label, value, options, onChange }) {
  return (
    <div role="radiogroup" aria-label={label} className="flex shrink-0 rounded-full border border-[var(--line-strong)] p-0.5">
      {options.map(([id, text]) => (
        <button key={id} role="radio" aria-checked={value === id} onClick={() => onChange(id)} className={`press rounded-full px-3 py-1 text-small ${value === id ? 'bg-wash/[0.12] text-tx' : 'text-tx-3 hover:text-tx-2'}`}>
          {text}
        </button>
      ))}
    </div>
  )
}

function Setting({ title, body, children }) {
  return (
    <div data-setting={title} className="flex items-center gap-8 border-t border-[var(--line)] py-5 max-md:flex-col max-md:items-start max-md:gap-3">
      <div className="min-w-0 flex-1">
        <p className="text-lead text-tx">{title}</p>
        <p className="mt-1 max-w-[56ch] text-small leading-relaxed text-tx-3">{body}</p>
      </div>
      {children}
    </div>
  )
}

// A collapsible group of settings (native <details>: keyboard, focus and screen-reader state come for free). A palette jump to a
// setting inside a closed group opens it first (see SettingsView). Groups hold the same settings as before, only tidier.
function Group({ title, note, open = false, children }) {
  return (
    <details open={open} data-group={title} className="group mt-5 first:mt-0">
      <summary className="press hov flex cursor-pointer list-none items-center gap-2 rounded-ctl px-2 py-2 [&::-webkit-details-marker]:hidden [@media(pointer:coarse)]:min-h-11">
        <Icon name="chevron" size={12} className="shrink-0 text-tx-3 transition-transform duration-200 group-open:rotate-90 motion-reduce:transition-none" />
        <span className="text-title text-tx">{title}</span>
        {note && <span className="ml-1 min-w-0 flex-1 truncate text-small text-tx-3">{note}</span>}
      </summary>
      <div>{children}</div>
    </details>
  )
}

function OwnerName({ saved, onSaved }) {
  const [text, setText] = useState(saved || '')
  const [msg, setMsg] = useState('')
  useEffect(() => setText(saved || ''), [saved])
  const save = async () => {
    const c = cleanOwnerName(text)
    if (!c.ok) return setMsg(c.error)
    const r = await api('/api/settings', { method: 'PATCH', body: { owner_name: c.value } })
    if (!r.ok) return setMsg(r.error || 'Could not save right now.')
    setMsg(c.value ? 'Saved.' : 'Cleared.')
    onSaved?.()
  }
  return (
    <div className="flex shrink-0 flex-col items-end gap-1">
      <input aria-label="What should IRIS call you?" value={text} maxLength={OWNER_NAME_MAX} placeholder="Your first name"
        onChange={(e) => { setText(e.target.value); setMsg('') }} onBlur={save} onKeyDown={(e) => e.key === 'Enter' && e.currentTarget.blur()}
        className="w-56 rounded-ctl border border-[var(--line-strong)] bg-transparent px-3 py-1.5 text-small text-tx" />
      {msg && <span role="status" className="text-small text-tx-3">{msg}</span>}
    </div>
  )
}

export default function SettingsView() {
  const labs = useLabs()
  const vp = useStore((s) => s.viewParam)
  const root = useRef(null)
  // The palette can jump to a setting by name.
  useEffect(() => {
    if (!vp.scrollTo) return
    const t = setTimeout(() => {
      const el = [...(root.current?.querySelectorAll('[data-setting]') || [])].find((e) => e.getAttribute('data-setting') === vp.scrollTo)
      for (let d = el?.closest('details'); d; d = d.parentElement?.closest('details')) d.open = true // a closed group must not hide the target
      el?.scrollIntoView({ block: 'center', behavior: 'smooth' })
      el?.classList.add('flash')
      setTimeout(() => el?.classList.remove('flash'), 1600)
    }, 120)
    return () => clearTimeout(t)
  }, [vp])
  const quiet = useStore((s) => s.quiet)
  const prefs = useStore((s) => s.prefs)
  const hubSettings = useApi('/api/settings')
  const extra = hubSettings.data && typeof hubSettings.data === 'object' && !Array.isArray(hubSettings.data) ? Object.entries(hubSettings.data).filter(([, v]) => ['string', 'number', 'boolean'].includes(typeof v)) : []

  return (
    <div ref={root} className="h-full overflow-y-auto pb-10">
      <ViewHeader title="Settings" />
      <div className="max-w-col px-8">
        <Group title="General" note="Quiet mode, name, theme, text size" open>
          <Setting title="Quiet mode" body="Pauses proactive notifications. IRIS keeps watching and still answers you; it just stops raising things on its own.">
            <Switch on={quiet} onChange={actions.setQuiet} label="Quiet mode" />
          </Setting>
          <Setting title="What should IRIS call you?" body="Optional. IRIS uses this name now and then. Leave it empty and it says “the user” in its own instructions.">
            <OwnerName saved={hubSettings.data?.owner_name} onSaved={hubSettings.reload} />
          </Setting>
          <Setting title="Open in" body="Which view IRIS opens in. “Last used” remembers where you left it.">
            <Seg label="Open in" value={prefs.startIn} options={[['last', 'Last used'], ['ambient', 'Ambient'], ['command', 'Command Center']]} onChange={(v) => actions.setPrefs({ startIn: v })} />
          </Setting>
          <Setting title="Theme" body="Follows your system by default. Light keeps the same contrast standard as dark.">
            <Seg label="Theme" value={prefs.theme} options={[['system', 'System'], ['dark', 'Dark'], ['light', 'Light']]} onChange={(v) => actions.setPrefs({ theme: v })} />
          </Setting>
          <Setting title="Text size" body="Scales the whole window.">
            <Seg label="Text size" value={String(prefs.fontScale)} options={[['0.9', 'Small'], ['1', 'Default'], ['1.1', 'Large'], ['1.25', 'Larger']]} onChange={(v) => actions.setPrefs({ fontScale: Number(v) })} />
          </Setting>
          <Setting title="About and updates" body="App and hub versions, what's new, and rolling the hub back if an update goes wrong.">
            <button className="press hov rounded-ctl border border-[var(--line-strong)] px-3 py-1.5 text-small text-tx-2 hover:text-tx" onClick={() => actions.setView('about')}>Open About</button>
          </Setting>
        </Group>
        <Group title="Connection and access" note="Hub, devices, accounts" open>
          <Setting title="Hub" body="Set in config.json. Use the Tailscale or LAN address for a remote device.">
            <span className="font-mono text-small text-tx-2">{config.hubUrl}</span>
          </Setting>
          <Setting
            title="Access"
            body={config.auth === 'oauth' ? 'This device paired with the hub through the device-code flow; its refresh token is kept in the OS credential store.' : 'hub_token in config.json, sent as the first frame and as a Bearer header on REST calls. Pair with --oauth to stop sharing a token.'}
          >
            <AccessState />
          </Setting>
          <Setting title="This device" body={isElectron ? 'How other devices can address this machine.' : 'Running in a browser; device identity comes from URL defaults.'}>
            <span className="font-mono text-small text-tx-2">{config.deviceName || config.hostname}</span>
          </Setting>
          <AccessPanel />
          {extra.map(([k, v]) => (
            <Setting key={k} title={k.replace(/_/g, ' ')} body="Reported by the hub.">
              <span className="font-mono text-small text-tx-2">{String(v)}</span>
            </Setting>
          ))}
          <ConnectionsSummary />
          {(labs.enabled) && <McpSection />}
        </Group>
        <Group title="Permissions" note="What IRIS may do on its own" open>
          <AutonomyPanel />
        </Group>
        <Group title="Advanced" note="Vocabulary, Labs">
          <LexiconPanel />
          <LabsSection />
        </Group>
        <div className="mt-6 border-t border-[var(--line)] pt-5 text-small text-tx-3">
          <p>Ctrl+Space switches mode. Esc interrupts a running task. Press / or just start typing to write to IRIS.</p>
        </div>
      </div>
    </div>
  )
}
