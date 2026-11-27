// Tool Workshop (Labs `tool_forge`): pure helpers. No React, no fetch, unit tested (test/workshop.test.mjs).
//
// Safety rules this file serves (docs/security/review-forge-f4.md, Workshop UI rules):
//  - every string that came from the hub is shown as plain text; invisible and direction-changing characters are made
//    visible as \uXXXX escapes; nothing here builds markup;
//  - the 5 second wait is the SERVER's (the card carries shown_at from the hub's clock). The countdown below only
//    decides whether the button looks enabled; the hub refuses an early approve whatever this file says (HTTP 425).

export const NOTICE = 'Forged tools run as dry-run tests only: they cannot act on your computer or accounts.'

export const MAX_CODE_LINES_SHOWN = 120
export const CODE_LINES_STEP = 400
export const MAX_FIELD = 400
export const MAX_IMPORT_BYTES = 6 * 1024 * 1024

// ---- visible text -------------------------------------------------------------------------------------------------
// Control, format (bidi, zero-width, joiners, tag characters), line and paragraph separators. Newline and tab are kept
// only where the caller asks for them (code view).
const HIDDEN = /[\p{Cc}\p{Cf}\u2028\u2029]/gu
const KEEP_BREAKS = new Set([0x0a, 0x09])

export function escapeChar(ch) {
  const n = ch.codePointAt(0)
  return n > 0xffff ? `\\u{${n.toString(16)}}` : `\\u${n.toString(16).padStart(4, '0')}`
}

/** Hidden characters become visible escapes. `keepBreaks` leaves newline and tab alone (the code view). */
export function visibleChars(value, { keepBreaks = false } = {}) {
  const s = typeof value === 'string' ? value : value == null ? '' : String(value)
  return s.replace(HIDDEN, (ch) => (keepBreaks && KEEP_BREAKS.has(ch.codePointAt(0)) ? ch : escapeChar(ch)))
}

export function countHidden(value) {
  const s = typeof value === 'string' ? value : ''
  return (s.match(HIDDEN) || []).filter((ch) => !KEEP_BREAKS.has(ch.codePointAt(0)) && ch !== String.fromCharCode(13)).length
}

/** One line of inert text for a heading, chip or sentence: escapes shown, whitespace collapsed, length capped. */
export function oneLine(value, max = MAX_FIELD) {
  const t = visibleChars(typeof value === 'string' ? value.replace(/\s+/g, ' ').trim() : value).replace(/\s+/g, ' ').trim()
  return t.length > max ? `${t.slice(0, max)}...` : t
}

/** A paragraph of inert text (newlines kept), capped. */
export function paragraph(value, max = 2000) {
  const t = visibleChars(value, { keepBreaks: true })
  return t.length > max ? `${t.slice(0, max)}...` : t
}

/** Code as numbered lines. Hidden characters are escaped on every line; `limit` lines are returned, `more` says how many wait. */
export function codeLines(code, limit = MAX_CODE_LINES_SHOWN) {
  const text = typeof code === 'string' ? code : ''
  const all = text.length ? text.split(/\r\n|\n|\r|\u2028|\u2029/) : []
  const shown = all.slice(0, Math.max(0, limit)).map((l, i) => ({ n: i + 1, text: visibleChars(l, { keepBreaks: true }) }))
  return { lines: shown, total: all.length, more: Math.max(0, all.length - shown.length), hidden: countHidden(text) }
}

// ---- tiers, risks ---------------------------------------------------------------------------------------------------
// label: owner words. mark: a symbol so a badge never relies on colour alone. explain: the "Explain this" text.
export const TIERS = {
  draft: { label: 'Being written', mark: '✎', tone: 'plain', explain: 'IRIS is still writing this tool. Nothing about it can run yet, not even as a test, until its own checks pass and you let it move on.' },
  quarantined: { label: 'Ready for you to check', mark: '○', tone: 'warn', explain: 'The tool is written and its own checks passed, but it is held back. Nothing it does can have an effect. Read it, then decide.' },
  approved_per_call: { label: 'Asks every time', mark: '◐', tone: 'info', explain: 'You approved it. Each time it wants to use another tool, IRIS asks you first.' },
  approved_for_task: { label: 'Can be allowed for a task', mark: '◑', tone: 'info', explain: 'You approved it. You can allow it for one task at a time instead of answering every question.' },
  trusted: { label: 'Trusted', mark: '●', tone: 'ok', explain: 'You trust this tool. Anything that could change, send or spend still asks you.' },
  suspended: { label: 'Switched off', mark: '⊘', tone: 'fail', explain: 'This tool was switched off, by you or because it broke a rule. It does nothing until you turn it back on.' },
  retired: { label: 'Retired', mark: '✕', tone: 'plain', explain: 'You retired this tool. It is kept for the record and cannot run.' },
  rejected: { label: 'Sent back', mark: '↩', tone: 'plain', explain: 'You sent this version back. It will not be offered again.' },
}

