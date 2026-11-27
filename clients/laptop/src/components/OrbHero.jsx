import { useRef, useEffect, useMemo } from 'react'
import { orbPresentation } from '../lib/orb'

// Holographic data-globe on canvas: Fibonacci-sphere points joined to their
// nearest neighbours, rotated in 3D with perspective.
//
// The orb is the product's face (r7 section 4): hue says who must act, motion says what IRIS is doing. Hue, spin and
// the presentation flags come from lib/orb.js; the per-state effect weights below ease toward their target so a state
// change reads as the same creature changing mood. Dark theme blends additively; light theme draws the dark variant
// of the hue on a soft tinted halo (no dark disc). 30 fps at rest, 60 while listening/speaking, paused when hidden.
//   idle       slow breathe (stops at rest), blue
//   listening  mint, ripples; grows 6 % the moment it hears you
//   thinking   ice, a bright comet orbiting the equator
//   acting     ice, spinning spokes and flickering sparks (hands busy)
//   speaking   blue, scale follows a calibrated speech envelope
//   attention  amber, almost still, slow double-beat ring
//   failed     red for two seconds
const STATES = {
  idle:         { breath: 0.02, breathHz: 0.278, ripple: 0, orbit: 0, spokes: 0.25, spark: 0.5, beat: 0, glow: 0.55 },
  listening:    { breath: 0.02, breathHz: 0.55, ripple: 1, orbit: 0, spokes: 0.15, spark: 0.3, beat: 0, glow: 0.8 },
  thinking:     { breath: 0.01, breathHz: 0.4, ripple: 0, orbit: 1, spokes: 0.4, spark: 0.6, beat: 0, glow: 0.8 },
  acting:       { breath: 0.01, breathHz: 0.5, ripple: 0, orbit: 0.35, spokes: 1, spark: 1, beat: 0, glow: 0.85 },
  speaking:     { breath: 0, breathHz: 0.4, ripple: 0, orbit: 0, spokes: 0.3, spark: 0.7, beat: 0, glow: 1 },
  attention:    { breath: 0.015, breathHz: 0.3, ripple: 0, orbit: 0, spokes: 0.1, spark: 0.2, beat: 1, glow: 0.9 },
  disconnected: { breath: 0, breathHz: 0.1, ripple: 0, orbit: 0, spokes: 0, spark: 0, beat: 0, glow: 0.15 },
  failed:       { breath: 0, breathHz: 0.1, ripple: 0, orbit: 0, spokes: 0, spark: 0, beat: 0, glow: 0.7 },
}
const NUMERIC = ['breath', 'breathHz', 'ripple', 'orbit', 'spokes', 'spark', 'beat', 'glow']

const POINT_COUNT = 190
const SPARK_COUNT = 26
const NEIGHBOR_DIST = 0.26
const CAMERA_D = 2.3
const TILT = 0.35

function fibonacciSphere(n) {
  const pts = []
  const golden = Math.PI * (3 - Math.sqrt(5))
  for (let i = 0; i < n; i++) {
    const y = 1 - (i / (n - 1)) * 2
    const r = Math.sqrt(Math.max(0, 1 - y * y))
    const theta = golden * i
    pts.push([Math.cos(theta) * r, y, Math.sin(theta) * r])
  }
  return pts
}

function mulberry32(seed) {
  let a = seed
  return () => {
    a |= 0
    a = (a + 0x6d2b79f5) | 0
    let t = Math.imul(a ^ (a >>> 15), 1 | a)
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296
  }
}

function buildGeometry() {
  const sphere = fibonacciSphere(POINT_COUNT)
  const seen = new Set()
  const edges = []
  for (let i = 0; i < sphere.length; i++) {
    const dists = []
    for (let j = 0; j < sphere.length; j++) {
      if (i === j) continue
      const d = Math.hypot(sphere[i][0] - sphere[j][0], sphere[i][1] - sphere[j][1], sphere[i][2] - sphere[j][2])
      if (d < NEIGHBOR_DIST) dists.push([d, j])
    }
    dists.sort((a, b) => a[0] - b[0])
    for (const [, j] of dists.slice(0, 2)) {
      const key = i < j ? `${i}-${j}` : `${j}-${i}`
      if (seen.has(key)) continue
      seen.add(key)
      edges.push({ a: i, b: j })
    }
  }
  const rand = mulberry32(99)
  const sparks = []
  for (let i = 0; i < SPARK_COUNT; i++) {
    const base = sphere[Math.floor(rand() * sphere.length)]
    const len = 1 + rand() * 0.35
    sparks.push({ from: base, to: [base[0] * len, base[1] * len, base[2] * len], phase: rand() * 6.28 })
  }
  return { sphere, edges, sparks }
}

