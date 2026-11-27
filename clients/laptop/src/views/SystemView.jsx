import { useApi } from '../lib/useApi'
import { ViewHeader, Loading, RestNote, Meter, Empty } from './parts'

function Row({ label, value, pct, detail }) {
  return (
    <div className="grid grid-cols-[110px_1fr_150px] items-center gap-x-6 border-t border-[var(--line)] py-4 max-md:grid-cols-[minmax(0,1fr)_auto] max-md:gap-x-4 max-md:gap-y-2.5">
      <span className="text-body text-tx-2 max-md:row-start-1">{label}</span>
      <div className="max-md:col-span-2 max-md:row-start-2">
        <Meter value={pct} />
      </div>
      <span className="text-right font-mono text-small text-tx tnum max-md:col-start-2 max-md:row-start-1">
        {value}
        {detail && <span className="ml-2 text-tx-3">{detail}</span>}
      </span>
    </div>
  )
}

export default function SystemView() {
  const res = useApi('/api/system', { poll: 5000 })
  const d = res.data
  const gpu = d?.gpu

  return (
    <div className="h-full overflow-y-auto pb-10">
      <ViewHeader
        title="System"
        note={d?.ok ? `${d.hostname} · ${d.os} ${d.os_version}` : 'Hub machine telemetry, refreshed every few seconds.'}
      />
      {res.loading && !d ? (
        <Loading />
      ) : res.missing || res.error ? (
        <RestNote res={res} what="Telemetry" />
      ) : !d?.ok ? (
        <Empty title="Telemetry unavailable" body={d?.error || 'The hub could not read system stats.'} />
      ) : (
        <div className="max-w-col px-8">
          <Row label="Processor" pct={d.cpu_percent} value={`${Math.round(d.cpu_percent)}%`} />
          <Row label="Memory" pct={d.ram_percent} value={`${d.ram_used_gb} / ${d.ram_total_gb} GB`} />
          <Row label="Disk" pct={d.disk_percent} value={`${Math.round(d.disk_percent)}%`} />
          {d.battery_percent != null && <Row label="Battery" pct={d.battery_percent} value={`${Math.round(d.battery_percent)}%`} />}
          {gpu && (
            <>
              <Row label="GPU" pct={gpu.utilization_percent} value={`${Math.round(gpu.utilization_percent)}%`} detail={`${Math.round(gpu.temperature_c)}°C`} />
              <Row
                label="VRAM"
                pct={(gpu.vram_used_mb / gpu.vram_total_mb) * 100}
                value={`${(gpu.vram_used_mb / 1024).toFixed(1)} / ${(gpu.vram_total_mb / 1024).toFixed(1)} GB`}
              />
              <p className="border-t border-[var(--line)] pt-3 font-mono text-micro text-tx-3">{gpu.name}</p>
            </>
          )}
        </div>
      )}
    </div>
  )
}
