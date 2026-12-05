// What the Pane says, worked out from the Run Record's answers (README.md, "Read API").
// Pure functions: no page, no clock (callers pass `now`), nothing made up. Anything not in an
// answer is left out or said to be missing.

export const GROUPS = [
  { key: 'failed', heading: 'Failed', states: ['Failed'] },
  { key: 'waiting', heading: 'Waiting', states: ['Queued', 'Running', 'Broke'] },
  { key: 'passed', heading: 'Passed', states: ['Passed'] },
  { key: 'not-needed', heading: 'Not needed', states: ['Skipped', 'Not Offered', 'Stopped'] },
]

// The status colours are a dot and a word: ok (green), warn (amber), no (red), na (grey).
const TONE = {
  Passed: 'ok', Failed: 'no', Broke: 'no', Queued: 'warn', Running: 'warn',
  Skipped: 'na', Stopped: 'na', 'Not Offered': 'warn', none: 'na',
}

// Words for the reason codes (GLOSSARY.md: Queued Reasons, Skip Reasons, Not Offered reasons, Stopped reasons).
const WHY = {
  poller_pending: 'CI has not picked it up yet',
  no_run_slot: 'waiting for a free run slot',
  no_vm_slot: 'waiting for a free VM slot',
  agent_unclaimed: "the host's Agent has not claimed it yet",
  no_changed_file: 'no file changed under this Check’s paths',
  lane_off_report_only: 'its Lane is off and the Check is report only',
  no_check_of_type: 'this repo has no Check of that Type',
  covered_by_repo_check: 'the repo’s own Check covers it on a pull request',
  fork_pr: 'pull requests from forks are not run',
  past_first_100: 'CI only looks at the first 100 open pull requests',
  repo_not_watched: 'this repo is not watched',
  newer_commit: 'a newer commit replaced this one',
  pr_closed: 'the pull request was closed',
  hung: 'it hung and was stopped',
  preempted: 'more urgent work took its place',
  quarantined: 'the Check is quarantined',
  pod_fault: 'its pod failed, not the Check',
}
const LANES = { plain: 'the Plain Lane', sandbox: 'the Sandbox Lane', vm: 'the VM Lane' }

// Why a repo gets a Check, by Band (GLOSSARY.md, Band).
const BAND_WHY = {
  'every repo': 'Every Watched Repo gets this Check, by policy; no repo can drop it.',
  'repos like this one': 'Repos like this one get it, because of the kind of files they hold.',
  'this repo only': 'This repo’s own rules add it; no other repo gets it.',
}
const RING_BAND = { org: 'every repo', type: 'repos like this one', shared: 'repos like this one', repo: 'this repo only' }
export const BANDS = ['every repo', 'repos like this one', 'this repo only']
const UNWATCHED = {
  archived: 'archived',
  no_checks: 'no Checks for it',
  throwaway: 'a throwaway repo',
  not_visible: 'the CI App cannot see it',
}

const NUMBERS = ['no', 'one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight', 'nine', 'ten']
export const num = (n) => (n < NUMBERS.length ? NUMBERS[n] : String(n))
const cap = (s) => s.charAt(0).toUpperCase() + s.slice(1)

export function dur(seconds) {
  const s = Math.max(0, Math.round(seconds))
  if (s < 60) return `${s}s`
  const m = Math.floor(s / 60)
  if (m < 60) return `${m}m ${String(s % 60).padStart(2, '0')}s`
  return `${Math.floor(m / 60)}h ${String(m % 60).padStart(2, '0')}m`
}

const secondsSince = (iso, now) => (Date.parse(now) - Date.parse(iso)) / 1000

export function ago(iso, now) {
  if (!iso) return null
  const s = secondsSince(iso, now)
  if (s < 10) return 'just now'
  if (s < 60) return `${Math.round(s)}s ago`
  if (s < 3600) return `${Math.floor(s / 60)}m ago`
  return `${Math.floor(s / 3600)}h ago`
}

