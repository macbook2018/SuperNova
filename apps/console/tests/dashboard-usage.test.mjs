import assert from 'node:assert/strict'
import { after, before, test } from 'node:test'
import { chromium } from 'playwright-core'
import { createServer } from 'vite'

let server
let browser
before(async () => {
  server = await createServer({
    server: { host: '127.0.0.1', port: 0 },
    define: { 'import.meta.env.VITE_API_BASE_URL': JSON.stringify('/test-api') },
  })
  await server.listen()
  browser = await chromium.launch({ executablePath: process.env.CHROME_BIN })
})
after(async () => {
  await browser?.close()
  await server?.close()
})

function gate() {
  let open
  const promise = new Promise(resolve => { open = resolve })
  return { open, promise }
}

function summary(total) {
  const current = {
    requests: total ? 50 : 0, successful_requests: total ? 50 : 0, failed_requests: 0,
    prompt_tokens: Math.floor(total / 2), completion_tokens: Math.ceil(total / 2),
    total_tokens: total, unmetered_requests: 0,
  }
  return {
    month_start: '2026-12-01T00:00:00Z',
    current_month: current,
    all_time: { ...current, total_tokens: 999999 },
  }
}

function records(count) {
  return Array.from({ length: count }, (_, index) => ({
    id: 'row-' + index,
    created_at: new Date(Date.UTC(2026, 11, 3, 10, 30 - index)).toISOString(),
    persona_slug: 'batch-' + count + '-call-' + (count - index),
    model_source: 'platform', model_name: 'qa-model', status: 'succeeded',
    total_tokens: 24, prompt_tokens: 20, completion_tokens: 4, latency_ms: 30,
  }))
}

async function dashboard(t, { readSummary, readRecords, freshLogin = false }) {
  const page = await browser.newPage({ locale: 'zh-CN' })
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  t.after(async () => { await page.close(); assert.deepEqual(errors, []) })
  const session = {
    access_token: 'dashboard-test', user: { id: 'user', display_name: '看板测试', email: 'usage@example.com' },
    tenant: { id: 'workspace', name: '用量测试空间', role: 'owner' },
  }
  if (!freshLogin) {
    await page.addInitScript(data => localStorage.setItem('supernova.auth.session.v1', JSON.stringify(data)), session)
  }
  await page.route('https://**/*', route => route.abort())
  await page.route('**/test-api/**', async route => {
    const url = new URL(route.request().url())
    const path = url.pathname.slice('/test-api'.length)
    if (path === '/auth/login') return route.fulfill({ json: session })
    if (path === '/auth/me') return route.fulfill({ json: { user: session.user, tenant: session.tenant } })
    if (path === '/usage/summary') return readSummary(route)
    if (path === '/usage/records') {
      assert.equal(url.searchParams.get('limit'), '10')
      return readRecords(route)
    }
    if (path === '/admin/platform/access') return route.fulfill({ json: { permissions: [] } })
    if (path === '/billing/entitlements') return route.fulfill({ json: { subscription: null, resources: [] } })
    return route.fulfill({ json: [] })
  })
  await page.goto(server.resolvedUrls.local[0])
  if (freshLogin) {
    await page.getByLabel('邮箱地址').fill(session.user.email)
    await page.getByLabel('登录密码').fill('dashboard-test-password')
    await page.getByRole('button', { name: '登录 SuperNova' }).click()
  }
  await page.getByRole('heading', { name: '数据看板' }).waitFor()
  return page
}

async function checkTotals(page, text) {
  const card = page.getByRole('article', { name: '本月 Token 消耗' })
  const detail = page.getByRole('article', { name: '本月 Token 用量' })
  const total = detail.locator('.usage-mini-grid > div').filter({ has: page.getByText('总 Token', { exact: true }) })
  await card.getByText(text, { exact: true }).waitFor()
  assert.deepEqual(await Promise.all([card.locator('strong').innerText(), total.locator('b').innerText()]), [text, text])
}

