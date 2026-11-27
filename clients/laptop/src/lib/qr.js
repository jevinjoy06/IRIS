// QR rendering for the "Pair a device" dialog. The encoder is Project Nayuki's MIT-licensed qrcodegen
// (src/vendor/qrcodegen.js); this file only turns its module matrix into SVG path data.
import qrcodegen from '../vendor/qrcodegen.js'

// Returns { size, d } where `d` is one SVG path covering every dark module (viewBox 0 0 size size), or null when
// the text is empty / too long for a QR code. The payload is a hub address plus a one-time ticket, never a secret.
export function qrPath(text, border = 2) {
  if (typeof text !== 'string' || !text) return null
  let qr
  try {
    qr = qrcodegen.QrCode.encodeText(text, qrcodegen.QrCode.Ecc.MEDIUM)
  } catch {
    return null
  }
  const parts = []
  for (let y = 0; y < qr.size; y += 1) {
    for (let x = 0; x < qr.size; x += 1) {
      if (qr.getModule(x, y)) parts.push(`M${x + border},${y + border}h1v1h-1z`)
    }
  }
  return { size: qr.size + border * 2, d: parts.join('') }
}
