// The Pane's words and drawing from fixed Run Record answers (tests/argo_ci_pane/fixtures). Each test reads
// what a person would read: texts and their order, never the markup around them.
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { fileURLToPath } from 'node:url'

const here = fileURLToPath(new URL('.', import.meta.url))
const PANE = new URL('../../run-record/pane/', import.meta.url)
const { pageView, answerView, boardView, reposView, detail, ago, dur } = await import(new URL('model.js', PANE))
const { renderPullRequest, renderBoard, renderRepos, renderError, esc } = await import(new URL('view.js', PANE))

const load = (name) => JSON.parse(readFileSync(`${here}/fixtures/${name}.json`, 'utf8'))
const NOW = '2026-11-08T12:12:00Z'
const head = () => load('head')
const text = (html) => html.replace(/<[^>]+>/g, ' ').replace(/&#39;/g, "'").replace(/\s+/g, ' ')
const entry = (h, check) => h.entries.find((e) => e.check === check)

test('groups run Failed, Waiting, Passed, Not needed and an empty group is left out', () => {
  const page = pageView(head(), NOW)
  assert.deepEqual(page.groups.map((g) => g.heading), ['Failed', 'Waiting', 'Passed', 'Not needed'])
  assert.deepEqual(page.groups.map((g) => g.rows.map((r) => r.title)), [
    ['Cluster and container safety', 'Licence check'],
    ['Container test', 'OpenBao server test', 'Routing check'],
    ['Secret scan', 'yaml-lint'],
    ['Fork check', 'Go tests', 'Old run'],
  ])
  const onlyPassed = head()
  onlyPassed.entries = onlyPassed.entries.filter((e) => e.state === 'Passed')
  assert.deepEqual(pageView(onlyPassed, NOW).groups.map((g) => g.heading), ['Passed'])
})

test('the page draws the groups in that order, under their headings', () => {
  const words = text(renderPullRequest(pageView(head(), NOW)))
  const at = ['Failed 2', 'Waiting 3', 'Passed 2', 'Not needed 3'].map((h) => words.indexOf(h))
  assert.ok(at.every((i) => i > 0) && at.every((i, n) => n === 0 || i > at[n - 1]), words)
})

test('the answer line says Not yet and names what is counting, in the glossary words', () => {
  const a = answerView(head())
  assert.equal(a.headline, 'Not yet')
  assert.equal(a.detail, 'One Check failed, one broke, one not offered, one queued, one still running.')
  assert.equal(a.tone, 'no')
  const two = head()
  two.merge_gate = { passed: false, counting: [{ check: 'a', state: 'Failed' }, { check: 'b', state: 'Running' }, { check: 'c', state: 'Running' }] }
  assert.equal(answerView(two).detail, 'One Check failed, two still running.')
  two.merge_gate.counting = [{ check: 'b', state: 'Running' }, { check: 'c', state: 'Running' }, { check: 'd', state: 'Queued' }]
  const waiting = answerView({ ...two, entries: [] })
  assert.equal(waiting.detail, 'One Check queued, two still running.')
  assert.equal(waiting.tone, 'warn')
})

test('a head with nothing counting says Can merge, and one with no Checks is not a pass', () => {
  const ok = head()
  ok.merge_gate = { passed: true, counting: [] }
  ok.time_to_feedback_seconds = 220
  const a = answerView(ok)
  assert.deepEqual([a.headline, a.tone, a.detail], ['Can merge', 'ok', 'Nothing is left counting. Time to feedback: 3m 40s.'])
  const none = { ...head(), merge_gate: null, entries: [] }
  assert.equal(answerView(none).headline, 'No Checks yet')
  assert.equal(answerView(none).tone, 'na')
})

test('chips count Failed, Broke, Queued or running and Report only, each jumping to its rows', () => {
  const chips = answerView(head()).chips
  assert.deepEqual(chips.map((c) => [c.label, c.count, c.jump]), [
    ['Failed', 1, 'failed'], ['Broke', 1, 'waiting'], ['Queued or running', 2, 'waiting'], ['Report only', 1, 'report-only'],
  ])
  const clean = head()
  clean.entries = clean.entries.filter((e) => e.state === 'Passed')
  assert.deepEqual(answerView(clean).chips, [])
})

test('each row opens in three layers: what it looks for, the plain paragraph and why, then the tool and log', () => {
  const row = pageView(head(), NOW).groups[0].rows[0]
  assert.equal(row.title, 'Cluster and container safety')
  assert.equal(row.keyNote, 'checkov')
  assert.equal(row.lookedFor, 'Looks for risky settings in Kubernetes and Docker files.')
  assert.match(row.plain, /^It reads your manifests and Dockerfiles/)
  assert.equal(row.whyHere, 'Repos like this one get it, because of the kind of files they hold.')
  assert.equal(row.deep.key, 'checkov')
  assert.equal(row.deep.logLink, 'https://logs.example.invalid/run-1/checkov?attempt=1')
  assert.deepEqual(row.deep.attempts, [{ attempt: 1, outcome: 'failed' }])
  const html = renderPullRequest(pageView(head(), NOW))
  for (const piece of ['What it looks for.', row.lookedFor, row.plain, row.whyHere, 'Tool, script and log', 'Check key', 'Run log']) {
    assert.ok(text(html).includes(piece.replace(/'/g, "'")), piece)
  }
})

test('every row carries its Band, from the Entry or else from its Ring, and says so when it has neither', () => {
  const page = pageView(head(), NOW)
  const bands = Object.fromEntries(page.groups.flatMap((g) => g.rows).map((r) => [r.check, r.bandWord]))
  assert.equal(bands.checkov, 'repos like this one')
  assert.equal(bands['secret-scan'], 'every repo')
  assert.equal(bands['openbao-server'], 'this repo only')
  assert.equal(bands['yaml-lint'], 'repos like this one') // sent with a Ring, no Band
  const bare = head()
  Object.assign(entry(bare, 'yaml-lint'), { ring: null, band: null })
  const row = pageView(bare, NOW).groups.flatMap((g) => g.rows).find((r) => r.check === 'yaml-lint')
  assert.equal(row.bandWord, 'Band not recorded')
  assert.match(text(renderPullRequest(pageView(bare, NOW))), /Band not recorded/)
})

test('an Entry with no name shows its key and a visible "no description yet" tag, and says so in layer two', () => {
  const row = pageView(head(), NOW).groups.flatMap((g) => g.rows).find((r) => r.check === 'yaml-lint')
  assert.deepEqual([row.title, row.undescribed, row.keyNote], ['yaml-lint', true, null])
  assert.equal(row.plain, 'Nobody has written a description for this Check yet.')
  const html = renderPullRequest(pageView(head(), NOW))
  assert.equal((html.match(/no description yet/g) || []).length, 1)
})

test('a Queued row says why, where and for how long; a Running row says how long and where', () => {
  const h = head()
  assert.equal(detail(entry(h, 'openbao-server'), NOW), 'Queued 4m 41s on the VM Lane: waiting for a free VM slot')
  assert.equal(detail(entry(h, 'container-test'), NOW), 'Running 5m 30s on pull-host-1')
})

test('a Skipped row names its Skip Reason, a Not Offered row says why and that it still counts, a Stopped row says why', () => {
  const h = head()
  assert.equal(detail(entry(h, 'go-test'), NOW), 'Skipped: no file changed under this Check’s paths')
  assert.equal(detail(entry(h, 'fork-check'), NOW),
    'Not offered: pull requests from forks are not run. CI made nothing to run, and this still counts against merging.')
  assert.equal(detail(entry(h, 'old-run'), NOW), 'Stopped: a newer commit replaced this one')
})

test('finished rows say how long they took, where and how long they waited to start; a Report Only failure is marked', () => {
  const h = head()
  assert.equal(detail(entry(h, 'checkov'), NOW), 'Failed in 1m 06s on the Plain Lane, started after 2s: 2 findings')
  assert.equal(detail(entry(h, 'license-scan'), NOW),
    'Failed in 17s on the Plain Lane, started after 1s: no LICENSE found. Report only: GitHub shows success and merging does not wait for it')
  assert.equal(detail(entry(h, 'router-check'), NOW), 'Broke in 1s on the Plain Lane, started after 3s: the router died. CI itself broke, not the Check')
  const report = pageView(h, NOW).groups[0].rows[1]
  assert.deepEqual([report.reportOnly, report.tone], [true, 'warn'])
  assert.match(text(renderPullRequest(pageView(h, NOW))), /Licence check .*report only/)
})

test('the title is the plain title, the Git title is small print, and a head with no plain title shows the Git title in full', () => {
  const page = pageView(head(), NOW)
  assert.equal(page.title, 'Fix the retry loop so a slow server does not hang the build')
  assert.equal(page.gitTitle, 'fix: bound retry loop (#7)')
  assert.match(text(renderPullRequest(page)), /Git title: fix: bound retry loop \(#7\)/)
  const fallback = head()
  Object.assign(fallback, { title: fallback.git_title, blurb: null }) // what the Run Record sends without a plain title
  const view = pageView(fallback, NOW)
  assert.deepEqual([view.title, view.gitTitle, view.blurb], ['fix: bound retry loop (#7)', null, null])
  assert.doesNotMatch(renderPullRequest(view), /Git title:/)
  assert.doesNotMatch(renderPullRequest(view), /class="blurb"/)
})

test('words from the Run Record are escaped and only web links are drawn as links', () => {
  const h = head()
  Object.assign(entry(h, 'secret-scan'), { name: '<img src=x onerror=alert(1)>', log_link: 'javascript:alert(1)' })
  h.title = '"><script>alert(2)</script>'
  const html = renderPullRequest(pageView(h, NOW))
  assert.doesNotMatch(html, /<img|<script/)
  assert.doesNotMatch(html, /javascript:/)
  assert.equal(esc(`a&b<c>"d'`), 'a&amp;b&lt;c&gt;&quot;d&#39;')
})

test('times are said in short words', () => {
  assert.deepEqual([dur(5), dur(66), dur(3600), dur(3725)], ['5s', '1m 06s', '1h 00m', '1h 02m'])
  assert.deepEqual([ago('2026-11-08T12:11:55Z', NOW), ago('2026-11-08T12:11:00Z', NOW), ago('2026-11-08T10:00:00Z', NOW)], ['just now', '1m ago', '2h ago'])
})

test('the board has a row per open pull request, a column per Band and a dot and a word in each cell', () => {
  const vm = boardView(load('board'))
  assert.deepEqual(vm.columns.map((c) => c.label), ['every repo', 'repos like this one', 'this repo only'])
  assert.deepEqual(vm.rows.map((r) => [r.pr, r.cells.map((c) => c.word)]), [
    [7, ['Failed (report only)', 'Failed', 'Queued']],
    [9, ['Passed', 'none', 'Running']],
  ])
  assert.deepEqual(vm.rows[0].cells.map((c) => c.tone), ['warn', 'no', 'warn'])
  assert.equal(vm.rows[1].cells[1].tone, 'na') // none is neutral, never red
})

test('a press on a board row opens its page, and a press on a cell opens it at that Band', () => {
  const html = renderBoard(boardView(load('board')), 'Checked just now')
  const links = [...html.matchAll(/href="([^"]+)"/g)].map((m) => m[1])
  const a = 'a'.repeat(40)
  assert.ok(links.includes(`#/pr/octo-org/octo-repo/7/${a}`))
  assert.ok(links.includes(`#/pr/octo-org/octo-repo/7/${a}?band=every%20repo`))
  assert.ok(links.includes(`#/pr/octo-org/octo-repo/9/${'b'.repeat(40)}?band=this%20repo%20only`))
  assert.match(text(html), /Fix the retry loop .* #7 .*Failed \(report only\).*Failed.*Queued/)
})

test('checks with no Band get a column of their own only when some pull request has them', () => {
  const b = load('board')
  assert.equal(boardView(b).columns.length, 3)
  b.pulls[0].unplaced = { state: 'Failed', count: 1, report_only: false }
  const vm = boardView(b)
  assert.equal(vm.columns[3].label, 'Band not recorded')
  assert.deepEqual(vm.rows.map((r) => r.cells[3].word), ['Failed', 'none'])
})

test('an empty board says so in words', () => {
  const html = renderBoard(boardView({ repo: 'octo-org/octo-repo', bands: load('board').bands, pulls: [] }), 'Checked just now')
  assert.match(text(html), /no open pull requests/)
})

test('the Repos and Rings tab has a Repo Row per watched repo with its Type and where it came from', () => {
  const vm = reposView(load('repos'))
  assert.deepEqual(vm.rows.map((r) => [r.repo, r.types, r.source]), [
    ['octo-org/octo-repo', 'docker, go', 'detected'],
    ['octo-org/bare', 'no type', null],
    ['octo-org/web', 'node', 'ci-type'],
  ])
})

test('a Ring Cell says three counts, or none (neutral), or no type, none apply', () => {
  const vm = reposView(load('repos'))
  const texts = (repo) => vm.rows.find((r) => r.repo === repo).cells.map((c) => c.text)
  assert.deepEqual(texts('octo-org/octo-repo'), ['2 apply · 2 ran · 1 report only', '3 apply · 2 ran · 0 report only', 'none'])
  assert.deepEqual(texts('octo-org/bare'), ['2 apply · 0 ran · 0 report only', 'no type, none apply', '1 apply · 1 ran · 0 report only'])
  assert.ok(vm.rows[0].cells[2].neutral)
  assert.match(renderRepos(vm, 'Checked just now'), /class="na-t"><span class="n">none<\/span>/)
  assert.doesNotMatch(renderRepos(vm, 'x'), /class="dot no"/)
})

test('unwatched repos are listed apart, collapsed, with their reason and no cells', () => {
  const vm = reposView(load('repos'))
  assert.deepEqual(vm.unwatched, [{ repo: 'octo-org/old', reason: 'archived' }, { repo: 'octo-org/scratch', reason: 'a throwaway repo' }])
  const html = renderRepos(vm, 'x')
  assert.match(html, /<details class="unwatched">/)
  assert.doesNotMatch(html, /<details class="unwatched" open/)
  assert.ok(html.indexOf('unwatched') > html.indexOf('octo-org/web'))
})

test('before any snapshot arrives the tab says so', () => {
  const vm = reposView({ taken_at: null, bands: load('repos').bands, repos: [], unwatched: [] })
  assert.match(text(renderRepos(vm, 'x')), /No repos snapshot has arrived yet/)
})

test('an unreachable Run Record is said in words, with merging not affected', () => {
  const html = renderError({ headline: 'The Run Record can’t be reached', detail: 'Merging is not affected: GitHub decides that, not this page.' }, 'octo-org/octo-repo')
  assert.match(text(html), /can\u2019t be reached.*Merging is not affected/)
})
