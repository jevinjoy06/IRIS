// Generates the IRIS orb icon (PNG + multi-size ICO) with no dependencies.
//   node tools/make-icons.js  ->  build-resources/icon.png (512) and icon.ico (16..256)
// Deterministic output: same bytes every run (reproducible builds).
const fs = require('fs')
const path = require('path')
const zlib = require('zlib')

const STOPS = [
  [0.0, [201, 215, 255]], // highlight
  [0.45, [91, 124, 255]], // body
  [0.8, [27, 35, 88]], // shadow
  [1.0, [6, 7, 11]],
]
const mix = (a, b, t) => a + (b - a) * t
function ramp(t) {
  for (let i = 1; i < STOPS.length; i++) {
    if (t <= STOPS[i][0]) {
      const [t0, c0] = STOPS[i - 1]
      const [t1, c1] = STOPS[i]
      const u = (t - t0) / (t1 - t0)
      return [mix(c0[0], c1[0], u), mix(c0[1], c1[1], u), mix(c0[2], c1[2], u)]
    }
  }
  return STOPS[STOPS.length - 1][1]
}

// 4x4 supersampled orb on a transparent background with a soft outer glow.
// opts.bg: [r,g,b] composites onto an opaque background (apple-touch / maskable icons).
// opts.radius: orb radius as a fraction of the canvas (default 0.36).
function renderOrb(size, opts = {}) {
  const { bg = null, radius = 0.36 } = opts
  const buf = Buffer.alloc(size * size * 4)
  const R = size * radius
  const cx = size / 2
  const cy = size / 2
  const ss = 4
  for (let y = 0; y < size; y++) {
    for (let x = 0; x < size; x++) {
      let r = 0, g = 0, b = 0, a = 0
      for (let sy = 0; sy < ss; sy++) {
        for (let sx = 0; sx < ss; sx++) {
          const px = x + (sx + 0.5) / ss
          const py = y + (sy + 0.5) / ss
          const d = Math.hypot(px - cx, py - cy)
          if (d <= R) {
            // light source up-left, like the in-app orb
            const lx = px - (cx - R * 0.3)
            const ly = py - (cy - R * 0.35)
            const t = Math.min(1, Math.hypot(lx, ly) / (R * 1.35))
            const c = ramp(t)
            r += c[0]; g += c[1]; b += c[2]; a += 255
          } else {
            const glow = Math.max(0, 1 - (d - R) / (size * 0.14))
            const ga = glow * glow * 90
            r += 91 * ga / 255; g += 124 * ga / 255; b += 255 * ga / 255; a += ga
          }
        }
      }
      const n = ss * ss
      const i = (y * size + x) * 4
      const alpha = a / n
      // accumulators are premultiplied by alpha; un-premultiply for PNG
      if (bg) {
        const k = 1 - alpha / 255
        buf[i] = Math.min(255, Math.round(r / n + bg[0] * k))
        buf[i + 1] = Math.min(255, Math.round(g / n + bg[1] * k))
        buf[i + 2] = Math.min(255, Math.round(b / n + bg[2] * k))
        buf[i + 3] = 255
        continue
      }
      buf[i] = Math.min(255, Math.round(alpha > 0 ? (r / n) * (255 / alpha) : 0))
      buf[i + 1] = Math.min(255, Math.round(alpha > 0 ? (g / n) * (255 / alpha) : 0))
      buf[i + 2] = Math.min(255, Math.round(alpha > 0 ? (b / n) * (255 / alpha) : 0))
      buf[i + 3] = Math.round(alpha)
    }
  }
  return buf
}

const crcTable = (() => {
  const t = new Uint32Array(256)
  for (let n = 0; n < 256; n++) {
    let c = n
    for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1
    t[n] = c >>> 0
  }
  return t
})()
function crc32(buf) {
  let c = 0xffffffff
  for (const b of buf) c = crcTable[(c ^ b) & 0xff] ^ (c >>> 8)
  return (c ^ 0xffffffff) >>> 0
}
function chunk(type, data) {
  const len = Buffer.alloc(4)
  len.writeUInt32BE(data.length)
  const td = Buffer.concat([Buffer.from(type), data])
  const crc = Buffer.alloc(4)
  crc.writeUInt32BE(crc32(td))
  return Buffer.concat([len, td, crc])
}
function encodePng(size, rgba) {
  const ihdr = Buffer.alloc(13)
  ihdr.writeUInt32BE(size, 0)
  ihdr.writeUInt32BE(size, 4)
  ihdr[8] = 8 // bit depth
  ihdr[9] = 6 // RGBA
  const raw = Buffer.alloc((size * 4 + 1) * size)
  for (let y = 0; y < size; y++) {
    raw[y * (size * 4 + 1)] = 0
    rgba.copy(raw, y * (size * 4 + 1) + 1, y * size * 4, (y + 1) * size * 4)
  }
  return Buffer.concat([
    Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
    chunk('IHDR', ihdr),
    chunk('IDAT', zlib.deflateSync(raw, { level: 9 })),
    chunk('IEND', Buffer.alloc(0)),
  ])
}

// ICO with PNG-compressed entries (supported since Windows Vista).
function encodeIco(pngs) {
  const head = Buffer.alloc(6)
  head.writeUInt16LE(1, 2)
  head.writeUInt16LE(pngs.length, 4)
  let offset = 6 + pngs.length * 16
  const dirs = []
  for (const { size, data } of pngs) {
    const d = Buffer.alloc(16)
    d[0] = size >= 256 ? 0 : size
    d[1] = size >= 256 ? 0 : size
    d.writeUInt16LE(1, 4)
    d.writeUInt16LE(32, 6)
    d.writeUInt32LE(data.length, 8)
    d.writeUInt32LE(offset, 12)
    offset += data.length
    dirs.push(d)
  }
  return Buffer.concat([head, ...dirs, ...pngs.map((p) => p.data)])
}

function generate(outDir) {
  fs.mkdirSync(outDir, { recursive: true })
  const png = (s) => encodePng(s, renderOrb(s))
  const big = png(512)
  fs.writeFileSync(path.join(outDir, 'icon.png'), big)
  fs.writeFileSync(path.join(outDir, 'icon.ico'), encodeIco([16, 24, 32, 48, 64, 128, 256].map((s) => ({ size: s, data: png(s) }))))
  return outDir
}

if (require.main === module) {
  const out = generate(path.join(__dirname, '..', 'build-resources'))
  console.log('icons written to', out)
}

module.exports = { generate, encodePng, encodeIco, renderOrb }
