// NF-17 earcons for the GUI path: the same five procedurally synthesised cues as voice/earcons.py (no audio files).
// `earconSamples(name)` is pure (tests); `createPlayer()` plays through WebAudio; `earconForChange(prev, next)`
// maps a store transition to a cue; `installEarcons` subscribes the two and respects the `earcons` preference.

export const SAMPLE_RATE = 24000
export const NAMES = ['wake', 'end', 'working', 'done', 'error']

// name -> [[freq_hz, seconds], ...]  (kept identical to voice/earcons.py)
const NOTES = {
  wake: [[660, 0.07], [880, 0.09]],
  end: [[880, 0.06], [660, 0.08]],
  working: [[520, 0.05], [520, 0.05]],
  done: [[660, 0.06], [880, 0.06], [1100, 0.1]],
  error: [[330, 0.12], [247, 0.18]],
}
const GAIN = 0.25

export function earconSamples(name, rate = SAMPLE_RATE) {
  const notes = NOTES[name]
  if (!notes) throw new Error(`unknown earcon "${name}"`)
  const parts = notes.map(([freq, secs]) => {
    const n = Math.floor(rate * secs)
    const buf = new Float32Array(n)
    for (let i = 0; i < n; i++) {
      const t = i / rate
      const env = Math.max(0, Math.min(1, Math.min(t / 0.005, (secs - t) / 0.02)))
      buf[i] = Math.sin(2 * Math.PI * freq * t) * env * GAIN
    }
    return buf
  })
  const out = new Float32Array(parts.reduce((a, p) => a + p.length, 0))
  let at = 0
  for (const p of parts) {
    out.set(p, at)
    at += p.length
  }
  return out
}

// Which cue (if any) a state change deserves. Rising edges only, so a cue never repeats while a flag stays set.
export function earconForChange(prev, next) {
  if (!prev || !next) return null
  if (next.hubState === 'listening' && prev.hubState !== 'listening') return 'wake'
  if (prev.hubState === 'listening' && next.hubState !== 'listening') return 'end'
  if (next.replyError && !prev.replyError) return 'error'
  if (next.working && !prev.working) return 'working'
  if (prev.streaming && !next.streaming && !next.replyError) return 'done'
  return null
}

export function createPlayer(AudioCtx = typeof window !== 'undefined' ? window.AudioContext || window.webkitAudioContext : null) {
  let ctx = null
  return function play(name) {
    if (!AudioCtx) return false
    try {
      ctx = ctx || new AudioCtx()
      if (ctx.state === 'suspended') ctx.resume?.()
      const data = earconSamples(name, ctx.sampleRate || SAMPLE_RATE)
      const buffer = ctx.createBuffer(1, data.length, ctx.sampleRate || SAMPLE_RATE)
      buffer.copyToChannel(data, 0)
      const src = ctx.createBufferSource()
      src.buffer = buffer
      src.connect(ctx.destination)
      src.start()
      return true
    } catch (err) {
      console.warn('[earcon] not played', err)
      return false
    }
  }
}

// Returns an unsubscribe function. `play` defaults to WebAudio; tests inject a recorder.
export function installEarcons({ subscribe, getState, play = createPlayer() }) {
  let prev = getState()
  return subscribe(() => {
    const next = getState()
    const cue = next.prefs?.earcons === false ? null : earconForChange(prev, next)
    prev = next
    if (cue) play(cue)
  })
}
