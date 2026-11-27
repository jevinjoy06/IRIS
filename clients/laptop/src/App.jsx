import { useCallback, useEffect, useRef, useState } from 'react'
import Ambient from './components/Ambient'
import PairingNotice from './components/PairingNotice'
import CommandCenter from './components/CommandCenter'
import Palette from './components/Palette'
import { composeFromFile } from './lib/attach'
import { actions, deriveOrbState, getState, useStore } from './lib/store'
import { isElectron } from './lib/config'
import { keyToChunk } from './lib/keybuffer'
import CaptureIndicator from './components/CaptureIndicator'
import PocketView from './views/PocketView'
import { isPocketLayout, POCKET_MAX_WIDTH } from './lib/pocket'

const EDITABLE = /^(INPUT|TEXTAREA|SELECT)$/

const hasFiles = (e) => Array.from(e.dataTransfer?.types || []).includes('Files')

// Pocket mode (P07b): a narrow browser/PWA window gets the phone layout; the Electron app never does.
function usePocket() {
  const q = typeof window !== 'undefined' && window.matchMedia ? `(max-width: ${POCKET_MAX_WIDTH}px)` : ''
  const [pocket, setPocket] = useState(() => isPocketLayout({ width: typeof window !== 'undefined' ? window.innerWidth : 0, electron: isElectron }))
  useEffect(() => {
    if (!q) return undefined
    const mq = window.matchMedia(q)
    const on = () => setPocket(isPocketLayout({ width: window.innerWidth, electron: isElectron }))
    on()
    mq.addEventListener('change', on)
    return () => mq.removeEventListener('change', on)
  }, [q])
  return pocket
}

export default function App() {
  const mode = useStore((s) => s.mode)
  const pocket = usePocket()
  const [input, setInput] = useState({ open: false, seed: { id: 0, text: '' } })

  // Each call appends a chunk (the id keeps repeats distinct); InputBar accumulates them.
  const inputOpenRef = useRef(false) // sync mirror of input.open, for keys arriving before re-render
  const openWith = useCallback((text = '') => {
    inputOpenRef.current = true
    setInput((p) => ({ open: true, seed: { id: p.seed.id + 1, text } }))
  }, [])
  const close = useCallback(() => {
    inputOpenRef.current = false
    setInput((p) => ({ open: false, seed: { id: p.seed.id, text: '' } }))
  }, [])
  const inputApi = { ...input, openWith, close }
  const [dragging, setDragging] = useState(false)

  // Drop a file anywhere: it becomes text in the message box (see lib/attach.js for the hub TODO).
  useEffect(() => {
    let depth = 0
    const over = (e) => hasFiles(e) && e.preventDefault()
    const enter = (e) => { if (hasFiles(e)) { depth += 1; setDragging(true) } }
    const leave = (e) => { if (hasFiles(e) && --depth <= 0) { depth = 0; setDragging(false) } }
    const drop = async (e) => {
      if (!hasFiles(e)) return
      e.preventDefault()
      depth = 0
      setDragging(false)
      const f = e.dataTransfer.files[0]
      if (f) openWith((await composeFromFile(f)).text)
    }
    window.addEventListener('dragover', over)
    window.addEventListener('dragenter', enter)
    window.addEventListener('dragleave', leave)
    window.addEventListener('drop', drop)
    return () => {
      window.removeEventListener('dragover', over)
      window.removeEventListener('dragenter', enter)
      window.removeEventListener('dragleave', leave)
      window.removeEventListener('drop', drop)
    }
  }, [openWith])

  useEffect(() => {
    actions.connect()
    // Electron: ask the main process which mode it restored, then follow its hotkey.
    if (isElectron) {
      window.irisWindow.getMode().then((m) => m && getState().prefs.startIn === 'last' && m !== getState().mode && actions.setMode(m))
      return window.irisWindow.onToggleMode(() => actions.toggleMode())
    }
  }, [])

  // Keep the Electron window in sync with the persisted mode on first paint.
  useEffect(() => {
    if (isElectron) window.irisWindow.setMode(mode)
  }, [mode])

  // "Edit and resend" from a thread message: put its text in the message box.
  useEffect(() => {
    const on = (e) => openWith(String(e.detail?.text ?? ''))
    window.addEventListener('iris:compose', on)
    return () => window.removeEventListener('iris:compose', on)
  }, [openWith])

  useEffect(() => {
    const onKey = (e) => {
      const el = document.activeElement
      const typing = el && (EDITABLE.test(el.tagName) || el.isContentEditable)

      // Command palette: works everywhere, including inside text fields.
      if ((e.ctrlKey || e.metaKey) && !e.altKey && e.key.toLowerCase() === 'k') {
        e.preventDefault()
        if (getState().paletteOpen) actions.closePalette()
        else actions.openPalette()
        return
      }
      if (getState().paletteOpen) return // the palette owns the keyboard while it is open

      // Mode switch (in-window; Electron also registers a global shortcut).
      if (e.ctrlKey && !e.shiftKey && e.code === 'Space') { // Ctrl+Shift+Space is the quick-capture hotkey
        e.preventDefault()
        actions.toggleMode()
        return
      }

      if (e.key === 'Escape' && !typing) {
        const s = getState()
        const busy = ['thinking', 'acting', 'speaking'].includes(deriveOrbState(s)) || s.tasks.some((t) => t.status === 'running')
        if (busy) {
          e.preventDefault()
          actions.interrupt()
        }
        return
      }

      const chunk = keyToChunk(e, el, inputOpenRef.current)
      if (chunk) {
        e.preventDefault()
        openWith(chunk.text)
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [openWith])

  return (
    <>
      <PairingNotice />
      <Palette />
      <CaptureIndicator />
      {dragging && (
        <div className="pointer-events-none fixed inset-3 z-50 grid place-items-center rounded-card border border-dashed border-st-idle/60 bg-ink-0/70" role="status">
          <p className="text-lead text-tx">Drop to add it to your message</p>
        </div>
      )}
      {pocket ? <PocketView /> : mode === 'command' ? <CommandCenter input={inputApi} /> : <Ambient input={inputApi} />}
    </>
  )
}
