  const t = document.getElementById('t'), chip = document.getElementById('chip'), msg = document.getElementById('msg'), undo = document.getElementById('undo')
  let lastId = null, busy = false, timer = null
  const say = (s, err) => { msg.textContent = s || ''; msg.className = err ? 'err' : '' }
  const reset = () => { clearTimeout(timer); t.value = ''; chip.textContent = ''; say(''); undo.hidden = true; lastId = null; busy = false; t.focus() }
  t.addEventListener('input', () => { chip.textContent = window.irisCapture.preview(t.value).label })
  t.addEventListener('keydown', async (e) => {
    if (e.key === 'Escape') return window.irisCapture.close()
    if (e.key !== 'Enter' || busy) return
    e.preventDefault()
    if (!t.value.trim()) return
    busy = true
    say('Saving...')
    const r = await window.irisCapture.submit(t.value)
    busy = false
    if (r.capture) {
      chip.textContent = [r.capture.kind, r.capture.title].filter(Boolean).join(': ')
      lastId = r.capture.id
      undo.hidden = !(r.ok && lastId)
      say(r.ok ? 'Saved.' : r.error, !r.ok)
      if (r.ok) { t.value = ''; timer = setTimeout(() => window.irisCapture.close(), 4000) }
    } else say(r.error || 'That did not work.', true)
  })
  undo.addEventListener('click', async () => {
    if (!lastId) return
    clearTimeout(timer)
    const r = await window.irisCapture.undo(lastId)
    say(r.ok ? 'Undone.' : r.error || 'Could not undo.', !r.ok)
    if (r.ok) { undo.hidden = true; lastId = null }
    t.focus()
  })
  window.irisCapture.onReset(reset)
  t.focus()
