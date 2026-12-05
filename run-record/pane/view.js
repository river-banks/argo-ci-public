// The Pane's HTML, drawn from model.js's views. Pure strings: every word that came from the Run Record
// goes through esc(), and a link is drawn only if model.js passed it as a web link.

export const esc = (s) =>
  String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c])

const dot = (tone) => `<span class="dot ${tone}" aria-hidden="true"></span>`

export const prLink = (repo, pr, head) => `#/pr/${repo}/${pr}${head ? `/${head}` : ''}`
export const repoLink = (repo) => `#/repo/${repo}`

function titlebar(repo, checked, tabs) {
  return (
    `<header class="titlebar"><span class="logo" aria-hidden="true">CI</span><span>${esc(repo || 'Argo CI')}</span>` +
    `<span class="sp" id="checked">${esc(checked)}</span>` +
    `<button class="tb" type="button" data-act="again">Check again</button></header>` +
    (tabs ? `<nav class="tabs" aria-label="Pages">${tabs}</nav>` : '')
  )
}

export function tabsFor(repo, current) {
  const tab = (href, label, key) =>
    `<a href="${esc(href)}"${key === current ? ' aria-current="page"' : ''}>${esc(label)}</a>`
  return (repo ? tab(repoLink(repo), 'Pull requests', 'repo') : '') + tab('#/repos', 'Repos and Rings', 'repos')
}

function answer(a) {
  const chips = a.chips
    .map(
      (c) =>
        `<button class="prob" type="button" data-jump="${esc(c.jump)}"><span class="dot ${c.key === 'failed' || c.key === 'broke' ? 'no' : 'warn'}" aria-hidden="true"></span>` +
        `<b>${c.count}</b> <span>${esc(c.label)}</span></button>`,
    )
    .join('')
  return (
    `<section class="answer ${a.tone}" aria-label="Answer"><span class="mark" aria-hidden="true">${esc(a.mark)}</span>` +
    `<div><h2>${esc(a.headline)}</h2><p>${esc(a.detail)}</p>${chips ? `<div class="probs">${chips}</div>` : ''}</div></section>`
  )
}

function row(r) {
  const tag = r.undescribed ? ' <span class="tag">no description yet</span>' : ''
  const report = r.reportOnly ? ' <span class="tag">report only</span>' : ''
  const key = r.keyNote ? `<span class="key">${esc(r.keyNote)}</span>` : ''
  const deep = r.deep
  const facts = [
    ['Check key', deep.key], ['Ring', deep.ring], ['Lane', deep.lane], ['Host', deep.host], ['Run', deep.run],
    ['Attempts', deep.attempts.length ? deep.attempts.map((a) => `${a.attempt}: ${a.outcome}`).join(', ') : null],
  ]
    .filter(([, v]) => v)
    .map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`)
    .join('')
  const log = deep.logLink
    ? `<a class="btn" href="${esc(deep.logLink)}" rel="noreferrer">Run log</a>`
    : '<span class="why">No run log link is set up.</span>'
  return (
    `<li class="chk" data-check="${esc(r.check)}" data-band="${esc(r.band || '')}"${r.reportOnly ? ' data-report-only="true"' : ''}>` +
    `<details class="layer"><summary><span class="line1">${dot(r.tone)}<b>${esc(r.title)}</b>${tag}${report}</span>` +
    `<span class="state-w ${r.tone}-t">${esc(r.state)}</span>` +
    `<span class="line2">${esc(r.detail)}</span>` +
    `<span class="line3"><span class="band">${esc(r.bandWord)}</span>${key}</span></summary>` +
    `<div class="more">${r.lookedFor ? `<p class="looks"><b>What it looks for.</b> ${esc(r.lookedFor)}</p>` : ''}` +
    `<p>${esc(r.plain)}</p><p class="why">${esc(r.whyHere)}</p>` +
    `<details class="deeper"><summary>Tool, script and log</summary><dl>${facts}</dl>${log}</details></div></details></li>`
  )
}

export function renderPullRequest(vm) {
  const groups = vm.groups
    .map(
      (g) =>
        `<section class="grp-sec" id="g-${esc(g.key)}" data-group="${esc(g.key)}" aria-labelledby="h-${esc(g.key)}">` +
        `<h3 class="sec" id="h-${esc(g.key)}">${esc(g.heading)} <small>${g.count}</small></h3><ul class="rows">${g.rows.map(row).join('')}</ul></section>`,
    )
    .join('')
  return (
    titlebar(vm.repo, vm.checked, tabsFor(vm.repo, 'pr')) +
    `<section class="head"><h1>${esc(vm.title)}</h1>${vm.blurb ? `<p class="blurb">${esc(vm.blurb)}</p>` : ''}` +
    `<p class="why">${vm.gitTitle ? `Git title: ${esc(vm.gitTitle)} · ` : ''}${esc(vm.repo)} #${vm.pr}</p></section>` +
    answer(vm.answer) +
    (groups || '<p class="pad why">The Run Record has no Checks for this commit yet.</p>')
  )
}

