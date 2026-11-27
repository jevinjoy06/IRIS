import { useRef } from 'react'
import LiveTile from './LiveTile'
import { TileControls } from '../views/LiveView'
import { liveCommand, useLive } from '../lib/liveStore'

// Docked mini player for Ambient mode: shows the focused tile while you talk to IRIS. It is rendered by Ambient only,
// so leaving Ambient or closing it unmounts the tile and stops the stream (nothing runs in the background).
export default function LiveMini() {
  const wall = useLive((s) => s.wall)
  const ref = useRef(null)
  const entry = wall.tiles[wall.focus] || wall.tiles[0]
  if (!entry) return null
  return (
    <div className="mx-auto mb-2 w-full max-w-[420px] overflow-hidden rounded-ctl border border-[var(--line)] bg-ink-1" data-testid="live-mini">
      <div className="aspect-video w-full">
        <LiveTile ref={ref} entry={entry} muted={wall.muted[entry.id]} paused={wall.paused[entry.id]} />
      </div>
      <div className="flex items-center gap-2 px-2 py-1">
        <p className="min-w-0 flex-1 truncate text-small text-tx-2">{entry.name}</p>
        <TileControls entry={entry} wall={wall} tileRef={ref} compact onRemove={() => liveCommand({ action: 'close' })} />
      </div>
    </div>
  )
}