export function tierInfo(tier) {
  return TIERS[tier] || { label: 'Unknown state', mark: '?', tone: 'plain', explain: 'This tool is in a state this app does not know. Treat it as switched off.' }
}

export const RISKS = {
  destructive: { label: 'Can change or delete things', explain: 'If it misbehaved it could change or remove files or data. Forged tools only run as dry-run tests, so nothing is changed today.' },
  outbound: { label: 'Can send things', explain: 'If it misbehaved it could send a message or data to someone else. Forged tools only run as dry-run tests, so nothing is sent today.' },
  spend: { label: 'Can cost money', explain: 'If it misbehaved it could spend money. Forged tools only run as dry-run tests, so nothing is spent today.' },
}

export function riskList(effective) {
  const list = Array.isArray(effective) ? effective : []
  return list.map((r) => ({ id: String(r), ...(RISKS[r] || { label: oneLine(String(r), 40), explain: 'A risk this app does not have a description for. Treat it as serious.' }) }))
}

export const EXPLAIN_TEXT = {
  tier: 'A tool starts as a draft, moves to "ready for you to check", and only you can move it further. Each step is a separate decision.',
  risk: 'Risk is what the tool could do if it misbehaved. It can only go up on its own and only you can lower it.',
}

// ---- provenance -----------------------------------------------------------------------------------------------------
const TAINT_WORDS = { web: 'a web page', file: 'a file', voice: 'a spoken request', session: 'content from outside IRIS', email: 'an email', calendar: 'a calendar entry', private: 'private content' }

/** The permanent banner when the tool was written while IRIS was reading outside content. null when it was not. */
export function taintBanner(detail) {
  const prov = detail?.manifest?.provenance
  const t = prov && typeof prov === 'object' ? prov.session_taint : null
  if (!t || t === 'none' || t === false) return null
  const key = typeof t === 'string' ? t.toLowerCase() : 'session'
  const what = TAINT_WORDS[key] || 'content from outside IRIS'
  return `IRIS was reading ${what} while it wrote this tool. Outside content can try to steer her. Read the code yourself before you approve it.`
}

export function importedBanner(detail) {
  return typeof detail?.provenance_banner === 'string' ? oneLine(detail.provenance_banner, 300) : ''
}

export const createdByIris = (detail) => String(detail?.manifest?.provenance?.author || '') === 'iris'

// ---- plain language summary -----------------------------------------------------------------------------------------
/** "What it does" for the owner. The hub sends plain_summary when it has one; otherwise its own one-line summary. Never a heading. */
export function plainSummary(detail) {
  const s = detail?.plain_summary ?? detail?.summary ?? ''
  return paragraph(s, 600)
}

export function testReport(rep) {
  if (!rep || typeof rep !== 'object') return null
  const killed = Number(rep.mutants_killed) || 0
  const total = Number(rep.mutants_total) || 0
  return {
    passed: rep.passed === true && rep.quality_ok === true,
    cases: Number(rep.cases_run) || 0,
    mutation: total > 0 ? `${killed} of ${total} deliberate breakages caught (${Math.round((killed / total) * 100)}%)` : 'No mutation check was run',
    summary: oneLine(rep.summary || '', 400),
    reasons: (Array.isArray(rep.reasons) ? rep.reasons : []).slice(0, 5).map((r) => oneLine(r, 300)),
  }
}

// ---- approval ---------------------------------------------------------------------------------------------------------
/**
 * The countdown, from the SERVER's clock. `card.shown_at` is the hub's time when the card opened. When the hub also sends
 * `server_now` we use it; otherwise we assume the card was shown at the moment it arrived (never earlier than the truth,
 * so the wait is never shorter than the hub's). `elapsedMs` is time on this device since the card arrived.
 */