export const bandOf = (e) => (BANDS.includes(e.band) ? e.band : RING_BAND[e.ring] || null)
const failedCounts = (e) => e.state === 'Failed' && !e.report_only
const reportOnly = (e) => e.state === 'Failed' && e.report_only === true

const where = (e) => e.host || LANES[e.lane] || e.lane || null
const why = (e) => WHY[e.reason?.code] || e.reason?.text || ''

/** The one line under a row's title: what happened, where and for how long. */
export function detail(e, now) {
  const at = where(e)
  const on = at ? ` on ${at}` : ''
  switch (e.state) {
    case 'Queued': {
      const waited = e.queued_at ? ` ${dur(secondsSince(e.queued_at, now))}` : ''
      return `Queued${waited}${on}${why(e) ? `: ${why(e)}` : ''}`
    }
    case 'Running':
      return `Running${e.started_at ? ` ${dur(secondsSince(e.started_at, now))}` : ''}${on}`
    case 'Skipped':
      return `Skipped: ${why(e) || 'no reason recorded'}`
    case 'Not Offered':
      return `Not offered: ${why(e) || 'no reason recorded'}. CI made nothing to run, and this still counts against merging.`
    case 'Stopped':
      return `Stopped: ${why(e) || 'no reason recorded'}`
    default: {
      const took = e.started_at && e.finished_at ? ` in ${dur(secondsSince(e.started_at, e.finished_at))}` : ''
      const started = e.time_to_start_seconds != null ? `, started after ${dur(e.time_to_start_seconds)}` : ''
      const note = e.state === 'Broke' && e.reason?.text ? `: ${e.reason.text}. CI itself broke, not the Check` : e.state === 'Failed' && e.reason?.text ? `: ${e.reason.text}` : ''
      const report = reportOnly(e) ? '. Report only: GitHub shows success and merging does not wait for it' : ''
      return `${e.state}${took}${on}${started}${note}${report}`
    }
  }
}

/** A row of the Pull Request Page. */
export function rowView(e, now) {
  const named = Boolean(e.name)
  const band = bandOf(e)
  return {
    check: e.check,
    title: named ? e.name : e.check,
    keyNote: named ? e.check : null,
    undescribed: !named,
    state: e.state,
    tone: e.state === 'Failed' && e.report_only ? 'warn' : TONE[e.state] || 'na',
    reportOnly: reportOnly(e),
    detail: detail(e, now),
    band,
    bandWord: band || 'Band not recorded',
    lookedFor: e.looks_for || null,
    plain: e.plain || 'Nobody has written a description for this Check yet.',
    whyHere: band ? BAND_WHY[band] : 'The Run Record has no Band for this Check.',
    deep: {
      key: e.check,
      ring: e.ring || null,
      lane: e.lane || null,
      host: e.host || null,
      run: e.run || null,
      attempts: (e.attempts || []).map((a) => ({ attempt: a.attempt, outcome: a.outcome || 'not finished' })),
      logLink: safeLink(e.log_link),
    },
  }
}

/** Only web links are ever drawn as links. */
export function safeLink(link) {
  return typeof link === 'string' && /^https?:\/\//i.test(link) ? link : null
}

function countingPhrase(counting) {
  const order = ['Failed', 'Broke', 'Not Offered', 'Queued', 'Running']
  const verb = { Failed: 'failed', Broke: 'broke', 'Not Offered': 'not offered', Queued: 'queued', Running: 'still running' }
  const n = {}
  for (const c of counting) n[c.state] = (n[c.state] || 0) + 1
  return order
    .filter((s) => n[s])
    .map((s, i) => `${i === 0 ? `${num(n[s])} ${n[s] === 1 ? 'Check' : 'Checks'}` : num(n[s])} ${verb[s]}`)
    .join(', ')
}

