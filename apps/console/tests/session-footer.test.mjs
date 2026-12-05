import assert from 'node:assert/strict'
import { after, before, test } from 'node:test'
import { chromium } from 'playwright-core'
import { createServer } from 'vite'

let server, browser, origin
const key = 'supernova.auth.session.v1'
const account = {
  user: { id: 'first', display_name: '第一个账户', email: 'first@example.invalid' },
  tenant: { id: 'first-space', name: '第一工作空间', role: 'owner' },
}
const session = { ...account, access_token: 'access-first', refresh_token: 'refresh-first' }
const rotated = { ...account, access_token: 'access-renewed', refresh_token: 'refresh-renewed', expires_in: 900 }
const unauthorized = { status: 401, json: { detail: 'Session expired' } }
const totals = { total_tokens: 0, prompt_tokens: 0, completion_tokens: 0, unmetered_requests: 0 }
const summary = { current_month: totals, all_time: totals }

before(async () => {
  server = await createServer({
    server: { host: '127.0.0.1', port: 0 },
    define: { 'import.meta.env.VITE_API_BASE_URL': JSON.stringify('/test-api') },
  })
  await server.listen()
  origin = new URL(server.resolvedUrls.local[0]).origin
  browser = await chromium.launch({ executablePath: process.env.CHROME_BIN })
})
after(async () => { await browser?.close(); await server?.close() })

function gate() {
  let open
  const promise = new Promise(resolve => { open = resolve })
  return { open, promise }
}

async function setup(t, respond, stored = session, viewport) {
  const context = await browser.newContext({
    viewport,
    storageState: { cookies: [], origins: [{ origin, localStorage: [{ name: key, value: JSON.stringify(stored) }] }] },
  })
  t.after(() => context.close())
  await context.route('https://**/*', route => route.abort())
  await context.route('**/test-api/**', async route => {
    const req = route.request()
    const path = new URL(req.url()).pathname.slice('/test-api'.length)
    const reply = await respond?.(path, req)
    if (reply) return route.fulfill(reply)
    if (path === '/auth/me') return route.fulfill({ json: account })
    if (path === '/usage/summary') return route.fulfill({ json: summary })
    if (path === '/admin/platform/access') return route.fulfill({ json: { permissions: [] } })
    if (path === '/billing/entitlements') return route.fulfill({ json: { resources: [], subscription: null } })
    return route.fulfill({ json: [] })
  })
  const page = await context.newPage()
  page.setDefaultTimeout(7000)
  return page
}

async function expectLogin(page) {
  await page.getByRole('button', { name: '登录 SuperNova' }).waitFor()
  assert.equal(await page.locator('.app-shell, .modal-backdrop, .page-footer').count(), 0)
  assert.equal(await page.evaluate(k => localStorage.getItem(k), key), null)
  assert.equal(new URL(page.url()).hash, '')
}

test('an expired deep link never mounts the workspace, even while renewal is pending', async t => {
  const verifying = gate(), release = gate()
  const paths = []
  const page = await setup(t, async path => {
    paths.push(path)
    if (path === '/auth/refresh') { verifying.open(); await release.promise }
    return unauthorized
  })
  await page.goto(origin + '/#inbox/wechat/previous')
  await verifying.promise
  await page.getByText('正在验证登录状态…').waitFor()
  assert.equal(await page.locator('.app-shell').count(), 0)
  release.open()
  await expectLogin(page)
  assert.deepEqual(paths, ['/auth/me', '/auth/refresh'])
})

test('expiry closes an open key dialog, clears the private route and isolates the next login', async t => {
  const release = gate()
  let created = false, newLogin = false
  const second = {
    user: { id: 'second', email: 'second@example.invalid', display_name: '第二个账户' },
    tenant: { id: 'second-space', name: '第二工作空间', role: 'owner' },
  }
  const page = await setup(t, async (path, req) => {
    if (path === '/auth/login') {
      newLogin = true
      return { json: { ...second, access_token: 'access-second', refresh_token: 'refresh-second' } }
    }
    if (newLogin && path === '/auth/me') return { json: second }
    if (path === '/api-keys' && req.method() === 'POST') {
      created = true
      return { json: { secret: 'private-dialog-fixture' } }
    }
    if (!newLogin && created && path === '/personas') { await release.promise; return unauthorized }
    if (path === '/auth/refresh') return unauthorized
  })
  await page.goto(origin)
  await page.getByRole('navigation').getByRole('button', { name: 'API 接口' }).click()
  await page.getByRole('button', { name: '创建密钥', exact: true }).click()
  await page.locator('.modal').getByRole('button', { name: '创建密钥' }).click()
  await page.getByText('private-dialog-fixture').waitFor()
  release.open()
  await expectLogin(page)
  await page.getByLabel('邮箱地址').fill(second.user.email)
  await page.getByLabel('登录密码').fill('second-user-fixture')
  await page.getByRole('button', { name: '登录 SuperNova' }).click()
  await page.getByText(second.tenant.name, { exact: true }).waitFor()
  assert.equal(await page.getByText(/private-dialog-fixture|第一工作空间/).count(), 0)
})

