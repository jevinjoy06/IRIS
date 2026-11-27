import { useApi } from '../lib/useApi'
import { factsByField, fmtMinutes, lectureRows } from '../lib/study'
import { ViewHeader, Col, Empty, ErrorNote, Chip } from './parts'

// Courses (NF-04): read-only. Facts come from syllabi the owner accepted; IRIS never edits them from here.
export default function CoursesView() {
  const res = useApi('/api/study/courses', { poll: 30000 })
  if (res.missing) return <Col><ViewHeader title="Courses" /><Empty title="This hub has no course data yet" body="Update the hub to use it." /></Col>
  const courses = res.data?.courses || []
  const week = res.data?.week
  return (
    <Col>
      <ViewHeader title="Courses" note="Courses and syllabus facts you accepted, plus this week's study time." />
      {res.error && <ErrorNote>{res.error}</ErrorNote>}
      {week && week.total_minutes > 0 && (
        <p className="mb-4 flex flex-wrap items-center gap-2 text-small text-tx-2" data-testid="week-total">
          This week: {fmtMinutes(week.total_minutes)}
          {Object.entries(week.minutes_by_course || {}).map(([c, m]) => <Chip key={c} tone="plain">{c} {fmtMinutes(m)}</Chip>)}
        </p>
      )}
      {courses.length === 0 && !res.loading ? (
        <Empty title="No courses yet" body={'Ask IRIS: "add my CS101 course" and hand it the syllabus.'} />
      ) : courses.map((c) => {
        const groups = factsByField(c.facts)
        const lectures = lectureRows(c)
        return (
          <article key={c.id} className="mb-3 rounded-card border border-[var(--line)] bg-ink-2 p-4" data-testid={`course-${c.code}`}>
            <h2 className="text-lead text-tx">{c.code}{c.name ? ` · ${c.name}` : ''}</h2>
            {groups.length === 0 ? (
              <p className="mt-1 text-small text-tx-3">No accepted syllabus facts yet.</p>
            ) : (
              <dl className="mt-2 space-y-1 text-small">
                {groups.map((f) => (
                  <div key={f.field} className="flex gap-3"><dt className="w-28 shrink-0 text-tx-3">{f.field}</dt><dd className="text-tx-2">{f.values.join('; ')}</dd></div>
                ))}
              </dl>
            )}
            <div className="mt-3 border-t border-[var(--line)] pt-2" data-testid={`lectures-${c.code}`}>
              <h3 className="text-small text-tx-3">Lectures</h3>
              {lectures.length === 0 ? (
                <p className="mt-1 text-small text-tx-3">{`Say "summarize my ${c.code} lecture" and give IRIS your notes; it only uses what you give it.`}</p>
              ) : (
                <ul className="mt-1 space-y-0.5 text-small text-tx-2">
                  {lectures.map((l, i) => <li key={i} className="flex gap-3"><span className="w-24 shrink-0 text-tx-3">{l.date}</span><span>{l.title}{l.lines ? ` · ${l.lines} points` : ''}</span></li>)}
                </ul>
              )}
            </div>
          </article>
        )
      })}
    </Col>
  )
}
