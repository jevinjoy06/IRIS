import { createRef, useEffect, useMemo, useRef, useState } from 'react'
import LiveTile from '../components/LiveTile'
import { ViewHeader, Loading, ErrorNote, Empty, Chip, BTN, FIELD } from './parts'
import { layoutFor, MAX_TILES, playable } from '../lib/live'
import { loadCatalog, liveCommand, wallDispatch, useLive } from '../lib/liveStore'

// Live view: public live streams played INSIDE IRIS (no browser chrome, no address bar). View only: IRIS never records,
// captures or analyses a stream, and it stops completely when this view is closed. See docs/LIVE-VIEW.md.
const P = {
  play: 'M5 3.5l8 4.5-8 4.5z', pause: 'M5 3.5v9M11 3.5v9', mute: 'M3 6.5h2.5L9 3.5v9L5.5 9.5H3zM11.5 6l3 4M14.5 6l-3 4',
  sound: 'M3 6.5h2.5L9 3.5v9L5.5 9.5H3zM11.5 5.5a3.5 3.5 0 010 5', full: 'M9.5 2.5h4v4M6.5 13.5h-4v-4M13.5 2.5L9 7M2.5 13.5L7 9',
  next: 'M4 3.5l6 4.5-6 4.5zM12 3.5v9', prev: 'M12 3.5L6 8l6 4.5zM4 3.5v9', x: 'M4 4l8 8M12 4l-8 8',
}
function Glyph({ d, size = 16 }) {
  return <svg width={size} height={size} viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d={d} /></svg>
}
function CtlButton({ label, d, onClick, disabled, pressed }) {
  return (
    <button type="button" aria-label={label} title={label} aria-pressed={pressed} disabled={disabled} onClick={onClick}
      className="press hov grid h-8 w-8 place-items-center rounded-ctl text-tx-2 hover:text-tx disabled:opacity-40">
      <Glyph d={d} />
    </button>
  )
}

export function TileControls({ entry, wall, tileRef, onRemove, compact = false }) {
  const muted = !!wall.muted[entry.id]
  const paused = !!wall.paused[entry.id]
  const can = entry.kind !== 'embed'
  return (
    <div className="flex items-center gap-0.5" role="group" aria-label={`Controls for ${entry.name}`}>
      <CtlButton label={paused ? 'Play' : 'Pause'} d={paused ? P.play : P.pause} disabled={!can} onClick={() => wallDispatch({ type: 'toggle', what: 'pause', id: entry.id })} />
      <CtlButton label={muted ? 'Unmute' : 'Mute'} d={muted ? P.mute : P.sound} disabled={!can} onClick={() => wallDispatch({ type: 'toggle', what: 'mute', id: entry.id })} />
      <CtlButton label="Full screen" d={P.full} onClick={() => tileRef.current?.fullscreen()} />
      {!compact && <CtlButton label="Previous camera" d={P.prev} onClick={() => liveCommand({ action: 'prev' })} />}
      {!compact && <CtlButton label="Next camera" d={P.next} onClick={() => liveCommand({ action: 'next' })} />}
      <CtlButton label="Close" d={P.x} onClick={onRemove} />
    </div>
  )
}

function Wall({ wall }) {
  const refs = useRef({})
  const { cols, rows } = layoutFor(wall.tiles.length)
  if (!wall.tiles.length) return null
  return (
    <div className="grid min-h-0 flex-1 gap-2" style={{ gridTemplateColumns: `repeat(${cols}, minmax(0, 1fr))`, gridTemplateRows: `repeat(${rows}, minmax(0, 1fr))` }} data-testid="live-wall">
      {wall.tiles.map((entry) => {
        refs.current[entry.id] = refs.current[entry.id] || createRef()
        return (
          <section key={entry.id} className="flex min-h-0 flex-col overflow-hidden rounded-ctl border border-[var(--line)] bg-ink-1">
            <div className="min-h-0 flex-1"><LiveTile ref={refs.current[entry.id]} entry={entry} muted={wall.muted[entry.id]} paused={wall.paused[entry.id]} /></div>
            <div className="flex items-center gap-2 border-t border-[var(--line)] px-2 py-1">
              <p className="min-w-0 flex-1 truncate text-small text-tx-2">{entry.name} <span className="text-tx-3">· {entry.place}</span></p>
              <TileControls entry={entry} wall={wall} tileRef={refs.current[entry.id]} onRemove={() => wallDispatch({ type: 'remove', id: entry.id })} />
            </div>
          </section>
        )
      })}
    </div>
  )
}

export default function LiveView() {
  const wall = useLive((s) => s.wall)
  const catalog = useLive((s) => s.catalog)
  const loaded = useLive((s) => s.loaded)
  const error = useLive((s) => s.error)
  const [q, setQ] = useState('')
  useEffect(() => { if (!loaded) loadCatalog() }, [loaded])
  // Leaving this view unmounts every tile, which stops every stream. Nothing plays in the background.
  const shown = useMemo(() => {
    const w = q.trim().toLowerCase().split(/\s+/).filter(Boolean)
    return catalog.filter((e) => playable(e) && w.every((t) => `${e.name} ${e.place} ${e.region} ${e.tags.join(' ')}`.toLowerCase().includes(t)))
  }, [catalog, q])
  const full = wall.tiles.length >= MAX_TILES
  return (
    <div className="flex h-full min-h-0 flex-col pb-4">
      <ViewHeader title="Live" note="Public live streams, shown inside IRIS. View only: IRIS never records them and cannot see what is on them." wide />
      <div className="flex min-h-0 flex-1 flex-col gap-4 px-8 md:flex-row">
        <aside className="flex w-full shrink-0 flex-col max-md:max-h-[45%] md:w-[260px]" aria-label="Stream list">
          <input className={FIELD} placeholder="Search places, names, topics" value={q} onChange={(e) => setQ(e.target.value)} aria-label="Search streams" />
          <div className="mt-2 min-h-0 flex-1 overflow-y-auto">
            {!loaded ? <Loading flush /> : error ? <ErrorNote>{error}</ErrorNote> : shown.length === 0 ? <Empty flush title="No match" body="Try a city or a topic like aquarium or space." /> : (
              <ul className="space-y-1">
                {shown.map((e) => {
                  const on = wall.tiles.some((t) => t.id === e.id)
                  return (
                    <li key={e.id} className="rounded-ctl border border-[var(--line)] p-2" data-testid="live-entry">
                      <p className="truncate text-body text-tx">{e.name}</p>
                      <p className="truncate text-small text-tx-3">{e.place}</p>
                      <div className="mt-1.5 flex items-center gap-1.5">
                        <button className={BTN} onClick={() => liveCommand({ action: 'open', entry: e })}>Watch</button>
                        <button className={BTN} disabled={on || full} onClick={() => liveCommand({ action: 'add', entry: e })} title={full ? 'The wall is full (4)' : 'Add to the wall'}>Add to wall</button>
                        {on && <Chip>playing</Chip>}
                      </div>
                    </li>
                  )
                })}
              </ul>
            )}
          </div>
        </aside>
        <div className="flex min-h-0 min-w-0 flex-1 flex-col">
          {wall.tiles.length === 0 ? (
            <Empty flush title="Nothing playing" body={'Pick a stream, or say "show me Times Square". Nothing plays until you ask.'} />
          ) : (
            <>
              <Wall wall={wall} />
              <div className="mt-2 flex justify-end"><button className={BTN} onClick={() => liveCommand({ action: 'close' })}>Close live view</button></div>
            </>
          )}
        </div>
      </div>
    </div>
  )
}
