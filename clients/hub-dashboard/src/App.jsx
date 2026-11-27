import { useState, useEffect, useRef, useMemo } from 'react'
import NavRail from './components/NavRail'
import TelemetryView from './components/TelemetryView'
import MemoryView from './components/MemoryView'
import ActivityView from './components/ActivityView'
import SettingsView from './components/SettingsView'
import ChatDrawer from './components/ChatDrawer'
import OrbHero from './components/OrbHero'
import useIrisConnection from './hooks/useIrisConnection'
import { hubJson, HubError } from './lib/hubApi.mjs'
import { describeConnection } from './lib/status.mjs'
import { makeTokenProvider } from './lib/token.mjs'

const HISTORY_LEN = 40

export default function App() {
  const hubHttp = window.irisConfig?.hubHttp || 'http://localhost:7865'
  const hubWs = window.irisConfig?.hubWs || 'ws://localhost:7865/ws'
  const pollMs = window.irisConfig?.pollIntervalMs || 2000

  const [view, setView] = useState('telemetry')
  const [chatOpen, setChatOpen] = useState(false)
  const tokens = useMemo(() => makeTokenProvider(window.irisConfig, window.irisAuth), [])
  const iris = useIrisConnection(hubWs, tokens)
  const [online, setOnline] = useState(typeof navigator === 'undefined' ? true : navigator.onLine)
  useEffect(() => {
    const up = () => setOnline(true)
    const down = () => setOnline(false)
    window.addEventListener('online', up)
    window.addEventListener('offline', down)
    return () => { window.removeEventListener('online', up); window.removeEventListener('offline', down) }
  }, [])
  const lastAssistant = [...iris.messages].reverse().find(m => m.role === 'assistant')?.text
  const [system, setSystem] = useState(null)
  const [status, setStatus] = useState(null)
  const [pollError, setPollError] = useState(null)
  const conn = describeConnection({
    wsOpen: iris.connected,
    wsAuthFailed: iris.authFailed,
    poll: pollError ? { ok: false, ...pollError } : status ? { ok: true } : null,
    tokenError: iris.tokenError,
    online,
  }, hubHttp)
  const historyRef = useRef({ cpu: [], ram: [], disk: [], gpu: [] })
  const [, forceTick] = useState(0)

  useEffect(() => {
    let cancelled = false

    const poll = async () => {
      try {
        const { token } = await tokens.get()
        const [sysData, statusData] = await Promise.all([
          hubJson(hubHttp, '/api/system', { token }),
          hubJson(hubHttp, '/status', { token }),
        ])
        if (cancelled) return
        if (sysData.ok) {
          const h = historyRef.current
          const push = (arr, v) => (Number.isFinite(Number(v)) ? [...arr, Number(v)].slice(-HISTORY_LEN) : arr)
          h.cpu = push(h.cpu, sysData.cpu_percent)
          h.ram = push(h.ram, sysData.ram_percent)
          h.disk = push(h.disk, sysData.disk_percent)
          if (sysData.gpu) h.gpu = push(h.gpu, sysData.gpu.utilization_percent)
          setSystem(sysData)
          forceTick(t => t + 1)
        }
        setStatus(statusData)
        setPollError(null)
      } catch (e) {
        if (cancelled) return
        if (e instanceof HubError && e.kind === 'unauthorized') tokens.invalidate()
        setPollError(e instanceof HubError ? { kind: e.kind, message: e.message } : { kind: 'http', message: String(e) })
      }
    }

    poll()
    const id = setInterval(poll, pollMs)
    return () => { cancelled = true; clearInterval(id) }
  }, [hubHttp, pollMs, tokens])

  return (
    <div className="relative h-screen flex bg-void text-ink overflow-hidden">
      <NavRail view={view} onChangeView={setView} chatOpen={chatOpen} onToggleChat={() => setChatOpen(o => !o)} />

      <div className="flex-1 flex flex-col">
        <header className="flex items-center gap-6 px-8 py-6 border-b border-hairline">
          <OrbHero orbState={iris.orbState} size={168} />
          <div className="flex flex-col gap-1.5 min-w-0">
            <div className="font-display font-semibold text-2xl tracking-tight">IRIS Control Center</div>
            <div className="text-xs font-mono text-ink-muted">Hub admin · runs on the hub machine</div>
            <div className="text-sm font-mono text-ink-muted">
              {{
                disconnected: conn.level === 'offline' || conn.level === 'auth' ? 'offline' : 'reconnecting…',
                thinking: 'thinking…',
                working: 'working…',
                streaming: 'responding…',
                idle: 'listening',
              }[iris.orbState]}
            </div>
            {lastAssistant && (
              <div className="text-sm text-ink-muted mt-1 line-clamp-2 max-w-md">{lastAssistant}</div>
            )}
          </div>
          {conn.level !== 'connected' && (
            <div
              role="status"
              className={`text-xs font-mono ml-auto max-w-sm min-w-0 break-words ${conn.level === 'reconnecting' ? 'text-ink-muted' : 'text-critical'}`}
              title={conn.detail}
            >
              <div>{conn.headline}</div>
              {conn.detail && <div className="text-ink-muted mt-1">{conn.detail}</div>}
            </div>
          )}
        </header>

        {view === 'telemetry' && <TelemetryView system={system} status={status} history={historyRef.current} />}
        {view === 'memory' && <MemoryView hubHttp={hubHttp} tokens={tokens} />}
        {view === 'activity' && <ActivityView />}
        {view === 'settings' && <SettingsView status={status} />}
      </div>

      <ChatDrawer
        open={chatOpen}
        onClose={() => setChatOpen(false)}
        connected={iris.connected}
        sending={iris.sending}
        messages={iris.messages}
        send={iris.send}
      />
    </div>
  )
}