async function checkRows(page, count) {
  const list = page.getByRole('region', { name: '最近调用', exact: true })
  const expected = records(count).slice(0, 10).map(row => row.persona_slug)
  await list.getByText(expected[0], { exact: true }).waitFor()
  assert.deepEqual(await list.locator('.usage-row b').allTextContents(), expected)
}

test('fresh login loads one monthly total and shows the latest six through ten calls in API order', async t => {
  let rowCount = 6
  let summaryCalls = 0
  const firstSummary = gate()
  const page = await dashboard(t, {
    freshLogin: true,
    readSummary: async route => {
      summaryCalls++
      await firstSummary.promise
      await route.fulfill({ json: summary(12345) })
    },
    readRecords: route => route.fulfill({ json: records(rowCount) }),
  })
  await checkRows(page, rowCount)
  await checkTotals(page, '加载中…')
  assert.equal(await page.getByText(/Phase 4 接入真实计量/).count(), 0)
  firstSummary.open()
  await checkTotals(page, '12,345')
  assert.equal(summaryCalls, 1)
  for (rowCount of [7, 8, 9, 10, 12]) {
    await page.getByRole('navigation').getByRole('button', { name: '数据看板' }).click()
    await checkRows(page, rowCount)
    await checkTotals(page, '12,345')
  }
})

test('a successful zero summary is visible while recent calls are still loading', async t => {
  const pending = gate()
  const page = await dashboard(t, {
    readSummary: route => route.fulfill({ json: summary(0) }),
    readRecords: async route => { await pending.promise; await route.fulfill({ json: [] }) },
  })
  await checkTotals(page, '0')
  await page.getByText('正在读取最近调用…', { exact: true }).waitFor()
  assert.equal(await page.getByText('暂时没有调用记录', { exact: true }).count(), 0)
  pending.open()
  await page.getByText('暂时没有调用记录', { exact: true }).waitFor()
  await checkTotals(page, '0')
})

test('summary and recent calls can fail and retry independently', async t => {
  let summaryCalls = 0
  let recordCalls = 0
  const retry = gate()
  const page = await dashboard(t, {
    readSummary: async route => {
      if (++summaryCalls === 1) return route.fulfill({ status: 503 })
      await retry.promise
      return route.fulfill({ json: summary(9087) })
    },
    readRecords: route => ++recordCalls === 2
      ? route.fulfill({ status: 503 }) : route.fulfill({ json: records(8) }),
  })
  await checkTotals(page, '读取失败')
  await checkRows(page, 8)
  await page.getByRole('button', { name: '重试月度用量' }).click()
  await checkTotals(page, '加载中…')
  await checkRows(page, 8)
  retry.open()
  await checkTotals(page, '9,087')
  assert.equal(recordCalls, 1)

  await page.getByRole('navigation').getByRole('button', { name: '数据看板' }).click()
  await page.getByRole('alert').filter({ hasText: '最近调用读取失败' }).waitFor()
  await checkTotals(page, '9,087')
  await page.getByRole('button', { name: '重试最近调用' }).click()
  await checkRows(page, 8)
  await checkTotals(page, '9,087')
  assert.equal(summaryCalls, 3)
})

test('late data from an older dashboard request cannot replace a newer total or list', async t => {
  const old = gate()
  const started = gate()
  let summaryCalls = 0
  let recordCalls = 0
  const page = await dashboard(t, {
    readSummary: async route => {
      if (++summaryCalls === 1) {
        started.open()
        await old.promise
        return route.fulfill({ json: summary(1) })
      }
      return route.fulfill({ json: summary(42) })
    },
    readRecords: async route => {
      if (++recordCalls === 1) {
        await old.promise
        return route.fulfill({ json: records(1) })
      }
      return route.fulfill({ json: records(9) })
    },
  })
  await started.promise
  await page.getByRole('navigation').getByRole('button', { name: '数据看板' }).click()
  await checkTotals(page, '42')
  await checkRows(page, 9)
  old.open()
  await page.waitForLoadState('networkidle')
  await checkTotals(page, '42')
  await checkRows(page, 9)
})
