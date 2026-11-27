// "Just start typing" key capture. Pure so it can be unit-tested without a DOM.
//
// The global handler turns a keydown that lands on the page (not in a field)
// into a chunk of text for the message box. Every such key must be appended, in
// order, to whatever the box already holds: between the first key and the
// textarea actually taking focus several more keys can arrive, and replacing
// the seed on each one drops the earlier characters (BUG-16).

const EDITABLE = /^(INPUT|TEXTAREA|SELECT)$/

// Decide what a keydown means for the ambient input.
//   { kind: 'open', text }  -> open the box (text may be '' for "/")
//   null                    -> not ours; leave the key alone
// `target` is the focused element (document.activeElement), may be null.
// `open` = the box is already open but not focused yet, so a space belongs to it
// (a leading space alone never opens the box).
export function keyToChunk(e, target, open = false) {
  if (e.defaultPrevented) return null
  if (e.isComposing || e.key === 'Process' || e.keyCode === 229) return null // IME owns it
  if (target && (EDITABLE.test(target.tagName) || target.isContentEditable)) return null
  if (e.ctrlKey || e.metaKey || e.altKey) return null
  if (e.key === '/') return { kind: 'open', text: '' }
  if (typeof e.key === 'string' && e.key.length === 1 && (e.key !== ' ' || open)) return { kind: 'open', text: e.key }
  return null
}

// Append a captured chunk to the current value.
export const applyChunk = (value, chunk) => (value || '') + (chunk || '')