const rotateY = ([x, y, z], a) => {
  const c = Math.cos(a), s = Math.sin(a)
  return [x * c + z * s, y, -x * s + z * c]
}
const rotateX = ([x, y, z], a) => {
  const c = Math.cos(a), s = Math.sin(a)
  return [x, y * c - z * s, y * s + z * c]
}

// Synthetic speech envelope calibrated against real Kokoro "af_heart" audio:
// syllable peaks at 5.3-5.5 Hz, with a phrase-level pause gate (a gate, not a
// second multiplied power curve, which would crush the product toward zero).
function speechEnvelope(t) {
  const a = Math.sin(t * 2 * Math.PI * 5.4) * 0.5 + 0.5
  const b = Math.sin(t * 2 * Math.PI * 7.1 + 1.3) * 0.5 + 0.5
  const c = Math.sin(t * 2 * Math.PI * 3.8 + 2.1) * 0.5 + 0.5
  const syllable = Math.pow(a * 0.5 + b * 0.3 + c * 0.2, 1.6)
  const phraseRaw = Math.sin(t * 2 * Math.PI * 0.45 + 0.5) * 0.5 + 0.5
  return syllable * (phraseRaw < 0.25 ? phraseRaw / 0.25 : 1)
}


const lerp = (a, b, k) => a + (b - a) * k

