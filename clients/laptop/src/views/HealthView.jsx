import { useState } from 'react'
import { api } from '../lib/rest'
import { useApi } from '../lib/useApi'
import { healthRows, trendText } from '../lib/machineHealth'
import { showText } from '../lib/preview'
import AutonomyHealthSection from './AutonomyHealthSection'
import { ViewHeader, Loading, RestNote, Empty, Chip, ErrorNote, BTN } from './parts'

// Machine health per connected device: stored disk trend up front, a read-only check on demand (battery wear, drive
// health, free space, pending restart, Tailscale). Nothing here changes the machine.
function DeviceRow({ d }) {
  const [state, setState] = useState({ busy: false, res: null, error: null })
  const check = async () => {
    setState({ busy: true, res: null, error: null })
    const r = await api('/api/health/check', { method: 'POST', body: { device: d.device_id } })
    if (r.ok && r.data?.ok) setState({ busy: false, res: r.data, error: null })
    else setState({ busy: false, res: null, error: r.data?.error || r.error || 'The check failed.' })
  }
  const rows = state.res ? healthRows(state.res) : []
  return (
    <li className="border-t border-[var(--line)] py-5" data-testid="health-device">
      <div className="flex items-center gap-3">
        <p className="min-w-0 flex-1 truncate text-lead text-tx">{showText(d.name).text}</p>
        {d.is_hub && <Chip>this hub</Chip>}
        <button className={BTN} disabled={!d.can_check || state.busy} onClick={check}>
          {state.busy ? 'Checking…' : 'Check now'}
        </button>
      </div>
      <p className="mt-1 text-small text-tx-3">{trendText(d.disk_trend)}</p>
      {state.error && <ErrorNote className="mt-2">{showText(state.error).text}</ErrorNote>}
      {state.res && (
        <div className="mt-3">
          {state.res.findings?.length > 0 && (
            <ul className="mb-3 space-y-1 text-body text-tx" aria-label="Needs attention">
              {state.res.findings.map((f) => (
                <li key={f} className="flex gap-2"><span className="mt-2 h-1.5 w-1.5 shrink-0 rounded-full bg-st-attention" />{showText(f).text}</li>
              ))}
            </ul>
          )}
          <dl className="space-y-1.5">
            {rows.map((r, i) => (
              <div key={`${r.label}-${i}`} className="grid grid-cols-[110px_1fr] items-center gap-x-6 text-small">
                <dt className="text-tx-3">{r.label}</dt>
                <dd className="min-w-0 text-tx"><Chip tone={r.tone}>{showText(r.value).text}</Chip></dd>
              </div>
            ))}
          </dl>
        </div>
      )}
    </li>
  )
}

export default function HealthView() {
  const res = useApi('/api/health/machines', { poll: 30000 })
  const devices = res.data?.devices || []
  return (
    <div className="h-full overflow-y-auto pb-10">
      <ViewHeader title="Health" note="Battery, disk and network health of your devices. Checks only read; they never change anything." />
      {res.loading && !res.data ? (
        <Loading />
      ) : res.missing || res.error ? (
        <RestNote res={res} what="Machine health" />
      ) : devices.length === 0 ? (
        <Empty title="No devices connected" body="Devices appear here when a client or device agent registers with the hub." />
      ) : (
        <ul className="max-w-col px-8">{devices.map((d) => <DeviceRow key={d.device_id} d={d} />)}</ul>
      )}
      <AutonomyHealthSection />
    </div>
  )
}