/** The Answer Line: a badge, one sentence from the Merge Gate and the chips of what needs the reader. */
export function answerView(head) {
  const entries = head.entries || []
  const gate = head.merge_gate
  const chips = []
  const add = (key, label, list, jump) => list.length && chips.push({ key, label, count: list.length, jump })
  add('failed', 'Failed', entries.filter(failedCounts), 'failed')
  add('broke', 'Broke', entries.filter((e) => e.state === 'Broke'), 'waiting')
  add('waiting', 'Queued or running', entries.filter((e) => e.state === 'Queued' || e.state === 'Running'), 'waiting')
  add('report-only', 'Report only', entries.filter(reportOnly), 'report-only')
  const feedback = head.time_to_feedback_seconds != null ? ` Time to feedback: ${dur(head.time_to_feedback_seconds)}.` : ''
  if (!gate) return { tone: 'na', mark: '?', headline: 'No Checks yet', detail: 'The Run Record has no Checks for this commit yet.', chips }
  if (gate.passed) return { tone: 'ok', mark: '✓', headline: 'Can merge', detail: `Nothing is left counting.${feedback}`, chips }
  const tone = entries.some((e) => failedCounts(e) || e.state === 'Broke') ? 'no' : 'warn'
  return { tone, mark: tone === 'no' ? '×' : '!', headline: 'Not yet', detail: `${cap(countingPhrase(gate.counting))}.`, chips }
}

const FAILED_FIRST = (a, b) => Number(reportOnly(a)) - Number(reportOnly(b)) || (a.name || a.check).localeCompare(b.name || b.check)

/** The whole Pull Request Page as data. */
export function pageView(head, now) {
  const entries = head.entries || []
  const groups = GROUPS.map((g) => {
    const rows = entries.filter((e) => g.states.includes(e.state)).sort(FAILED_FIRST).map((e) => rowView(e, now))
    return { key: g.key, heading: g.heading, count: rows.length, rows }
  }).filter((g) => g.count)
  const title = head.title || head.git_title || ''
  return {
    repo: head.repo,
    pr: head.pr,
    head: head.head,
    title,
    blurb: head.blurb || null,
    gitTitle: head.git_title && head.git_title !== title ? head.git_title : null,
    answer: answerView(head),
    groups,
    checked: 'Checked just now',
  }
}

/** One board cell: its dot tone and word. */
export function cellView(cell) {
  const word = cell.state === 'Failed' && cell.report_only ? 'Failed (report only)' : cell.state
  const tone = cell.state === 'Failed' && cell.report_only ? 'warn' : TONE[cell.state] || 'na'
  return { tone, word, count: cell.count }
}

/** The Repo Page: a row per open pull request, a column per Band (and one for Checks with no Band, when any). */
export function boardView(board) {
  const unplaced = board.pulls.some((p) => p.unplaced)
  const columns = board.bands.map((b) => ({ key: b, label: b })).concat(unplaced ? [{ key: 'unplaced', label: 'Band not recorded' }] : [])
  return {
    repo: board.repo,
    columns,
    rows: board.pulls.map((p) => ({
      pr: p.pr,
      head: p.head,
      title: p.title || `Pull request ${p.pr}`,
      cells: columns.map((c) => ({ band: c.key, ...cellView(c.key === 'unplaced' ? p.unplaced || { state: 'none', count: 0 } : p.bands[c.key]) })),
    })),
  }
}

/** The Repos and Rings tab. */
export function reposView(table) {
  const cell = (c) => {
    if (c.applies === 0) return { text: c.note || 'none', neutral: true }
    return { text: `${c.applies} apply · ${c.ran} ran · ${c.report_only} report only`, neutral: false }
  }
  return {
    bands: table.bands,
    empty: table.taken_at === null,
    takenAt: table.taken_at,
    rows: table.repos.map((r) => ({
      repo: r.repo,
      types: r.types.length ? r.types.join(', ') : 'no type',
      source: r.types.length ? r.type_source || null : null,
      cells: table.bands.map((b) => ({ band: b, ...cell(r.cells[b]) })),
    })),
    unwatched: table.unwatched.map((u) => ({ repo: u.repo, reason: UNWATCHED[u.reason] || u.reason })),
  }
}
