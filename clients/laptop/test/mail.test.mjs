// R2-03 M3: Mail view formatting. Thread text is third-party; these only pick and word.
import test from 'node:test'
import assert from 'node:assert/strict'
import { buckets, firstBucket, ageText, rowSummary, headline, providerLabel, labelText, canDiscard, draftTone } from '../src/lib/mail.js'

const DATA = {
  buckets: {
    urgent: [{ key: 'gmail:1', subject: 'Action required', sender: 'Bank', unread: true }],
    needs_reply: [{ key: 'graph:2', subject: 'Q?', sender: 'Dr. Lee', count: 3 }, { key: 'graph:3' }],
    fyi: [],
    bulk: [null, { nokey: true }, { key: 'gmail:9' }],
  },
}

test('buckets are fixed order and count only valid rows', () => {
  const b = buckets(DATA)
  assert.deepEqual(b.map((x) => [x.id, x.count]), [['urgent', 1], ['needs_reply', 2], ['fyi', 0], ['bulk', 1]])
  assert.deepEqual(buckets(null).map((x) => x.count), [0, 0, 0, 0])
  assert.deepEqual(buckets({ buckets: 'x' }).map((x) => x.count), [0, 0, 0, 0])
})

test('firstBucket prefers urgent, then needs a reply, then anything', () => {
  assert.equal(firstBucket(buckets(DATA)), 'urgent')
  assert.equal(firstBucket(buckets({ buckets: { needs_reply: [{ key: 'a' }] } })), 'needs_reply')
  assert.equal(firstBucket(buckets({ buckets: { bulk: [{ key: 'a' }] } })), 'bulk')
  assert.equal(firstBucket(buckets(null)), 'urgent')
})

test('headline words the counts', () => {
  assert.equal(headline(buckets(DATA)), '1 urgent, 2 need a reply')
  assert.equal(headline(buckets({ buckets: { needs_reply: [{ key: 'a' }] } })), '1 needs a reply')
  assert.equal(headline(buckets(null)), 'Nothing urgent')
})

test('rowSummary and ageText', () => {
  assert.equal(rowSummary({ sender: 'Dr. Lee', count: 3, unread: true, has_attachments: true }), 'From Dr. Lee, 3 messages, unread, attachment')
  assert.equal(rowSummary({}), 'From unknown')
  assert.equal(ageText(0.2), 'under an hour ago')
  assert.equal(ageText(5.9), '5 h ago')
  assert.equal(ageText(50), '2 d ago')
  assert.equal(ageText(undefined), '')
  assert.equal(ageText(-3), '')
})

test('labels and providers', () => {
  assert.equal(providerLabel('graph'), 'Outlook')
  assert.equal(providerLabel('x'), 'Mail')
  assert.equal(labelText('read_later'), 'Read later')
  assert.equal(labelText('delete everything'), '')
})

test('only an unsent draft can be discarded', () => {
  assert.equal(canDiscard({ id: 'a', status: 'draft' }), true)
  assert.equal(canDiscard({ id: 'a', status: 'sent' }), false)
  assert.equal(canDiscard({ id: 5, status: 'draft' }), false)
  assert.equal(draftTone('failed'), 'fail')
})
