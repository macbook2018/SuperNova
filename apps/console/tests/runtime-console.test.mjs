// Run with npm run test:runtime after npx playwright-core install chromium --only-shell.
import assert from 'node:assert/strict'
import test from 'node:test'
import { chromium } from 'playwright-core'
import { createServer } from 'vite'

test('tenant console manages an instance and retries the same chat delivery safely', async t => {
  const server = await createServer({
    server: { host: '127.0.0.1', port: 0 },
    define: {
      'import.meta.env.VITE_API_BASE_URL': JSON.stringify('/test-api'),
      'import.meta.env.VITE_BOT_INSTANCES_UI': JSON.stringify('true'),
    },
  })
  await server.listen()
  t.after(() => server.close())
  const browser = await chromium.launch({ executablePath: process.env.CHROME_BIN })
  t.after(() => browser.close())
  const page = await browser.newPage()
  await page.route('https://**/*', route => route.abort())
  const user = { id: 'user', display_name: '用户', email: 'tenant@example.invalid' }
  const tenant = { id: 'tenant', name: '测试工作空间', role: 'owner' }
  const personas = [
    { id: 'first', name: '第一个助手', enabled: true },
    { id: 'second', name: '第二个助手', enabled: true },
    { id: 'disabled', name: '停用的助手', enabled: false },
  ]
  await page.addInitScript(session => {
    localStorage.setItem('supernova.auth.session.v1', JSON.stringify(session))
  }, { access_token: 'test-token', user, tenant })
  let bot
  const deliveries = []
  const actions = []
  const runtimeBodies = []
  const pageErrors = []
  page.on('pageerror', error => pageErrors.push(error.message))

  await page.route('**/test-api/**', async route => {
    const req = route.request()
    const path = new URL(req.url()).pathname.slice('/test-api'.length)
    const ok = (json, status = 200) => route.fulfill({ status, json })
    if (path === '/auth/me') return ok({ user, tenant })
    if (path === '/personas') return ok(personas)
    if (path === '/admin/platform/access') return ok({ permissions: [] })
    if (['/usage/summary', '/billing/entitlements'].includes(path)) return route.fulfill({
      contentType: 'application/json', body: 'null',
    })
    if (!path.startsWith('/bot-instances')) return ok([])
    assert.equal(req.headers().authorization, 'Bearer test-token')
    if (path === '/bot-instances' && req.method() === 'GET') return ok(bot ? [bot] : [])
    if (path === '/bot-instances' && req.method() === 'POST') {
      const body = req.postDataJSON()
      runtimeBodies.push(body)
      bot = { ...body, id: 'demo', desired_state: 'stopped', actual_state: 'pending',
        config_version: 1, runtime_version: '4.29.4', last_heartbeat_at: null, last_error_code: null }
      return ok(bot, 201)
    }
    if (path === '/bot-instances/demo' && req.method() === 'PATCH') {
      Object.assign(bot, req.postDataJSON())
      bot.config_version++
      return ok(bot)
    }
    if (path === '/bot-instances/demo/logs') {
      return ok({ items: [{ id: 'event', event_type: 'runtime.error', occurred_at: '2026-01-01T00:00:00Z',
        payload: { component: 'worker', error_code: 'test_runtime_error' } }] })
    }
    const key = req.headers()['idempotency-key']
    assert.match(key, /^[a-f0-9-]{36}$/)
    if (path === '/bot-instances/demo/chat') {
      assert.equal(req.headers()['x-request-id'], key)
      deliveries.push(key)
      runtimeBodies.push(req.postDataJSON())
      if (deliveries.length === 1) return ok({ detail: { message: '连接中断' } }, 503)
      return ok({ reply: '测试实例回复', request_id: key,
        citations: [{ chunk_id: 'chunk', knowledge_base_name: '知识库', document_name: '已发布文档' }] })
    }
    const action = req.method() === 'DELETE' ? 'delete' : path.split('/').pop()
    actions.push(action)
    if (action === 'delete') bot = undefined
    else bot.actual_state = bot.desired_state = action === 'stop' ? 'stopped' : 'running'
    return ok({ already_satisfied: false }, 202)
  })
  await page.goto(server.resolvedUrls.local[0])
  const button = name => page.getByRole('button', { name, exact: true })
  await button('绑定渠道').click()
  await button('微信账号').click()
  await page.getByText('还没有微信账号', { exact: true }).waitFor()
  await button('绑定账号').click()
  assert.equal(await page.getByLabel('接入方式').inputValue(), '个人微信')
  assert.equal(await page.getByLabel('接入方式').isEditable(), false)
  assert.equal(await button('添加群规则').count(), 0)
  await page.getByLabel('账号专用 API Key').waitFor()
  await button('取消').click()
  await button('机器人实例').click()
  await page.getByLabel('实例名称').fill('测试机器人')
  const persona = page.getByLabel('绑定助手')
  await persona.selectOption('first')
  assert.equal(await persona.locator('option[value=disabled]').count(), 0)
  await button('创建实例').click()
  await page.getByRole('heading', { name: '测试机器人' }).waitFor()
  await button('编辑配置').click()
  await page.getByLabel('改绑助手').selectOption('second')
  await button('保存配置').click()
  await page.locator('dd', { hasText: '第二个助手' }).waitFor()
  await button('启动').click()
  await page.getByLabel('测试消息').fill('问候')
  assert.equal(await button('编辑配置').isDisabled(), true)
  await button('发送消息').click()
  await page.getByRole('alert').filter({ hasText: '连接中断' }).waitFor()
  await button('发送消息').click()
  await page.getByText('测试实例回复', { exact: true }).waitFor()
  await page.getByText('知识库 · 已发布文档').waitFor()
  assert.equal(deliveries.length, 2)
  assert.equal(deliveries[0], deliveries[1])
  assert.deepEqual(runtimeBodies, [{ name: '测试机器人', persona_id: 'first' }, { message: '问候' }, { message: '问候' }])
  await button('重启').click()
  await page.getByRole('status').filter({ hasText: '重启命令已提交' }).waitFor()
  await button('查看最近事件').click()
  await page.getByText('test_runtime_error').waitFor()
  await button('停止').click()
  await page.getByRole('heading', { name: '测试对话' }).waitFor({ state: 'detached' })
  page.once('dialog', dialog => dialog.accept())
  await button('删除实例').click()
  await page.getByText('当前工作空间还没有机器人实例。').waitFor()
  assert.deepEqual(actions, ['start', 'restart', 'stop', 'delete'])
  assert.deepEqual(pageErrors, [])
})
