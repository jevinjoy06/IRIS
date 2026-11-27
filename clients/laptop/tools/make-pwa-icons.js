// Generates the installable-web-app icon set from the same orb as the desktop icon. No dependencies.
//   node tools/make-pwa-icons.js  ->  public/icons/{icon-192,icon-512,maskable-512,apple-touch-icon}.png
// Deterministic: same bytes every run. Commit the outputs; rerun only when the orb identity changes.
const fs = require('fs')
const path = require('path')
const { renderOrb, encodePng } = require('./make-icons')

const BG = [6, 7, 11] // --ink-0, the app background (manifest background_color)

// name -> [pixel size, renderOrb options]
//  any:      transparent corners, orb + glow at the normal size
//  maskable: opaque full-bleed square; the orb sits well inside the 80% safe zone so any OS mask keeps it whole
//  apple:    opaque (iOS fills transparency with black and rounds the corners itself), 180px
const ICONS = {
  'icon-192.png': [192, {}],
  'icon-512.png': [512, {}],
  'maskable-512.png': [512, { bg: BG, radius: 0.27 }],
  'apple-touch-icon.png': [180, { bg: BG, radius: 0.32 }],
}

function generate(outDir) {
  fs.mkdirSync(outDir, { recursive: true })
  for (const [name, [size, opts]] of Object.entries(ICONS)) {
    fs.writeFileSync(path.join(outDir, name), encodePng(size, renderOrb(size, opts)))
  }
  return outDir
}

if (require.main === module) {
  console.log('pwa icons written to', generate(path.join(__dirname, '..', 'public', 'icons')))
}

module.exports = { generate, ICONS }
