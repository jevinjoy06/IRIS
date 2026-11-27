import { useEffect, useState } from 'react'

// NF-09: shown while an alarm rings. The Electron main process owns the timer and re-sends the ring every
// 30 s until dismissed; this card loops a soft tone for as long as it is mounted and offers Snooze / I'm up.
function useTone(active) {
  useEffect(() => {
    if (!active || typeof window === 'undefined' || !window.AudioContext) return
    const ac = new window.AudioContext()
    const beep = () => {
      const o = ac.createOscillator()
      const g = ac.createGain()
      o.frequency.value = 880
      g.gain.setValueAtTime(0.0001, ac.currentTime)
      g.gain.exponentialRampToValueAtTime(0.2, ac.currentTime + 0.05)
      g.gain.exponentialRampToValueAtTime(0.0001, ac.currentTime + 0.5)
      o.connect(g).connect(ac.destination)
      o.start()
      o.stop(ac.currentTime + 0.55)
    }
    beep()
    const t = setInterval(beep, 1200)
    return () => {
      clearInterval(t)
      ac.close().catch(() => {})
    }
  }, [active])
}

export default function AlarmCard() {
  const [ringing, setRinging] = useState([])
  const [error, setError] = useState(null)
  useEffect(() => {
    const off = window.irisAlarms?.onRing?.((a) => setRinging((r) => (r.some((x) => x.id === a.id) ? r : [...r, a])))
    return () => off?.()
  }, [])
  useTone(ringing.length > 0)
  if (ringing.length === 0) return null

  const act = async (a, action) => {
    const res = await window.irisAlarms?.action(a.id, action, 9)
    if (res && res.ok === false) return setError(res.error || 'That did not work')
    setError(null)
    setRinging((r) => r.filter((x) => x.id !== a.id))
  }
  return (
    <div className="flex flex-col gap-2">
      {ringing.map((a) => (
        <section key={a.id} role="alertdialog" aria-label={`Alarm: ${a.label}`} className="rise w-full rounded-card border border-[var(--line-strong)] bg-ink-1/90 px-4 py-3">
          <p className="text-body font-medium text-tx">{a.label || 'Alarm'}</p>
          <div className="mt-2.5 flex gap-2.5">
            <button autoFocus onClick={() => act(a, 'dismiss')} className="press rounded-full border border-[var(--line-strong)] px-3 py-1 text-small text-tx hover:border-wash/30">
              I'm up
            </button>
            <button onClick={() => act(a, 'snooze')} className="press rounded-full border border-[var(--line)] px-3 py-1 text-small text-tx-2 hover:text-tx">
              Snooze 9 min
            </button>
          </div>
          {error && <p className="mt-2 text-micro text-tx-3">{error}</p>}
        </section>
      ))}
    </div>
  )
}
