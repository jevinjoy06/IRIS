// Small argument validators for IPC handlers (kept free of electron imports so they unit-test cleanly).

// The two real window modes. An own-property check on a fixed list, never a lookup in an object that
// inherits from Object.prototype ('__proto__', 'constructor' ...).
const MODES = Object.freeze(['ambient', 'command'])
const validMode = (m) => typeof m === 'string' && MODES.includes(m)

// Ollama-style model reference: name[:tag] or registry/path[:tag]. No leading '-' (argument injection into
// hubctl), no whitespace or shell characters, no '..'.
const MODEL_RE = /^[A-Za-z0-9][A-Za-z0-9._:/-]{0,99}$/
const validModelName = (m) => typeof m === 'string' && MODEL_RE.test(m) && !m.includes('..')

module.exports = { validMode, validModelName, MODES }
