import { useStore } from '../lib/store'
import { fmtIdle } from '../lib/util'
import { ViewHeader, Empty, Chip } from './parts'

export default function DevicesView() {
  const devices = useStore((s) => s.devices)
  return (
    <div className="h-full overflow-y-auto pb-10">
      <ViewHeader title="Devices" note="Every machine IRIS can see, with what is in front of the user right now." />
      {devices.length === 0 ? (
        <Empty title="No devices connected" body="Devices appear here when a client or device agent registers with the hub." />
      ) : (
        <ul className="max-w-col px-8">
          {devices.map((d) => {
            const ctx = d.context
            const active = ctx && ctx.idle_s != null && ctx.idle_s < 60
            return (
              <li key={d.device_id} className="grid grid-cols-[minmax(0,220px)_1fr_auto] items-start gap-x-8 border-t border-[var(--line)] py-5 max-md:grid-cols-[minmax(0,1fr)_auto] max-md:gap-x-4">
                <div className="min-w-0">
                  <div className="flex items-center gap-2">
                    <span className={`h-1.5 w-1.5 shrink-0 rounded-full ${active ? 'bg-st-ok' : 'bg-tx-3'}`} />
                    <p className="truncate text-lead text-tx">{d.device_name || d.device_id}</p>
                    <span data-testid="presence" data-live="true" className="text-small text-st-ok">connected</span>
                  </div>
                  <p className="mt-1 truncate font-mono text-micro text-tx-3">{d.device_id}</p>
                  <div className="mt-2">{d.can_execute ? <Chip tone="ok">can run commands</Chip> : <Chip>view only</Chip>}</div>
                </div>
                <div className="min-w-0 max-md:col-span-2 max-md:mt-3 max-md:rounded-card max-md:bg-ink-1/60 max-md:px-3 max-md:py-2.5">
                  {ctx ? (
                    <>
                      <p className="truncate text-lead text-tx">{ctx.window || 'No active window'}</p>
                      <p className="mt-1 truncate font-mono text-small text-tx-3">{ctx.process || '—'}</p>
                    </>
                  ) : (
                    <p className="text-body text-tx-3">No context reported</p>
                  )}
                </div>
                <p className="tnum shrink-0 whitespace-nowrap pt-1 font-mono text-small text-tx-3 max-md:col-start-2 max-md:row-start-1">{ctx ? fmtIdle(ctx.idle_s) : ''}</p>
              </li>
            )
          })}
        </ul>
      )}
    </div>
  )
}