test('concurrent 401s share a rotation, and a retried 403 keeps the user signed in', async t => {
  let trigger = false, attempts = 0
  const original = [], retried = []
  const untilBoth = gate()
  const page = await setup(t, async (path, req) => {
    if (!trigger) return
    if (path === '/auth/refresh') {
      attempts++
      assert.deepEqual(req.postDataJSON(), { refresh_token: session.refresh_token })
      await untilBoth.promise
      return { json: rotated }
    }
    if (!['/usage/summary', '/usage/records'].includes(path)) return
    if (req.headers().authorization === 'Bearer ' + session.access_token) {
      original.push(path)
      if (original.length === 2) untilBoth.open()
      return unauthorized
    }
    assert.equal(req.headers().authorization, 'Bearer ' + rotated.access_token)
    retried.push(path)
    return path === '/usage/records' ? { status: 403, json: { detail: 'Forbidden' } } : { json: summary }
  })
  await page.goto(origin)
  await page.waitForLoadState('networkidle')
  trigger = true
  await page.getByRole('navigation').getByRole('button', { name: '数据看板' }).click()
  await page.getByText('最近调用读取失败').waitFor()
  assert.equal(attempts, 1)
  assert.deepEqual(retried.sort(), ['/usage/records', '/usage/summary'])
  assert.equal(await page.locator('.app-shell').isVisible(), true)
  assert.equal(await page.evaluate(k => JSON.parse(localStorage.getItem(k)).refresh_token, key), rotated.refresh_token)
})

test('a restored page verifies before showing content and a temporary outage can be retried', async t => {
  let status = 503
  const page = await setup(t, path => {
    if (path === '/auth/me' && status !== 200) return { status, json: { detail: 'Unavailable' } }
    if (path === '/auth/refresh') return unauthorized
  })
  await page.goto(origin)
  await page.getByRole('button', { name: '重新验证' }).waitFor()
  assert.equal(await page.locator('.app-shell').count(), 0)
  status = 200
  await page.getByRole('button', { name: '重新验证' }).click()
  await page.getByRole('heading', { name: '数据看板' }).waitFor()
  status = 401
  await page.evaluate(() => window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true })))
  await expectLogin(page)
})

test('a foreground tab hides its workspace offline and waits for the server after reconnecting', async t => {
  const started = gate(), allow = gate()
  let rechecking = false
  const page = await setup(t, async path => {
    if (path === '/auth/me' && rechecking) { started.open(); await allow.promise }
  })
  await page.goto(origin)
  await page.getByRole('heading', { name: '数据看板' }).waitFor()
  await page.context().setOffline(true)
  await page.getByRole('button', { name: '重新验证' }).waitFor()
  assert.equal(await page.locator('.app-shell, .page-footer').count(), 0)
  assert.equal(await page.getByText(/API 已连接/).count(), 0)
  await page.getByRole('button', { name: '重新验证' }).click()
  assert.equal(await page.getByRole('button', { name: '重新验证' }).isVisible(), true)
  rechecking = true
  await page.context().setOffline(false)
  await started.promise
  await page.getByText('正在验证登录状态…').waitFor()
  assert.equal(await page.locator('.app-shell, .page-footer').count(), 0)
  allow.open()
  await page.getByText(account.tenant.name, { exact: true }).waitFor()
  await page.locator('.page-footer').getByText('● 控制平面 API 已连接').waitFor()
})

test('a legacy JWT expiring while the page is idle returns to login without a click', async t => {
  const now = new Date('2026-01-01T12:00:00Z')
  const payload = Buffer.from(JSON.stringify({ exp: now.getTime() / 1000 + 60 })).toString('base64url')
  const legacy = { ...session, access_token: 'fixture.' + payload + '.fixture' }
  const page = await setup(t, path => path === '/auth/refresh' ? unauthorized : undefined, legacy)
  await page.clock.install({ time: now })
  await page.goto(origin)
  await page.getByRole('heading', { name: '数据看板' }).waitFor()
  await page.clock.fastForward(61_000)
  await expectLogin(page)
})