export function cardClock(card, elapsedMs = 0) {
  const minWait = Number.isFinite(card?.min_wait_s) ? card.min_wait_s : 5
  const shownAt = Number.isFinite(card?.shown_at) ? card.shown_at : 0
  const serverNow = (Number.isFinite(card?.server_now) ? card.server_now : shownAt) + Math.max(0, elapsedMs) / 1000
  const remaining = Math.max(0, shownAt + minWait - serverNow)
  const expiresIn = (Number.isFinite(card?.expires_in_s) ? card.expires_in_s : 600) - (serverNow - shownAt)
  return { remainingS: Math.ceil(remaining), expired: expiresIn <= 0 }
}

/** Typed text equals the phrase the hub gave us. Same normalisation the hub applies (ASCII blanks, case), nothing looser. */
export function phraseMatches(typed, phrase, { caseSensitive = false } = {}) {
  if (typeof typed !== 'string' || typeof phrase !== 'string' || !phrase) return false
  const norm = (s) => { const t = s.replace(/[ \t]+/g, ' ').replace(/^[ \t\r\n]+|[ \t\r\n]+$/g, ''); return caseSensitive ? t : t.toLowerCase() }
  return norm(typed) === norm(phrase)
}

/** The Confirm button is enabled only when the wait is over AND the exact text is typed (and nothing is in flight or void). */
export function confirmState({ remainingS, typed, phrase, busy = false, expired = false, burned = false }) {
  if (burned) return { enabled: false, why: 'This review card is void. Close it and open the tool again.' }
  if (expired) return { enabled: false, why: 'This review card expired. Close it and open the tool again.' }
  if (busy) return { enabled: false, why: 'Sending...' }
  if (remainingS > 0) return { enabled: false, why: `Wait ${remainingS} more second${remainingS === 1 ? '' : 's'} while you read.` }
  if (!phraseMatches(typed, phrase)) return { enabled: false, why: 'Type the exact text shown above.' }
  return { enabled: true, why: '' }
}

export const MAX_WRONG = 3

// ---- every status in plain language ---------------------------------------------------------------------------------
const CODES = {
  card_missing: 'This review card is no longer open. Open the tool again to get a new one.',
  card_used: 'This review card was already used. Open the tool again.',
  card_expired: 'This review card expired. Open the tool again.',
  card_not_yours: 'This review card belongs to another screen. Open the tool again here.',
  card_mismatch: 'This card was for a different tool or step. Open the tool again.',
  stale_hash: 'The tool changed after the card opened, so nothing was approved. Review the new version.',
  unknown_version: 'That version of the tool no longer exists.',
  unknown_tool: 'That tool no longer exists.',
  tampered: 'This version failed its safety check and cannot be approved.',
  too_early: 'The hub says the card has not been on screen long enough. Wait for the countdown.',
  title_mismatch: 'That is not the confirmation text. Type it exactly as shown.',
  bad_transition: 'That is not the next step for this tool.',
  above_max_tier: 'Your settings do not allow a tool to go that far yet.',
  rate_limited: 'Too many tries this hour. Wait a while and try again.',
  evidence_failing: 'The tool’s own checks do not pass, so it cannot move forward.',
  refused: 'The hub refused this step.',
  too_large: 'That file is too big to import.',
  bad_request: 'The hub could not read that request.',
  confirm_required: 'This adds a new version of a tool you already have. Type the confirmation text to allow it.',
  not_found: 'That no longer exists.',
  not_pending: 'That was already answered.',
}

/**
 * Plain-language message for a failed call. `res` is what lib/rest.js `api()` returned (or the same shape).
 * Never echoes hub text as a heading; the hub's reason, if any, goes in `detail` as inert text.
 */
