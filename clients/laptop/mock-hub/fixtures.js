// Long-reply fixtures for UI work. Send "fixture:<name>" as the message to the mock hub.
const LOREM = 'The quarterly numbers look healthy overall, but there are three things worth knowing before the call. First, revenue grew faster than planned in the second half, which pulled several renewals forward. Second, the contractor spend is now the largest single line, and two of the invoices have no purchase order attached. Third, the forecast assumes the Lisbon office opens in March, which is not confirmed yet. '
const FENCE = '```'
module.exports = {
  long: LOREM.repeat(4).slice(0, 1500),
  code: [
    'Here is the script that does it:', '',
    FENCE + 'python',
    'import os, sys',
    'for root, dirs, files in os.walk(sys.argv[1]):',
    '    for name in files:',
    '        path = os.path.join(root, name)',
    '        if os.path.getsize(path) > 100 * 1024 * 1024: print(path, "a_really_long_unbroken_identifier_that_will_not_wrap_' + 'x'.repeat(80) + '")',
    FENCE, '', 'Run it from the folder you want to scan.',
  ].join('\n'),
  url: 'You can read the full write-up at https://example.com/reports/2026/q3/finance/budget-review/very/long/path/segments/that/keep/going/and/going/index.html?utm_source=newsletter&utm_medium=email&utm_campaign=q3-budget-review-final-v4&session=abcdefghijklmnopqrstuvwxyz0123456789abcdefghijklmnopqrstuvwxyz and the raw file lives at C:\Users\example\Documents\Finance\Q3\Budget_Review_Final_v4_with_comments_and_tracked_changes.xlsx today.',
  table: [
    'Here is the breakdown:', '',
    '| Region | Revenue | Spend | Notes |', '|---|---|---|---|',
    '| North America | 4,210,000 | 3,100,000 | Two renewals pulled forward from Q4 |',
    '| Europe | 2,980,000 | 2,450,000 | Lisbon office not yet confirmed |',
    '| Asia Pacific | 1,640,000 | 1,720,000 | Contractor spend above plan |',
    '', 'Let me know if you want it as a spreadsheet.',
  ].join('\n'),
  error: null, slow: null,
}