test('logout in another tab wins over a delayed successful refresh', async t => {
  const refreshStarted = gate(), release = gate()
  let rejectReads = false
  const page = await setup(t, async path => {
    if (path === '/auth/refresh') {
      refreshStarted.open()
      await release.promise
      return { json: rotated }
    }
    if (rejectReads && path.startsWith('/usage/')) return unauthorized
  })
  const other = await page.context().newPage()
  await Promise.all([page.goto(origin), other.goto(origin)])
  await Promise.all([page.waitForLoadState('networkidle'), other.waitForLoadState('networkidle')])
  rejectReads = true
  await page.getByRole('navigation').getByRole('button', { name: '数据看板' }).click()
  await refreshStarted.promise
  await other.getByRole('button', { name: '退出登录' }).click()
  await expectLogin(page)
  release.open()
  await page.waitForLoadState('networkidle')
  await expectLogin(page)
  await expectLogin(other)
})

test('a revoked session cannot download a file or survive a second 401 after renewal', async t => {
  let attempts = 0, downloads = 0
  const page = await setup(t, path => {
    if (path === '/auth/refresh') { attempts++; return { json: rotated } }
    if (path === '/reports/export') { downloads++; return unauthorized }
  })
  await page.goto(origin)
  await page.getByRole('heading', { name: '数据看板' }).waitFor()
  const error = await page.evaluate(async () => {
    const { downloadApiFile } = await import('/src/lib/api.ts')
    return downloadApiFile('/reports/export', 'fixture.csv').then(() => '', e => e.message)
  })
  assert.match(error, /登录已失效/)
  await expectLogin(page)
  assert.equal(attempts, 1)
  assert.equal(downloads, 2)
})

test('parallel tabs do not reuse a one-time refresh token', async t => {
  const bothRejected = gate()
  let deny = false, rejects = 0, rotations = 0
  const page = await setup(t, async (path, req) => {
    if (path === '/auth/refresh') {
      rotations++
      await bothRejected.promise
      return { json: rotated }
    }
    if (deny && path === '/usage/summary') {
      if (req.headers().authorization === 'Bearer ' + session.access_token) {
        if (++rejects === 2) bothRejected.open()
        return unauthorized
      }
      assert.equal(req.headers().authorization, 'Bearer ' + rotated.access_token)
      return { json: { ...summary, current_month: { ...totals, total_tokens: 77 } } }
    }
  })
  const other = await page.context().newPage()
  await Promise.all([page.goto(origin), other.goto(origin)])
  await Promise.all([page.waitForLoadState('networkidle'), other.waitForLoadState('networkidle')])
  deny = true
  await Promise.all([page, other].map(tab => tab.getByRole('navigation').getByRole('button', { name: '数据看板' }).click()))
  await Promise.all([page, other].map(tab => tab.getByRole('article', { name: '本月 Token 消耗' }).getByText('77', { exact: true }).waitFor()))
  assert.equal(rotations, 1)
  for (const tab of [page, other]) {
    assert.equal(await tab.locator('.app-shell').isVisible(), true)
    assert.equal(await tab.evaluate(k => JSON.parse(localStorage.getItem(k)).refresh_token, key), rotated.refresh_token)
  }
})

for (const viewport of [{width: 1440, height: 860}, {width: 375, height: 667}]) {
  test('footer stays at the viewport bottom on short and scrolling pages at ' + viewport.width + 'px', async t => {
    const page = await setup(t, undefined, session, viewport)
    await page.goto(origin)
    const footer = page.locator('.page-footer')
    await footer.getByText('© 2026 SuperNova · 智能体服务平台').waitFor()
    await footer.getByText('● 控制平面 API 已连接').waitFor()
    const before = await footer.boundingBox()
    assert.equal(Math.round(before.y + before.height), viewport.height)
    const scroller = page.locator('.workspace-scroll')
    const scroll = await scroller.evaluate(el => {
      el.scrollTop = el.scrollHeight
      return { top: el.scrollTop, lastBottom: el.querySelector('.content > :last-child').getBoundingClientRect().bottom }
    })
    assert.ok(scroll.top > 0)
    assert.ok(scroll.lastBottom <= before.y + 1)
    assert.deepEqual(await footer.boundingBox(), before)
    if (viewport.width === 375) await page.locator('.menu-btn').click()
    await page.getByRole('navigation').getByRole('button', { name: '自定义模型' }).click()
    await page.getByRole('heading', { name: '自定义模型' }).waitFor()
    assert.deepEqual(await footer.boundingBox(), before)
    assert.equal(await page.evaluate(() => window.scrollY), 0)
  })
}