export function failure(res) {
  const status = Number(res?.status) || 0
  const code = typeof res?.data?.code === 'string' ? res.data.code : ''
  const reasonRaw = typeof res?.data?.reason === 'string' ? res.data.reason : ''
  const detail = oneLine(reasonRaw, 300)
  let message
  if (res?.missing || status === 404) message = code && CODES[code] ? CODES[code] : 'The Workshop is not available. It may be switched off in Settings, then Labs, or the tool is gone.'
  else if (status === 401) message = 'This device is not signed in to the hub. Pair it again in Settings.'
  else if (status === 403) message = code && CODES[code] ? CODES[code] : 'Only the owner on a trusted screen can use the Workshop. This device does not have that permission.'
  else if (status === 409) message = CODES[code] || 'The hub could not do that right now because the tool is in a different state.'
  else if (status === 413) message = CODES.too_large
  else if (status === 422) message = CODES[code] || 'The hub refused that. Check the details and try again.'
  else if (status === 425) message = `Not yet: the card must stay on screen a little longer${Number.isFinite(res?.data?.retry_after_s) ? ` (${Math.ceil(res.data.retry_after_s)}s)` : ''}.`
  else if (status === 429) message = CODES.rate_limited
  else if (status === 408 || status === 504 || res?.timeout) message = 'The hub took too long to answer. Try again in a moment.'
  else if (status >= 500) message = 'The hub hit an error. Nothing was changed. Try again; if it keeps happening, check the Log.'
  else if (status === 0) message = 'Could not reach the hub. Check that it is running and this device is online.'
  else message = 'Something went wrong. Nothing was changed.'
  return { message, detail: detail && detail !== message ? detail : '', code, status, retryAfterS: Number.isFinite(res?.data?.retry_after_s) ? res.data.retry_after_s : null }
}

// ---- import -----------------------------------------------------------------------------------------------------------
export function importOutcome(res) {
  const d = res?.data || {}
  if (res?.status === 409 && d.code === 'confirm_required') {
    return { kind: 'confirm', phrase: typeof d.type_to_confirm === 'string' ? d.type_to_confirm : '', name: oneLine(d.name, 64), text: failure(res).message }
  }
  if (d.code === 'name_collision') {
    return { kind: 'collision', name: oneLine(d.name, 64), text: 'You already have a tool with this name. You can add this as a new version; it will be held for your check like any import.' }
  }
  if (res?.ok && d.ok) {
    return { kind: 'ok', name: oneLine(d.name, 64), tier: d.tier, exporter: oneLine(d.exporter, 40), provenance: oneLine(d.provenance, 200), warnings: (Array.isArray(d.warnings) ? d.warnings : []).map((w) => oneLine(w, 300)),
      text: `Imported. It starts as "${tierInfo(d.tier || 'quarantined').label}": nothing you approved elsewhere carries over, and it still needs your check here.` }
  }
  const f = failure(res)
  return { kind: 'error', text: f.message, detail: f.detail, code: f.code }
}

export function pinnedKeyStatus(res) {
  const d = res?.data || {}
  const code = String(d.code || '')
  if (res?.ok && d.ok) return { tone: 'ok', text: 'Signed by a key you trust.' }
  if (/key|sign|pin|trust|untrusted/i.test(code)) return { tone: 'fail', text: 'This bundle is not signed by a key you have pinned. It was not imported.' }
  return null
}

export function toBase64(bytes) {
  let bin = ''
  const CH = 0x8000
  for (let i = 0; i < bytes.length; i += CH) bin += String.fromCharCode.apply(null, bytes.subarray(i, i + CH))
  return btoa(bin)
}

// ---- needs you --------------------------------------------------------------------------------------------------------
/** Needs-you items from the tool list and the proposal list. Hub text is cleaned here; links open the Workshop. */
export function forgeNeeds(tools, proposals) {
  const items = []
  for (const t of Array.isArray(tools) ? tools : []) {
    if (t?.tier !== 'quarantined' || typeof t.name !== 'string') continue
    items.push({ id: `forge:${t.name}`, kind: 'forge_review', name: t.name, title: oneLine(t.name, 64), text: `${oneLine(t.name, 64)} is ready for you to check` })
  }
  for (const p of Array.isArray(proposals) ? proposals : []) {
    if (!p || p.status !== 'pending' || typeof p.id !== 'string') continue
    items.push({ id: `forgeprop:${p.id}`, kind: 'forge_proposal', name: '', title: 'A tool IRIS could write for you', text: oneLine(p.sentence, 300) })
  }
  return items
}

/** Is the Workshop allowed at all? Labs on AND the hub answered the owner-only status route (404 = off, 403 = not the owner). */
export function workshopAllowed(labsEnabled, statusRes) {
  return labsEnabled === true && statusRes?.ok === true
}

export function forgeOff(status) {
  if (!status || typeof status !== 'object') return false
  return status.enabled === false || status.labs === false || status.kill?.killed === true
}