export function renderBoard(vm, checked) {
  const head = vm.columns.map((c) => `<th scope="col"><b>${esc(c.label)}</b></th>`).join('')
  const rows = vm.rows
    .map(
      (r) =>
        `<tr data-pr="${r.pr}"><th scope="row"><a class="rowlink" href="${esc(prLink(vm.repo, r.pr, r.head))}">${esc(r.title)}<span class="why"> #${r.pr}</span></a></th>` +
        r.cells
          .map(
            (c) =>
              `<td><a class="state" href="${esc(prLink(vm.repo, r.pr, r.head))}?band=${encodeURIComponent(c.band)}" aria-label="${esc(`${r.title}, ${c.band}: ${c.word}`)}">` +
              `${dot(c.tone)}<span class="${c.tone}-t">${esc(c.word)}</span></a></td>`,
          )
          .join('') +
        '</tr>',
    )
    .join('')
  return (
    titlebar(vm.repo, checked, tabsFor(vm.repo, 'repo')) +
    `<h1 class="sec">Open pull requests</h1>` +
    (vm.rows.length
      ? `<table class="board board3"><thead><tr><td></td>${head}</tr></thead><tbody>${rows}</tbody></table>`
      : '<p class="pad why">The Run Record knows of no open pull requests for this repo.</p>')
  )
}

export function renderRepos(vm, checked) {
  if (vm.empty) {
    return (
      titlebar('Repos and Rings', checked, tabsFor(null, 'repos')) +
      '<p class="pad why">No repos snapshot has arrived yet. The weekly CI estate job sends one.</p>'
    )
  }
  const head = vm.bands.map((b) => `<th scope="col"><b>${esc(b)}</b></th>`).join('')
  const rows = vm.rows
    .map(
      (r) =>
        `<tr><th scope="row"><a class="rowlink" href="${esc(repoLink(r.repo))}">${esc(r.repo)}</a>` +
        `<span class="why">${esc(r.types)}${r.source ? ` (${esc(r.source)})` : ''}</span></th>` +
        r.cells.map((c) => `<td class="${c.neutral ? 'na-t' : ''}">${c.text.split(' \u00b7 ').map((n) => `<span class="n">${esc(n)}</span>`).join('')}</td>`).join('') +
        '</tr>',
    )
    .join('')
  const unwatched = vm.unwatched.length
    ? `<details class="unwatched"><summary>${vm.unwatched.length} unwatched ${vm.unwatched.length === 1 ? 'repo' : 'repos'}</summary><ul>` +
      vm.unwatched.map((u) => `<li><span class="na-t">${esc(u.repo)}</span> <span class="why">${esc(u.reason)}</span></li>`).join('') +
      '</ul></details>'
    : ''
  return (
    titlebar('Repos and Rings', checked, tabsFor(null, 'repos')) +
    `<h1 class="sec">Watched repos <small class="why">snapshot of ${esc(vm.takenAt.slice(0, 10))}</small></h1>` +
    `<div class="tbl"><table class="board rings"><thead><tr><td></td>${head}</tr></thead><tbody>${rows}</tbody></table></div>` +
    unwatched
  )
}

export function renderError(message, repo) {
  return (
    titlebar(repo, 'Not checked', null) +
    `<section class="answer na"><span class="mark" aria-hidden="true">?</span><div><h1>${esc(message.headline)}</h1><p>${esc(message.detail)}</p></div></section>`
  )
}

