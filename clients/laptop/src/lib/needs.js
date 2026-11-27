// "Needs you" (r7 section 2.1 / 5.3): every pending decision in one queue. Pure: no DOM, no store import, unit tested.
//
// Item kinds and where they come from (all already in the store; nothing here fetches):
//   approval   a live confirm card (kind other than 'plan')            blocks a running task
//   plan       a live plan card waiting for its approval               blocks a running task
//   device     a "new device wants access" request (admin only)        blocks that device
//   held       approvals the hub parked for a goal or rule (REST)      shown as one group, decided in ApprovalsSection
//   proactive  actionable proactive cards (warn / suggest / confirm)   IRIS raised it, nothing is blocked
//   memory     facts held for review (quarantine)                      shown as one group, decided in QuarantineSection
//   deck       draft flashcard decks (probed by the view, link only)   never counted in the badge
//
// Order: blocking decisions first; inside that tier a "can't undo" decision before a "can undo" one, then oldest first.
// Then held approvals, proactive cards, memory review, decks. A running plan (already approved) is NOT a decision: it
// is listed apart ("Running now") so Stop plan stays reachable, and it never counts toward the badge.
//
// Safety: this file only orders and counts. Every answer, arming rule, must-scroll gate and typed confirmation stays in
// the card components (ConfirmCard, PlanCard, ApprovalsSection, QuarantineSection, DeviceRequestCard, ProactiveCard).

import { reversibility } from './approval.js'

export const MAX_SHOWN = 50 // cards rendered at once; the rest are counted and the owner is told to answer these first
const LEVEL_RANK = { no: 0, unknown: 1, undo: 2 } // can't undo first
const KIND_RANK = { approval: 0, plan: 0, device: 0, held: 1, proactive: 2, memory: 3, deck: 4 }

/** A confirm card is a decision unless it is a plan that was already approved and is now running. */
export const isDecision = (c) => !!c && c.running !== true

/** A proactive card needs the owner only when it asks for something: a confirmation, or a warn / suggest with actions. */
export function isActionable(card, now = Date.now()) {
  if (!card || (card.snoozedUntil || 0) > now) return false
  if (card.kind === 'confirmation') return true
  const level = card.level === 'warn' || card.level === 'suggest'
  return level && Array.isArray(card.actions) && card.actions.length > 0
}

const levelOf = (c) => {
  if (c.kind === 'plan') return 'unknown'
  return reversibility(c).level
}

/**
 * state: { confirmations, deviceRequests, cards, approvals, quarantine } (store slices, arrays; anything else is ignored).
 * extra: { decks } number of draft decks the view probed (optional).
 * Returns { items, running, count, total }. `items` is the ordered queue; `running` the plans in progress.
 */
export function buildNeeds(state = {}, extra = {}, now = Date.now()) {
  const list = (v) => (Array.isArray(v) ? v : [])
  const items = []
  const running = []
  list(state.confirmations).forEach((c, i) => {
    if (!c || typeof c.requestId !== 'string') return
    if (!isDecision(c)) { running.push({ id: `run:${c.requestId}`, kind: 'plan', ref: c }); return }
    items.push({ id: `c:${c.requestId}`, kind: c.kind === 'plan' ? 'plan' : 'approval', blocking: true, level: levelOf(c), at: c.at || 0, order: i, ref: c })
  })
  list(state.deviceRequests).forEach((r, i) => {
    if (r && r.user_code) items.push({ id: `d:${r.user_code}`, kind: 'device', blocking: true, level: 'unknown', at: 0, order: i, ref: r })
  })
  const held = list(state.approvals).length
  if (held) items.push({ id: 'held', kind: 'held', blocking: false, level: null, at: 0, order: 0, count: held })
  list(state.cards).filter((c) => isActionable(c, now)).forEach((c, i) => {
    items.push({ id: `p:${c.id}`, kind: 'proactive', blocking: false, level: null, at: c.receivedAt || 0, order: i, ref: c })
  })
  const memory = list(state.quarantine).length
  if (memory) items.push({ id: 'memory', kind: 'memory', blocking: false, level: null, at: 0, order: 0, count: memory })
  const decks = Number(extra.decks) || 0
  if (decks > 0) items.push({ id: 'deck', kind: 'deck', blocking: false, level: null, at: 0, order: 0, count: decks })

  items.sort((a, b) => {
    if (KIND_RANK[a.kind] !== KIND_RANK[b.kind]) return KIND_RANK[a.kind] - KIND_RANK[b.kind]
    if (a.blocking && b.blocking) {
      const l = LEVEL_RANK[a.level] - LEVEL_RANK[b.level]
      if (l) return l
    }
    if (a.at !== b.at && a.at && b.at) return a.at - b.at // oldest first; an unknown age (0) sorts after known ones, in arrival order
    if (!a.at !== !b.at) return a.at ? -1 : 1
    return a.order - b.order
  })
  return { items, running, count: needsCount(state, now), total: items.length }
}

/** The badge: decisions only. Draft decks are a link, running plans are not waiting, info cards never count. */
export function needsCount(state = {}, now = Date.now()) {
  const n = (v) => (Array.isArray(v) ? v.length : 0)
  const live = (Array.isArray(state.confirmations) ? state.confirmations : []).filter(isDecision).length
  const cards = (Array.isArray(state.cards) ? state.cards : []).filter((c) => isActionable(c, now)).length
  return live + n(state.deviceRequests) + n(state.approvals) + n(state.quarantine) + cards
}

/** Badge text: nothing at 0, "99+" past 99. */
export const needsBadge = (n) => (n > 99 ? '99+' : n > 0 ? String(n) : '')

/** The line under the title. Never promises more than is true. */
export function needsNote(n, running = 0) {
  if (!n) return running ? 'Nothing is waiting. A plan you approved is still running.' : undefined
  return `${n} ${n === 1 ? 'decision is' : 'decisions are'} waiting. Nothing here runs until you decide.`
}

/**
 * Keyboard and click safety for the live cards in the queue. `armKey` changes whenever the ordered list of live cards
 * changes (a card arrived, was answered, or the order moved), so every card re-arms and nothing that slid under the
 * pointer or the eyes can be approved at once. `keyId` is the ONE card that answers Y / T: the first live card that has
 * keys (a device request has none). Any other card ignores Y / T even if it holds focus; Deny (N / Esc) works everywhere.
 */
export function liveArming(items) {
  const live = (Array.isArray(items) ? items : []).filter((i) => i && i.blocking)
  const top = live.find((i) => i.kind === 'approval' || i.kind === 'plan')
  return { armKey: live.map((i) => i.id).join('|'), keyId: top ? top.id : null }
}
