import GaugeRing from './GaugeRing'
import StatTile from './StatTile'
import Sparkline from './Sparkline'
import { num, plural } from '../lib/format.mjs'

export default function TelemetryView({ system, status, history }) {
  if (!system) {
    return (
      <div className="flex-1 flex items-center justify-center text-ink-muted font-mono text-sm">
        waiting for first reading…
      </div>
    )
  }

  const gpu = system.gpu
  const hostLine = [system.hostname, [system.os, system.os_version].filter(Boolean).join(' ')].filter(Boolean).join(' · ')

  return (
    <div className="flex-1 overflow-y-auto p-6">
      <div className="text-sm text-ink-muted font-mono mb-6 break-words">{hostLine}</div>

      <div className="grid grid-cols-[auto_minmax(0,1fr)] gap-6">
        <div className="rounded-lg border border-hairline bg-panel p-6 flex flex-col items-center gap-3">
          {gpu ? (
            <>
              <GaugeRing
                value={gpu.utilization_percent}
                label="GPU"
                sublabel={`${num(gpu.vram_used_mb, 0)}/${num(gpu.vram_total_mb, 0)} MB`}
              />
              <div className="text-xs text-ink-muted text-center max-w-[180px] break-words">
                {gpu.name}
                <br />
                {num(gpu.temperature_c, 0)}°C
              </div>
              <Sparkline data={history.gpu} />
            </>
          ) : (
            <div className="text-sm text-ink-muted h-[196px] flex items-center">no NVIDIA GPU detected</div>
          )}
        </div>

        <div className="grid grid-cols-2 gap-4 min-w-0">
          <StatTile
            label="CPU"
            value={num(system.cpu_percent)}
            history={history.cpu}
            color="#4ee6b8"
          />
          <StatTile
            label="RAM"
            value={num(system.ram_percent)}
            detail={`${num(system.ram_used_gb)} / ${num(system.ram_total_gb)} GB`}
            history={history.ram}
            color="#4ee6b8"
          />
          <StatTile
            label="Disk"
            value={num(system.disk_percent)}
            history={history.disk}
            color="#4ee6b8"
          />
          <div className="rounded-lg border border-hairline bg-panel p-4 flex flex-col gap-2">
            <span className="text-sm text-ink-muted">Model</span>
            <span className="font-mono text-lg text-violet truncate" title={status?.model}>{status?.model ?? '—'}</span>
            <span className="text-xs font-mono text-ink-muted">
              {plural(status?.connected_clients ?? 0, 'client')} connected
            </span>
          </div>
        </div>
      </div>
    </div>
  )
}