export default function OrbHero({ orbState, size = 200, night = false, rest = false }) {
  const canvasRef = useRef(null)
  const geometry = useMemo(buildGeometry, [])
  const liveRef = useRef({ orbState, night, rest })
  liveRef.current = { orbState, night, rest }

  useEffect(() => {
    const canvas = canvasRef.current
    const ctx = canvas.getContext('2d')
    const dpr = Math.min(window.devicePixelRatio || 1, 2)
    const pad = 1.5 // canvas is larger than the orb so ripples and halo are not clipped
    const full = size * pad
    canvas.width = full * dpr
    canvas.height = full * dpr
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0)

    const mq = window.matchMedia?.('(prefers-reduced-motion: reduce)')
    const root = document.documentElement
    const cx = full / 2, cy = full / 2
    const R = size * 0.34
    const first = orbPresentation(liveRef.current.orbState, { light: root.dataset.theme === 'light' })
    const cur = { ...STATES.idle, rgb: [...first.rgb], spin: 0, grow: 0 }
    let angle = 0
    let last = performance.now()
    let lastDraw = 0
    let frames = 0
    let raf = 0

    const project = ([x, y, z]) => {
      const sc = CAMERA_D / (CAMERA_D - z)
      return [cx + x * R * sc, cy + y * R * sc, z]
    }

    const draw = (now) => {
      raf = requestAnimationFrame(draw)
      const live = liveRef.current
      const reduced = Boolean(mq?.matches)
      const light = root.dataset.theme === 'light'
      const pres = orbPresentation(live.orbState, { night: live.night, rest: live.rest, reduced, light })
      if (now - lastDraw < 1000 / pres.fps - 2) return // 30 fps at rest, 60 while listening or speaking
      lastDraw = now
      const dt = Math.min(0.05, (now - last) / 1000)
      last = now
      const t = now / 1000
      const tgt = STATES[pres.state] ?? STATES.idle
      // Hue crossfade ~200 ms; "it heard me" is near-instant (the latency that matters most).
      const k = 1 - Math.exp(-dt * (reduced ? 15 : pres.state === 'listening' ? 18 : 4.5))
      let delta = 0
      for (const key of NUMERIC) { delta += Math.abs(cur[key] - tgt[key]); cur[key] = lerp(cur[key], tgt[key], k) }
      for (let i = 0; i < 3; i++) { delta += Math.abs(cur.rgb[i] - pres.rgb[i]) / 50; cur.rgb[i] = lerp(cur.rgb[i], pres.rgb[i], k) }
      const spinTarget = pres.spinS > 0 ? (Math.PI * 2) / pres.spinS : 0
      cur.spin = lerp(cur.spin, spinTarget, 1 - Math.exp(-dt * 2))
      cur.grow = lerp(cur.grow, pres.grow, 1 - Math.exp(-dt * 24))
      // Reduced motion: once the hue has settled, nothing moves, so stop painting.
      if (reduced && frames > 2 && delta < 0.01 && Math.abs(cur.grow - pres.grow) < 0.001) return
      frames = Math.min(frames + 1, 1000)
      angle += dt * cur.spin

      const still = pres.still
      let scale = 1 + cur.grow
      if (pres.breathe) scale += Math.sin(t * Math.PI * 2 * cur.breathHz) * cur.breath
      if (pres.state === 'speaking' && pres.level) scale += speechEnvelope(t) * 0.2
      else if (pres.state === 'listening' && pres.level) scale += (speechEnvelope(t * 0.7) - 0.3) * 0.04
      if (cur.beat > 0.02 && !still) {
        // lub-dub every ~1.8s
        const p = (t % 1.8) / 1.8
        const beat = Math.exp(-Math.pow((p - 0.08) * 14, 2)) + 0.6 * Math.exp(-Math.pow((p - 0.27) * 14, 2))
        scale += beat * 0.045 * cur.beat
      }

      const [r0, g0, b0] = cur.rgb.map(Math.round)
      // The core is the hue's brighter self: lifted toward white in dark, the plain hue in light.
      const [cr, cg, cb] = light ? [r0, g0, b0] : cur.rgb.map((v) => Math.round(v + (255 - v) * 0.55))
      const rr = R * scale

      ctx.clearRect(0, 0, full, full)

      // dark: additive light on ink. light: ordinary blending of the dark hue variant on a tinted halo.
      ctx.globalCompositeOperation = light ? 'source-over' : 'lighter'
      const halo = ctx.createRadialGradient(cx, cy, rr * 0.2, cx, cy, rr * 1.9)
      halo.addColorStop(0, `rgba(${r0},${g0},${b0},${(light ? 0.14 : 0.16) * cur.glow})`)
      halo.addColorStop(1, `rgba(${r0},${g0},${b0},0)`)
      ctx.fillStyle = halo
      ctx.fillRect(0, 0, full, full)

      if (cur.ripple > 0.02 && !still) {
        for (let i = 0; i < 3; i++) {
          const p = ((t * 0.45 + i / 3) % 1)
          ctx.strokeStyle = `rgba(${r0},${g0},${b0},${(1 - p) * 0.28 * cur.ripple})`
          ctx.lineWidth = 1
          ctx.beginPath()
          ctx.arc(cx, cy, rr * (1.05 + p * 0.75), 0, Math.PI * 2)
          ctx.stroke()
        }
      }
      if (cur.beat > 0.02 && !still) {
        const p = (t % 1.8) / 1.8
        ctx.strokeStyle = `rgba(${r0},${g0},${b0},${Math.max(0, 1 - p * 1.4) * 0.5 * cur.beat})`
        ctx.lineWidth = 1.2
        ctx.beginPath()
        ctx.arc(cx, cy, rr * (1.08 + p * 0.5), 0, Math.PI * 2)
        ctx.stroke()
      }
      if (pres.rim > 0) {
        // Reduced motion: listening and speaking read through a heavier rim, not movement.
        ctx.strokeStyle = `rgba(${r0},${g0},${b0},0.9)`
        ctx.lineWidth = pres.rim
        ctx.beginPath()
        ctx.arc(cx, cy, rr * 1.0, 0, Math.PI * 2)
        ctx.stroke()
      }

      const rotated = geometry.sphere.map((p) => rotateX(rotateY(p, angle), TILT))
      const projected = rotated.map(([x, y, z]) => {
        const sc = CAMERA_D / (CAMERA_D - z)
        return [cx + x * rr * sc, cy + y * rr * sc, z]
      })

      ctx.lineWidth = 0.6
      const edgeBoost = light ? 1.5 : 1
      for (const e of geometry.edges) {
        const pa = projected[e.a], pb = projected[e.b]
        const depth = (rotated[e.a][2] + rotated[e.b][2]) / 2
        ctx.strokeStyle = `rgba(${r0},${g0},${b0},${Math.min(1, (0.08 + Math.max(0, (depth + 1) / 2) * 0.35) * edgeBoost)})`
        ctx.beginPath()
        ctx.moveTo(pa[0], pa[1])
        ctx.lineTo(pb[0], pb[1])
        ctx.stroke()
      }

      // sparks: overshoot lines; their number/flicker scales with `spark` (steady when nothing may move)
      ctx.lineWidth = 0.8
      for (const s of geometry.sparks) {
        const flick = still ? 0.7 : 0.5 + 0.5 * Math.sin(t * (2 + cur.spark * 7) + s.phase)
        const a = 0.5 * cur.spark * (0.35 + 0.65 * flick)
        if (a < 0.02) continue
        const pa = project(rotateX(rotateY(s.from, angle), TILT))
        const pb = project(rotateX(rotateY(s.to, angle), TILT))
        ctx.strokeStyle = `rgba(${r0},${g0},${b0},${a})`
        ctx.beginPath()
        ctx.moveTo(pa[0], pa[1])
        ctx.lineTo(pb[0], pb[1])
        ctx.stroke()
      }

      for (let i = 0; i < projected.length; i++) {
        const [px, py, z] = projected[i]
        const depth = Math.max(0, (z + 1) / 2)
        ctx.fillStyle = `rgba(${r0},${g0},${b0},${0.15 + depth * 0.7})`
        ctx.beginPath()
        ctx.arc(px, py, 0.5 + depth * 0.9, 0, Math.PI * 2)
        ctx.fill()
      }

      // spokes: spinning when working, static otherwise
      if (cur.spokes > 0.02) {
        ctx.strokeStyle = `rgba(${r0},${g0},${b0},${0.25 * Math.min(1, cur.spokes + 0.2)})`
        ctx.lineWidth = 0.6
        const spin = still ? 0 : t * 0.25 * (0.3 + cur.spokes * 2.2)
        for (let i = 0; i < 10; i++) {
          const a = spin + (i / 10) * Math.PI * 2
          ctx.beginPath()
          ctx.moveTo(cx, cy)
          ctx.lineTo(cx + Math.cos(a) * rr * 1.15, cy + Math.sin(a) * rr * 0.5 * 1.15)
          ctx.stroke()
        }
      }

      // comet orbiting the equator (thinking)
      if (cur.orbit > 0.02 && !still) {
        const ang = t * 2.1
        for (let i = 0; i < 14; i++) {
          const a = ang - i * 0.09
          const x = cx + Math.cos(a) * rr * 1.18
          const y = cy + Math.sin(a) * rr * 0.34
          const front = Math.sin(a) > 0 ? 1 : 0.45
          ctx.fillStyle = `rgba(${cr},${cg},${cb},${(1 - i / 14) * 0.9 * cur.orbit * front})`
          ctx.beginPath()
          ctx.arc(x, y, 2.4 * (1 - i / 18), 0, Math.PI * 2)
          ctx.fill()
        }
      }

      // core
      const pulse = still ? 0.85 : 0.78 + Math.sin(t * Math.PI * 2 * (0.25 + (cur.spin / 0.36) * 0.35)) * 0.22
      const grad = ctx.createRadialGradient(cx, cy, 0, cx, cy, rr * 0.34)
      grad.addColorStop(0, `rgba(${cr},${cg},${cb},${pulse})`)
      grad.addColorStop(0.6, `rgba(${r0},${g0},${b0},${pulse * 0.5})`)
      grad.addColorStop(1, `rgba(${r0},${g0},${b0},0)`)
      ctx.fillStyle = grad
      ctx.beginPath()
      ctx.arc(cx, cy, rr * 0.34, 0, Math.PI * 2)
      ctx.fill()

      ctx.globalCompositeOperation = 'source-over'
    }

    // A hidden window paints nothing.
    const onVis = () => {
      cancelAnimationFrame(raf)
      if (!document.hidden) { last = performance.now(); raf = requestAnimationFrame(draw) }
    }
    document.addEventListener('visibilitychange', onVis)
    if (!document.hidden) raf = requestAnimationFrame(draw)
    return () => {
      cancelAnimationFrame(raf)
      document.removeEventListener('visibilitychange', onVis)
    }
  }, [size, geometry])

  const full = size * 1.5
  const { opacity } = orbPresentation(orbState, { night })
  return (
    <div
      className="shrink-0 pointer-events-none"
      style={{ width: size, height: size, position: 'relative' }}
      data-orb-state={orbState}
      data-orb-night={night ? 'true' : undefined}
      data-orb-rest={rest ? 'true' : undefined}
    >
      <canvas
        ref={canvasRef}
        style={{
          width: full,
          height: full,
          position: 'absolute',
          left: -(full - size) / 2,
          top: -(full - size) / 2,
          display: 'block',
          opacity,
          transition: 'opacity 700ms var(--ease-out)',
        }}
      />
    </div>
  )
}
