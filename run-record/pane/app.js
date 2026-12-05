// The Pane's page: reads the Run Record over the same origin and draws what model.js and view.js say.
// The Run Record or this page being down never blocks a merge (the Merge Gate is a GitHub Status), so
// a failed read says so in words and nothing else.
import { ago, boardView, pageView, reposView } from './model.js'
import { renderBoard, renderError, renderPullRequest, renderRepos } from './view.js'

const root = document.getElementById('root')
const toast = document.getElementById('toast')
let checkedAt = Date.now()
let toastTimer

async function read(path) {
  const r = await fetch(path, { headers: { Accept: 'application/json' }, cache: 'no-store' })
  if (!r.ok) throw new Error(`The Run Record answered ${r.status}`)
  return r.json()
}

const iso = (ms = Date.now()) => new Date(ms).toISOString()
const checkedWords = () => `Checked ${ago(iso(checkedAt), iso()) || 'just now'}`

// #/repos, #/repo/<owner>/<name>, #/pr/<owner>/<name>/<n>[/<head>][?band=<band>] (README.md, "The Pane")
function parse() {
  const [path, query = ''] = location.hash.replace(/^#\/?/, '').split('?')
  // A link may carry the repo's slash as %2F; either way the parts are kind, owner, name, pr and head.
  const parts = decodeURIComponent(path).split('/').filter(Boolean)
  return { parts, band: new URLSearchParams(query).get('band') }
}

async function headFor(repo, pr, given) {
  if (given) return given
  const board = await read(`v1/board?repo=${encodeURIComponent(repo)}&days=3650`)
  const found = board.pulls.find((p) => String(p.pr) === String(pr))
  if (!found) throw Object.assign(new Error('unknown'), { unknown: true })
  return found.head
}

// The repo named by the current link, or null (a malformed link is the error page's business, not another error).
function linkRepo() {
  try {
    const { parts } = parse()
    return parts[1] && parts[2] ? `${parts[1]}/${parts[2]}` : null
  } catch {
    return null
  }
}

let generation = 0

// What the page for the current link says, read from the Run Record: its HTML, title and a step to run once drawn.
async function build() {
  const { parts, band } = parse()
  const [kind, owner, name, pr, given] = parts
  const repo = owner && name ? `${owner}/${name}` : null
  if (kind === 'pr' && repo && pr) {
    const head = await headFor(repo, pr, given)
    const answer = await read(`v1/entries?repo=${encodeURIComponent(repo)}&pr=${encodeURIComponent(pr)}&head=${encodeURIComponent(head)}`)
    return {
      html: renderPullRequest(pageView(answer, iso())),
      title: `${answer.title || `#${pr}`} \u00b7 Argo CI`,
      after: () => band && scrollTo(`.chk[data-band="${CSS.escape(band)}"]`),
    }
  }
  if (kind === 'repo' && repo) {
    const board = await read(`v1/board?repo=${encodeURIComponent(repo)}`)
    return { html: renderBoard(boardView(board), checkedWords()), title: `${repo} \u00b7 Argo CI` }
  }
  return { html: renderRepos(reposView(await read('v1/repos')), checkedWords()), title: 'Repos and Rings \u00b7 Argo CI' }
}

async function draw() {
  // Only the newest draw may touch the page: an older one still waiting for the Run Record is dropped.
  const mine = ++generation
  let page
  try {
    page = await build()
  } catch (err) {
    page = {
      html: renderError(
        err.unknown
          ? { headline: 'Not known here', detail: 'The Run Record has no recent record of that pull request.' }
          : { headline: 'The Run Record can\u2019t be reached', detail: 'Merging is not affected: GitHub decides that, not this page. Try Check again in a moment.' },
        linkRepo(),
      ),
    }
  }
  if (mine !== generation) return
  root.innerHTML = page.html
  if (page.title) document.title = page.title
  checkedAt = Date.now()
  tick()
  page.after?.()
}

function scrollTo(selector) {
  const el = root.querySelector(selector)
  if (!el) return
  el.scrollIntoView({ block: 'start' })
  el.querySelector('summary')?.focus({ preventScroll: true })
}

function say(text) {
  toast.textContent = text
  toast.classList.add('on')
  clearTimeout(toastTimer)
  toastTimer = setTimeout(() => toast.classList.remove('on'), 2200)
}

function tick() {
  const el = document.getElementById('checked')
  if (el) el.textContent = checkedWords()
}

root.addEventListener('click', async (ev) => {
  const again = ev.target.closest('[data-act="again"]')
  if (again) {
    again.disabled = true
    await draw()
    say('Checked again')
    return
  }
  const jump = ev.target.closest('[data-jump]')
  if (jump) {
    const to = jump.dataset.jump
    scrollTo(to === 'report-only' ? '.chk[data-report-only]' : `[data-group="${CSS.escape(to)}"]`)
  }
})

addEventListener('hashchange', draw)
setInterval(tick, 15000)
draw()
