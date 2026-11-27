import { useState } from 'react'
import Icon from './Icon'
import { actions, deriveOrbState, useStore } from '../lib/store'
import { isElectron } from '../lib/config'
import StatusStrip from './StatusStrip'

function IconButton({ label, onClick, active, children, hint }) {
  return (
    <button
      onClick={onClick}
      title={hint ? `${label} (${hint})` : label}
      aria-label={label}
      aria-pressed={active}
      className={`press no-drag grid h-8 w-8 place-items-center rounded-ctl hov ${active ? 'text-tx' : 'text-tx-3 hover:text-tx'}`}
    >
      {children}
    </button>
  )
}

// Frameless window chrome. The strip is the drag handle; controls opt out.
export default function WindowBar({ onMenu, menuOpen = false }) {
  const connected = useStore((s) => s.connected)
  const quiet = useStore((s) => s.quiet)
  const mode = useStore((s) => s.mode)
  const [pinned, setPinned] = useState(false)
  const busy = useStore((s) => ['thinking', 'acting', 'speaking'].includes(deriveOrbState(s)) || s.tasks.some((t) => t.status === 'running'))

  return (
    <header className="drag relative flex h-11 shrink-0 items-center gap-2 px-3 select-none">
      {onMenu && (
        <button
          onClick={onMenu}
          aria-label="Menu"
          aria-expanded={menuOpen}
          aria-controls="cc-nav"
          className="nav-menu-btn press no-drag grid h-9 w-9 shrink-0 place-items-center rounded-ctl text-tx-2 hov"
        >
          <Icon name="menu" size={16} />
        </button>
      )}
      <button
        onClick={() => !connected && actions.reconnect()}
        disabled={connected}
        title={connected ? 'Connected to hub' : 'This device can’t reach the hub. Click to retry'}
        className="no-drag press flex items-center gap-2 rounded-ctl px-2 py-1 disabled:cursor-default"
      >
        <span className={`h-1.5 w-1.5 rounded-full ${connected ? 'bg-st-ok' : 'bg-st-acting sheen'}`} />
        <span className="text-small font-medium tracking-[0.18em] text-tx-2">IRIS</span>
        {!connected && mode !== 'ambient' && <span className="whitespace-nowrap text-micro text-tx-3">hub unreachable</span>}
      </button>
      <StatusStrip compact={mode === 'ambient'} />
      <div className="ml-auto flex items-center">
        {busy && (
          <button onClick={() => actions.interrupt()} title="Stop what IRIS is doing (Esc)" aria-label="Stop" className="press no-drag mr-1 flex h-8 items-center gap-1.5 rounded-ctl border border-st-fail/40 px-2.5 text-small text-st-fail hover:bg-st-fail/10">
            <span className="h-2 w-2 rounded-[2px] bg-st-fail" aria-hidden="true" />
            Stop
          </button>
        )}
        <IconButton label="Search and commands" hint="Ctrl+K" onClick={() => actions.openPalette()}>
          <Icon name="search" size={15} />
        </IconButton>
        <IconButton label={quiet ? 'Quiet mode on' : 'Quiet mode'} active={quiet} onClick={() => actions.setQuiet(!quiet)}>
          <Icon name="moon" size={15} />
        </IconButton>
        {isElectron && mode === 'ambient' && (
          <IconButton
            label="Keep on top"
            active={pinned}
            onClick={async () => setPinned(Boolean(await window.irisWindow.togglePin()))}
          >
            <Icon name="pin" size={15} />
          </IconButton>
        )}
        <IconButton
          label={mode === 'ambient' ? 'Command Center' : 'Ambient'}
          hint="Ctrl+Space"
          onClick={() => actions.toggleMode()}
        >
          <Icon name={mode === 'ambient' ? 'expand' : 'collapse'} size={15} />
        </IconButton>
        {isElectron && (
          <>
            <IconButton label="Minimize" onClick={() => window.irisWindow.minimize()}>
              <Icon name="min" size={15} />
            </IconButton>
            <IconButton label="Close" onClick={() => window.irisWindow.close()}>
              <Icon name="x" size={15} />
            </IconButton>
          </>
        )}
      </div>
    </header>
  )
}
