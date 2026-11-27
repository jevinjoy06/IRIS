// Safety words: four words derived from the hub's public key, shown on the hub and on the laptop so the owner can
// check "is this MY hub" by eye. Same derivation as hub/safety_words.py (a test pins both to the same vectors).
//   h = SHA-256(raw public key); v = first 44 bits of h; word i = list[(v >> (11 * (3 - i))) & 0x7ff] (22 bits fell to a keypair grind)
// The list (2,048 distinct lowercase words) is electron/lib/safety_words.txt, byte-identical to hub/safety_words.txt.
const crypto = require('crypto')
const fs = require('fs')
const path = require('path')

let cached = null

function loadWords(file = path.join(__dirname, 'safety_words.txt')) {
  if (cached && file === path.join(__dirname, 'safety_words.txt')) return cached
  const words = fs.readFileSync(file, 'utf8').split(/\r?\n/).filter(Boolean)
  if (words.length !== 2048 || new Set(words).size !== 2048) throw new Error('safety word list must hold 2048 distinct words')
  if (file === path.join(__dirname, 'safety_words.txt')) cached = words
  return words
}

function b64uDecode(text) {
  return Buffer.from(String(text).replace(/-/g, '+').replace(/_/g, '/'), 'base64')
}

// -> [w1, w2, w3, w4], or null when the key is not 32 bytes
function wordsFor(pubkeyB64, words = loadWords()) {
  const raw = b64uDecode(pubkeyB64)
  if (raw.length !== 32) return null
  const h = crypto.createHash('sha256').update(raw).digest()
  const v = BigInt(`0x${h.subarray(0, 6).toString('hex')}`) >> 4n // top 44 bits of the first 48
  return [0n, 1n, 2n, 3n].map((i) => words[Number((v >> (11n * (3n - i))) & 0x7ffn)])
}

// Per-pairing words (lane-1 follow-up): SHA-256("iris-sas-v1" 0x00 raw key 0x00 CODE), first 66 bits, 11 bits per word.
// CODE is the one-time pairing code (8 letters, dash and spaces ignored). Same as hub/safety_words.pairing_words.
function pairingWords(pubkeyB64, code, count = 6, words = loadWords()) {
  const raw = b64uDecode(pubkeyB64)
  const clean = String(code || '').replace(/[\s-]/g, '').toUpperCase()
  if (raw.length !== 32 || !/^[A-Z]{8}$/.test(clean) || !Number.isInteger(count) || count < 1 || count > 6) return null
  const h = crypto.createHash('sha256').update(Buffer.concat([Buffer.from('iris-sas-v1\0'), raw, Buffer.from('\0'), Buffer.from(clean, 'ascii')])).digest()
  const v = BigInt(`0x${h.subarray(0, 9).toString('hex')}`) >> 6n
  return Array.from({ length: count }, (_, i) => words[Number((v >> (11n * BigInt(5 - i))) & 0x7ffn)])
}

const formatWords = (pair) => (pair ? pair.join(' · ') : '')

module.exports = { loadWords, wordsFor, pairingWords, formatWords }
