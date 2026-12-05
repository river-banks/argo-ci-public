// The Pane in a phone-width browser, against the real static files and a stub Run Record that answers from
// fixtures: the presses do what the words promise, nothing scrolls sideways, and axe-core finds nothing to
// fix, in the light and the dark look. Needs Playwright (Chromium) and axe-core (run.sh installs it).
const http = require('node:http')
const fs = require('node:fs')
const path = require('node:path')
const { chromium } = require('playwright')

const PANE = path.resolve(__dirname, '../../run-record/pane')
const fixture = (n) => fs.readFileSync(path.join(__dirname, 'fixtures', `${n}.json`), 'utf8')
const axeSource = fs.readFileSync(require.resolve('axe-core/axe.min.js', { paths: [process.env.AXE_DIR || __dirname] }), 'utf8')
const TYPES = { '.html': 'text/html', '.css': 'text/css', '.js': 'text/javascript', '.woff2': 'font/woff2' }
let down = false

const server = http.createServer((req, res) => {
  const url = new URL(req.url, 'http://x')
  const send = (code, type, body) => { res.writeHead(code, { 'Content-Type': type }); res.end(body) }
  if (url.pathname.startsWith('/v1/')) {
    if (down) return send(503, 'application/json', '{"error":"database unavailable"}')
    const file = { '/v1/entries': 'head', '/v1/board': 'board', '/v1/repos': 'repos' }[url.pathname]
    if (url.searchParams.get('repo')?.startsWith('slow/')) return setTimeout(() => send(200, 'application/json', fixture(file).replace('octo-org/octo-repo', url.searchParams.get('repo'))), 600)
    return file ? send(200, 'application/json', fixture(file)) : send(404, 'application/json', '{}')
  }
  const rel = url.pathname === '/' ? 'index.html' : url.pathname.replace(/^\/pane\//, '')
  const file = path.join(PANE, rel)
  if (!file.startsWith(PANE) || !fs.existsSync(file)) return send(404, 'text/plain', 'no')
  send(200, TYPES[path.extname(file)] || 'application/octet-stream', fs.readFileSync(file))
})

let failures = 0
const ok = (cond, what) => { console.log(`${cond ? 'ok  ' : 'FAIL'} ${what}`); if (!cond) failures++ }

async function accessible(page, what) {
  await page.evaluate(axeSource)
  const result = await page.evaluate(() => window.axe.run(document, { resultTypes: ['violations'] }))
  for (const v of result.violations) console.log(`      ${v.id}: ${v.help} (${v.nodes.map((n) => n.target.join(' ')).join('; ')})`)
  ok(result.violations.length === 0, `${what}: the accessibility check finds nothing`)
}

async function main() {
  await new Promise((r) => server.listen(0, '127.0.0.1', r))
  const base = `http://127.0.0.1:${server.address().port}`
  const browser = await chromium.launch()
  try {
    for (const scheme of ['light', 'dark']) {
      const ctx = await browser.newContext({ viewport: { width: 375, height: 667 }, colorScheme: scheme })
      const page = await ctx.newPage()
      const tag = `phone ${scheme}`
      const errors = []
      page.on('pageerror', (e) => errors.push(e.message))
      page.on('console', (m) => m.type() === 'error' && !down && errors.push(m.text()))

      // Look A
      await page.goto(`${base}/#/pr/octo-org/octo-repo/7/${'a'.repeat(40)}`)
      await page.waitForSelector('.answer h2')
      ok((await page.textContent('.answer h2')) === 'Not yet', `${tag}: the answer line says Not yet`)
      ok((await page.locator('.rows .chk').count()) === 10, `${tag}: every Entry has a row`)
      ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), `${tag}: nothing scrolls sideways`)
      const first = page.locator('.chk').first()
      ok(!(await first.locator('details.layer').evaluate((d) => d.open)), `${tag}: a row starts closed`)
      await first.locator('summary').first().click()
      ok(await first.locator('details.layer').evaluate((d) => d.open), `${tag}: a press opens layer two`)
      ok((await first.locator('.more p').nth(1).innerText()).startsWith('It reads your manifests'), `${tag}: layer two holds the plain paragraph`)
      ok(!(await first.locator('details.deeper').evaluate((d) => d.open)), `${tag}: layer three starts closed`)
      await first.locator('details.deeper summary').click()
      ok(await first.locator('details.deeper').evaluate((d) => d.open), `${tag}: a second press opens layer three`)
      ok((await first.locator('a.btn').getAttribute('href')).startsWith('https://logs.example.invalid/'), `${tag}: layer three links to the run log`)
      await page.locator('.prob', { hasText: 'Queued or running' }).click()
      ok(await page.locator('[data-group="waiting"]').evaluate((el) => { const r = el.getBoundingClientRect(); return r.top >= 0 && r.top < innerHeight / 2 }), `${tag}: a chip jumps to its rows`)
      await page.locator('.prob', { hasText: 'Report only' }).click()
      ok(await page.locator('.chk[data-report-only]').evaluate((el) => { const r = el.getBoundingClientRect(); return r.top >= -2 && r.bottom <= innerHeight }), `${tag}: the Report only chip jumps to that row`)
      await page.locator('[data-act="again"]').click()
      await page.waitForFunction(() => document.getElementById('toast').classList.contains('on'))
      ok((await page.textContent('#toast')) === 'Checked again', `${tag}: Check again refreshes without a reload`)
      await accessible(page, `${tag}: Look A`)

      // a link without a head, with the slash sent as %2F, opens the newest head
      await page.goto(`${base}/#/pr/octo-org%2Focto-repo/7`)
      await page.waitForSelector('.answer h2')
      ok((await page.textContent('.titlebar')).includes('octo-org/octo-repo'), `${tag}: a link with no head and a %2F slash opens the page`)

      // the board
      await page.goto(`${base}/#/repo/octo-org/octo-repo`)
      await page.waitForSelector('table.board3')
      ok((await page.locator('table.board3 tbody tr').count()) === 2, `${tag}: the board has a row per open pull request`)
      ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), `${tag}: the board does not scroll sideways`)
      await accessible(page, `${tag}: the board`)
      await page.locator('table.board3 tbody tr[data-pr="7"] td a.state').nth(2).click()
      await page.waitForSelector('.answer h2')
      ok(page.url().includes('?band=this%20repo%20only'), `${tag}: a press on a cell opens the page at that Band`)
      ok(await page.locator('.chk[data-band="this repo only"]').first().evaluate((el) => el.getBoundingClientRect().top < innerHeight), `${tag}: that Band's rows are in view`)

      // an older read still pending never overwrites the page the person moved on to
      await page.goto(`${base}/#/repo/octo-org/octo-repo`)
      await page.waitForSelector('table.board3')
      await page.evaluate(() => { location.hash = '#/repo/slow/one' })
      await page.evaluate(() => { location.hash = '#/repo/octo-org/octo-repo' })
      await page.waitForTimeout(1000)
      ok((await page.textContent('.titlebar')).includes('octo-org/octo-repo') && !(await page.textContent('.titlebar')).includes('slow/one'), `${tag}: a slow read of an earlier link does not overwrite the page`)

      // a malformed link is an error page, not a blank one
      await page.goto(`${base}/#/repo/a%ZZ`)
      await page.waitForSelector('.answer h1')
      ok(true, `${tag}: a malformed link draws the error page`)

      // the Repos and Rings tab
      await page.goto(`${base}/#/repos`)
      await page.waitForSelector('table.rings')
      ok((await page.locator('table.rings tbody tr').count()) === 3, `${tag}: a Repo Row per watched repo`)
      ok((await page.locator('details.unwatched').evaluate((d) => d.open)) === false, `${tag}: unwatched repos start collapsed`)
      await page.locator('details.unwatched summary').click()
      ok((await page.locator('details.unwatched li').count()) === 2, `${tag}: they open to a list`)
      ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), `${tag}: the table does not scroll sideways`)
      await accessible(page, `${tag}: Repos and Rings`)
      await page.locator('table.rings tbody a.rowlink').first().click()
      await page.waitForSelector('table.board3')
      ok(true, `${tag}: a repo's name opens its board`)

      // the Run Record being down
      down = true
      await page.goto(`${base}/#/repos`)
      await page.reload()
      await page.waitForSelector('.answer h1')
      ok((await page.textContent('.answer p')).includes('Merging is not affected'), `${tag}: a failed read says merging is not affected`)
      await accessible(page, `${tag}: the error page`)
      down = false
      ok(errors.length === 0, `${tag}: no errors in the console (${errors.join('; ')})`)
      await ctx.close()
    }
  } finally {
    await browser.close()
    server.close()
  }
  console.log(failures ? `${failures} failed` : 'all passed')
  process.exit(failures ? 1 : 0)
}
main().catch((e) => { console.error(e); process.exit(1) })
