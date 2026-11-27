// Mock /api/skills for the UI e2e suite (mirrors hub/api_skills.py).
//   GET  /api/skills, GET /api/skills/:name, POST /api/skills/:name/{approve,enable,disable}, DELETE /api/skills/:name
//   POST /__mock/skills/reset   restore the fixtures.   GET /__mock/skills/log   mutating calls seen (for assertions)
const SHA = (c) => c.repeat(64)
const fixtures = () => [
  { name: 'study-setup', title: 'Study setup', description: 'Open the course folder and start a timer.', status: 'pending', sha256: SHA('a'), first_review: true,
    phrases: ['start studying'], domains: ['files', 'device'], paths: ['C:/Users/me/Courses'], egress: 'local', slots: { course: { type: 'text', label: 'Course' } }, snippet: null, failures: 0, error: null, diff: '',
    permissions: ['Uses: files, device', 'Stays on this computer', 'Touches files only under: C:/Users/me/Courses', 'Steps: file_list, notify'],
    steps: [{ tool: 'file_list', args: { path: 'C:/Users/me/Courses/{course}' }, domain: 'files', risk: 'none' }, { tool: 'notify', args: { message: 'Studying {course}' }, domain: 'device', risk: 'none' }] },
  { name: 'weekly-review', title: 'Weekly review', description: 'Summarise the week into a note.', status: 'pending', sha256: SHA('b'), first_review: false,
    phrases: ['weekly review'], domains: ['notes', 'web'], paths: [], egress: 'cloud', slots: {}, snippet: 'Keep it short.', failures: 0, error: null,
    diff: '@@ -3,2 +3,2 @@\n   "steps": [\n-    {"tool": "notes_append", "args": {"text": "done"}}\n+    {"tool": "web_fetch", "args": {"url": "https://example.org/x"}}\n',
    permissions: ['Uses: notes, web', 'Sends data to outside services', 'Steps: notes_append, web_fetch'],
    steps: [{ tool: 'web_fetch', args: { url: 'https://example.org/x' }, domain: 'web', risk: 'outbound' }] },
  { name: 'lab-mode', title: 'Lab mode', description: '', status: 'approved', sha256: SHA('c'), first_review: false, phrases: ['lab mode'], domains: ['device'], paths: [], egress: 'local',
    slots: {}, snippet: null, failures: 1, error: null, diff: '', permissions: ['Uses: device', 'Stays on this computer', 'Steps: volume'],
    steps: [{ tool: 'volume', args: { action: 'set', level: 30 }, domain: 'device', risk: 'none' }] },
  { name: 'broken', title: 'broken', description: '', status: 'invalid', sha256: SHA('d'), first_review: true, phrases: [], domains: [], paths: [], egress: null, slots: {}, snippet: null,
    failures: 0, error: 'step 1: unknown tool "nope"', diff: '', permissions: [], steps: [] },
]
module.exports = function makeSkills() {
  let skills = fixtures()
  let log = []
  const row = (s) => ({ name: s.name, title: s.title, description: s.description, status: s.status, sha256: s.sha256, error: s.error, failures: s.failures, phrases: s.phrases, egress: s.egress })
  return {
    reset: () => { skills = fixtures(); log = [] },
    route(req, url, json, readBody) {
      if (url.pathname === '/__mock/skills/log') { json(200, log); return true }
      if (url.pathname === '/__mock/skills/reset') { skills = fixtures(); log = []; json(200, { ok: true }); return true }
      const m = url.pathname.match(/^\/api\/skills(?:\/([^/]+)(?:\/(approve|enable|disable))?)?$/)
      if (!m) return false
      const [, name, action] = m
      if (!name) { json(200, { skills: skills.map(row) }); return true }
      const s = skills.find((x) => x.name === decodeURIComponent(name))
      if (!s) { json(404, { error: 'no such skill' }); return true }
      if (req.method === 'GET' && !action) { json(200, s); return true }
      if (req.method === 'DELETE' && !action) { skills = skills.filter((x) => x !== s); log.push({ op: 'delete', name: s.name }); json(200, { ok: true }); return true }
      if (req.method !== 'POST') return false
      if (action === 'approve') {
        readBody((b) => {
          if (b.confirm_name !== s.name) return json(400, { error: "type the skill's name exactly to approve it" })
          if (s.status === 'invalid') return json(400, { error: `this skill cannot be approved: ${s.error}` })
          if (b.sha256 !== s.sha256) return json(409, { error: 'the skill changed since you reviewed it; review it again' })
          s.status = 'approved'; s.failures = 0
          log.push({ op: 'approve', name: s.name, sha256: b.sha256 })
          json(200, s)
        })
        return true
      }
      if (action === 'enable' || action === 'disable') {
        if (s.status !== 'approved' && s.status !== 'disabled') { json(400, { error: 'approve the skill first' }); return true }
        s.status = action === 'enable' ? 'approved' : 'disabled'
        log.push({ op: action, name: s.name })
        json(200, s)
        return true
      }
      return false
    },
  }
}
