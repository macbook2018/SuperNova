import assert from 'node:assert/strict'
import test from 'node:test'
import { chromium } from 'playwright-core'
import { createServer } from 'vite'

const button = (page, name) => page.getByRole('button', { name, exact: true })

async function setupBilling(t) {
  const server = await createServer({
    server: { host: '127.0.0.1', port: 0 },
    define: { 'import.meta.env.VITE_API_BASE_URL': JSON.stringify('/test-api') },
  })
  await server.listen()
  t.after(() => server.close())
  const browser = await chromium.launch({ executablePath: process.env.CHROME_BIN })
  t.after(() => browser.close())

  const plans = []
  const knowledgeBases = []
  const errors = []
  const orderRequests = []

  async function enterWorkspace(account, permissions, subscription = null) {
    const orders = []
    const page = await browser.newPage()
    page.on('pageerror', error => errors.push(error.message))
    const user = { id: account, display_name: account, email: account + '@example.invalid' }
    const tenant = { id: account + '-workspace', name: '测试工作空间', role: 'owner' }
    await page.addInitScript(session => {
      localStorage.setItem('supernova.auth.session.v1', JSON.stringify(session))
    }, { access_token: account, user, tenant })
    await page.route('https://**/*', route => route.abort())
    await page.route('**/test-api/**', route => {
      const req = route.request()
      const path = new URL(req.url()).pathname.slice('/test-api'.length)
      if (req.headers().authorization !== 'Bearer ' + account) return route.fulfill({ status: 401 })
      if (path === '/auth/me') return route.fulfill({ json: { user, tenant } })
      if (path === '/admin/platform/access') return route.fulfill({ json: { permissions } })
      if (path === '/inbox/settings') return route.fulfill({ json: { enabled: true, retention_days: 30 } })
      if (path === '/inbox/conversations') return route.fulfill({ json: { items: [], total: 0 } })
      if (path === '/knowledge-bases') return route.fulfill({ json: knowledgeBases })
      if (path === '/billing/plans') return route.fulfill({ json: plans.filter(plan => plan.status === 'active') })
      if (path === '/admin/billing/plans' && req.method() === 'POST') {
        if (!permissions.includes('platform.billing.manage')) return route.fulfill({ status: 403 })
        const plan = { ...req.postDataJSON(), id: 'published-id', currency_exponent: 2 }
        plans.push(plan)
        return route.fulfill({ status: 201, json: plan })
      }
      if (path === '/admin/billing/orders') return route.fulfill({ json: { items: [], total: 0 } })
      if (path === '/admin/platform/users') return route.fulfill({ json: { items: [user], total: 1 } })
      if (path === '/billing/policy') return route.fulfill({ json: {
        currency: 'CNY', balance_minor: 0, pending_refunds_minor: 0, overage_budget_minor: 0,
        overage_resource_codes: [], wechat_native_enabled: true, alipay_page_enabled: true,
      } })
      if (path === '/billing/statement') return route.fulfill({ json: { orders, ledger: [] } })
      if (path === '/billing/entitlements') return route.fulfill({ json: {
        legacy_unmetered: false, subscription, resources: [],
      } })
      if (path === '/billing/orders' && req.method() === 'POST') {
        const payload = req.postDataJSON()
        orderRequests.push(payload)
        const plan = plans.find(item => item.id === payload.plan_id)
        const order = {
          id: 'order-' + orderRequests.length, kind: payload.kind, plan_id: payload.plan_id ?? null,
          provider: payload.channel, state: 'pending', refunds: [], currency: 'CNY', currency_exponent: 2,
          amount_minor: payload.amount_minor ?? plan.subscription_price_minor,
        }
        orders.unshift(order)
        return route.fulfill({ status: 201, json: order })
      }
      if (path.startsWith('/billing/orders/')) {
        const [, , , id, checkout] = path.split('/')
        const order = orders.find(item => item.id === id)
        if (!order) return route.fulfill({ status: 404 })
        if (!checkout || checkout === 'query') return route.fulfill({ json: order })
        if (checkout !== order.provider.replace('_', '-')) return route.fulfill({ status: 409 })
        if (checkout === 'alipay-page') return route.fulfill({ json: {
          checkout_url: 'https://openapi.alipay.com/gateway.do?order=' + id,
        } })
        return route.fulfill({ json: {
          order_id: id, amount_minor: order.amount_minor, qr_image: 'data:image/svg+xml,<svg xmlns="http://www.w3.org/2000/svg"/>',
        } })
      }
      if (path === '/usage/summary') {
        return route.fulfill({ contentType: 'application/json', body: 'null' })
      }
      return route.fulfill({ json: [] })
    })
    await Promise.all([
      page.waitForResponse(response => response.url().endsWith('/test-api/admin/platform/access')),
      page.goto(server.resolvedUrls.local[0]),
    ])
    assert.equal(await button(page, '机器人实例').count(), 0)
    return page
  }

  return { enterWorkspace, errors, plans, orderRequests, knowledgeBases }
}

test('workspace navigation, page titles and assistant settings use the same labels', async t => {
  const { enterWorkspace, errors } = await setupBilling(t)
  const page = await enterWorkspace('workspace-owner', [], {
    plan_name: '标准版', status: 'granted', current_period_end: new Date(Date.now() + 86400000).toISOString(),
  })
  const nav = page.getByRole('navigation')
  for (const group of ['工作空间', '模型设置', '开发者中心']) {
    await nav.getByText(group, { exact: true }).waitFor()
  }
  for (const title of ['数据看板', '知识库', '微信账号', '网页客服', '聊天记录分析', '自定义模型', 'API 接口', '套餐与账单', '消耗记录', 'AI助手设定']) {
    if (title === '微信账号') await button(nav, '绑定渠道').click()
    await button(nav, title).click()
    await page.getByRole('heading', { level: 1, name: title, exact: true }).waitFor()
    assert.equal(await page.locator('.crumb b').innerText(), title)
  }

  await page.getByPlaceholder('搜索助手名称或调用标识...').waitFor()
  await button(page, '新建助手').click()
  await page.getByLabel('助手名称').waitFor()
  await page.getByLabel('助手简介').waitFor()
  const source = page.getByLabel('模型来源')
  await source.selectOption({ label: '自定义模型' })
  assert.equal(await source.inputValue(), 'byok')
  assert.doesNotMatch(await page.locator('.modal').innerText(), /人格|BYOK|\bPersona\b/i)
  await button(page, '保存助手').click()
  await page.getByText('请填写助手名称、调用标识和系统提示词', { exact: true }).waitFor()
  assert.deepEqual(errors, [])
})

test('channel binding submenu shares inbox navigation and preserves the mobile selection on reload', async t => {
  const { enterWorkspace, errors } = await setupBilling(t)
  const page = await enterWorkspace('navigation-owner', [])
  const nav = page.getByRole('navigation')
  const bindings = button(nav, '绑定渠道')
  const inbox = button(nav, '对话记录')
  const group = nav.getByRole('group', { name: '绑定渠道', exact: true })
  const drawer = page.locator('.sidebar')
  await page.setViewportSize({ width: 390, height: 844 })
  await page.locator('.menu-btn').click()
  assert.equal(await bindings.getAttribute('aria-expanded'), 'false')
  assert.equal(await button(nav, '微信账号').count(), 0)
  assert.equal(await button(nav, '网页客服').count(), 0)
  await bindings.click()
  assert.equal(await bindings.getAttribute('aria-expanded'), 'true')
  assert.equal(await button(group, '微信账号').getAttribute('aria-current'), 'page')
  await bindings.click()
  assert.equal(await group.count(), 0)
  await bindings.click()
  await button(group, '网页客服').click()
  await page.getByRole('heading', { name: '客服站点', exact: true }).waitFor()
  assert.doesNotMatch(await drawer.getAttribute('class'), /sidebar-open/)
  assert.equal(new URL(page.url()).hash, '#channels/web')
  await page.reload()
  await page.getByRole('heading', { name: '网页客服', exact: true }).waitFor()
  await page.locator('.menu-btn').click()
  assert.equal(await button(group, '网页客服').getAttribute('aria-current'), 'page')
  await inbox.click()
  assert.equal(await group.count(), 0)
  assert.equal(await inbox.getAttribute('aria-expanded'), 'true')
  await button(nav, '网页记录').click()
  await page.getByRole('heading', { name: '网页记录', exact: true }).waitFor()
  await page.locator('.menu-btn').click()
  await bindings.click()
  assert.equal(await button(group, '网页客服').getAttribute('aria-current'), 'page')
  await button(group, '微信账号').click()
  await page.getByRole('heading', { name: '微信账号', exact: true }).waitFor()
  assert.equal(new URL(page.url()).hash, '#channels/wechat')
  await page.locator('.menu-btn').click()
  await button(page, '退出登录').click()
  await button(page, '登录 SuperNova').waitFor()
  assert.equal(new URL(page.url()).hash, '')
  assert.deepEqual(errors, [])
})

test('assistant creation shows the centered membership notice before and after submission', async t => {
  const { enterWorkspace } = await setupBilling(t)
  const notice = '当前工作空间没有有效套餐，请开通套餐或联系客服。'
  async function checkNotice(page) {
    const alert = page.getByRole('alert').filter({ hasText: notice })
    await alert.waitFor()
    const box = await alert.boundingBox()
    const viewport = page.viewportSize()
    assert.ok(Math.abs(box.x + box.width / 2 - viewport.width / 2) < 2)
    assert.ok(Math.abs(box.y + box.height / 2 - viewport.height / 2) < 2)
    assert.ok(box.x >= 0 && box.x + box.width <= viewport.width)
    assert.equal(await alert.evaluate(el => getComputedStyle(el).fontSize), '17px')
  }

  const free = await enterWorkspace('free-owner', [])
  await Promise.all([free.waitForResponse(r => r.url().endsWith('/test-api/usage/summary')), free.reload()])
  await button(free, '新建助手').first().click()
  await checkNotice(free)

  const stale = await enterWorkspace('expired-while-editing', [], {
    status: 'granted', current_period_end: new Date(Date.now() + 86400000).toISOString(),
  })
  await stale.route('**/test-api/platform/models', route => route.fulfill({json: [{
    id: 'model', display_name: '测试模型', model_name: 'test-model', currency: 'CNY',
    input_per_million_minor: 100, output_per_million_minor: 100,
  }]}))
  await stale.route('**/test-api/personas', route => route.request().method() === 'POST'
    ? route.fulfill({status: 403, json: {detail: {code: 'subscription_required', message: '套餐失效'}}})
    : route.fulfill({json: []}))
  await Promise.all([stale.waitForResponse(r => r.url().endsWith('/test-api/usage/summary')), stale.reload()])
  await button(stale, '新建助手').first().click()
  await stale.getByLabel('助手名称').fill('测试')
  await stale.getByLabel('系统提示词').fill('测试提示词')
  await stale.setViewportSize({width: 390, height: 844})
  await button(stale, '保存助手').click()
  await checkNotice(stale)
  assert.equal(await stale.getByLabel('助手名称').inputValue(), '测试')
})

test('user management grants a plan to the selected workspace and displays its expiry', async t => {
  const { enterWorkspace, errors, plans } = await setupBilling(t)
  plans.push({ id: 'monthly', name: '标准版', revision: 1, billing_interval: 'month', status: 'active' })
  const admin = await enterWorkspace('grant-admin', ['platform.users.read', 'platform.billing.read', 'platform.billing.manage'])
  const reader = await enterWorkspace('grant-reader', ['platform.users.read', 'platform.billing.read'])
  const year = new Date().getUTCFullYear() + 2
  const localExpiry = year + '-02-03T11:45'
  const utcExpiry = year + '-02-03T03:45:00.000Z'
  let granted
  const user = { id: 'member', email: 'member@example.com', display_name: '会员账户', status: 'active', created_at: '2026-01-01T00:00:00Z' }
  for (const page of [admin, reader]) {
    await page.route('**/test-api/admin/platform/users?*', route => route.fulfill({json: {
      items: [{...user, membership: {state: granted ? 'active' : 'none', expires_at: granted?.expires_at}}], total: 1,
    }}))
  }
  await admin.route('**/test-api/admin/billing/plans', route => route.fulfill({json: plans}))
  await admin.route('**/test-api/admin/billing/users/member/membership', route => {
    const req = route.request()
    if (req.method() === 'GET') return route.fulfill({json: [
      {id: 'personal', name: '个人工作空间', term_ends_at: null},
      {id: 'team', name: '团队工作空间', term_ends_at: null},
    ]})
    assert.match(req.headers()['idempotency-key'], /^[a-f0-9-]{36}$/)
    granted = req.postDataJSON()
    return route.fulfill({status: 201, json: {plan_name: '标准版', current_period_end: granted.expires_at}})
  })
  await button(reader, '用户管理').click()
  await reader.getByRole('cell', {name: '未开通'}).waitFor()
  assert.equal(await button(reader, '开通会员').count(), 0)
  await button(admin, '用户管理').click()
  await button(admin.getByRole('row').filter({hasText: user.email}), '开通会员').click()
  const form = admin.getByRole('dialog', {name: '开通会员'})
  await form.getByRole('option', {name: '团队工作空间'}).waitFor({state:'attached'})
  assert.equal(await form.getByLabel('工作空间',{exact:true}).inputValue(), '')
  assert.equal(await button(form, '确认开通').isEnabled(), false)
  await form.getByLabel('工作空间',{exact:true}).selectOption('team')
  await form.getByLabel('有效期').selectOption('custom')
  await form.getByLabel('到期时间（北京）').fill(localExpiry)
  await form.getByLabel('开通备注（选填）').fill('客服赠送')
  await button(form, '确认开通').click()
  await admin.getByRole('cell', {name: '会员有效'}).waitFor()
  assert.match(await admin.getByRole('row').filter({hasText:user.email}).innerText(), /11:45/)
  assert.deepEqual(granted, {tenant_id:'team', plan_id:'monthly', expires_at:utcExpiry, reason:'客服赠送'})
  assert.deepEqual(errors, [])
})

test('a multi-file knowledge upload checks the total before sending the first file', async t => {
  const { enterWorkspace, knowledgeBases, errors } = await setupBilling(t)
  const mib = 1024 ** 2
  knowledgeBases.push({id:'kb-limit', name:'产品手册', description:'', enabled:true, documents_count:0,
    embedding_source:'platform', embedding_dimensions:1536, max_upload_bytes:20*mib})
  const page = await enterWorkspace('knowledge-member', [])
  await page.route('**/knowledge-bases/kb-limit/usage', route => route.fulfill({json: {
    active_chunks:0, embedding_tokens:0, embedding_requests:0, retrieval_requests:0, storage_bytes:0,
  }}))
  let requests = 0
  await page.route('**/knowledge-bases/kb-limit/documents/upload', route => {
    requests++
    return route.fulfill({status:202,json:{id:'doc-'+requests}})
  })
  await button(page, '知识库').click()
  await page.getByText('管理知识库 →', {exact:true}).click()
  await page.getByText(/合计不超过 20 MB/).waitFor()
  async function pick(sizes) {
    const [chooser] = await Promise.all([page.waitForEvent('filechooser'), button(page,'上传文件').click()])
    await chooser.setFiles(sizes.map((size,i)=>({name:'file-'+i+'.txt',mimeType:'text/plain',buffer:Buffer.alloc(size,65+i)})))
  }
  await pick([10*mib, 10*mib+1])
  await page.getByText(/单次上传文件总大小不能超过 20 MB/).waitFor()
  assert.equal(requests, 0)
  await pick([10*mib, 10*mib])
  await page.getByText(/已提交 2 份文档/).waitFor()
  assert.equal(requests, 2)
  assert.deepEqual(errors, [])
})

test('billing managers publish plans and tenants see the effective catalog', async t => {
  const { enterWorkspace, errors, plans } = await setupBilling(t)
  const manager = await enterWorkspace('manager', ['platform.billing.manage'])
  await button(manager, '套餐管理').click()
  await manager.getByText('暂无已发布套餐', { exact: true }).waitFor()
  await manager.getByLabel('套餐名称').fill('年度测试套餐')
  await manager.getByLabel('套餐编码').fill('annual-test')
  await manager.getByLabel('版本号').fill('2')
  await manager.getByLabel('计费周期').selectOption('year')
  await manager.getByLabel('每期价格（人民币元）').fill('219.39')
  const quotas = [
    ['助手数量上限', 'persona_slots', 2], ['每月 AI 点数', 'ai_points', 1234],
  ]
  for (const [label, , units] of quotas) await manager.getByLabel(label).fill(String(units))
  await button(manager, '发布套餐').click()
  await manager.getByRole('status').filter({ hasText: '已发布「年度测试套餐」版本 2' }).waitFor()
  await manager.getByRole('heading', { name: '年度测试套餐' }).waitFor()
  assert.equal(plans.length, 1)
  const [plan] = plans
  assert.equal(plan.currency, 'CNY')
  assert.equal(plan.subscription_price_minor, 21939)
  assert.equal(plan.billing_interval, 'year')
  assert.deepEqual(plan.entitlements, quotas.map(([, resource_code, units]) => ({
    resource_code, unit: resource_code === 'ai_points' ? '点' : '个',
    included_units: units, hard_limit_units: resource_code === 'ai_points' ? null : units,
    overage_rate_minor_per_unit: resource_code === 'ai_points' ? '0.0008' : '0',
    overage_behavior: resource_code === 'ai_points' ? 'prepaid' : 'block',
  })))

  for (const [account, permissions] of [['tenant', []], ['finance-reader', ['platform.billing.read']]]) {
    const viewer = await enterWorkspace(account, permissions)
    await button(viewer, '套餐与账单').click()
    const catalog = viewer.getByRole('region', { name: '可用套餐' })
    await catalog.getByRole('heading', { name: '年度测试套餐' }).waitFor()
    await catalog.getByText('annual-test · v2', { exact: true }).waitFor()
    assert.match(await catalog.innerText(), /219\.39 \/ 年/)
    assert.match(await catalog.innerText(), /1,234/)
    for (const name of ['套餐管理', '管理套餐', '发布套餐']) {
      assert.equal(await button(viewer, name).count(), 0)
    }
  }
  const records = await enterWorkspace('records', ['platform.users.read', 'platform.billing.read', 'platform.billing.manage'])
  await button(records, '用户管理').click()
  await records.getByRole('table').getByText('records@example.invalid', { exact: true }).waitFor()
  await button(records, '订单管理').click()
  await records.getByText('暂无订单。', { exact: true }).waitFor()
  assert.equal(await button(records, '执行对账').count(), 0)
  await button(records, '日终对账').click()
  await records.getByLabel('账单渠道').selectOption('simulator')
  const utcInput = records.getByLabel('账单日（UTC）')
  await utcInput.fill('2099-12-31')
  assert.equal(await utcInput.evaluate(input => input.validity.rangeOverflow), true)
  const shopper = await enterWorkspace('checkout-owner', [])
  assert.equal(await button(shopper, '订单管理').count(), 0)
  assert.equal(await button(shopper, '用户管理').count(), 0)
  await button(shopper, '套餐与账单').click()
  await button(shopper, '选择套餐并支付').click()
  assert.equal(await shopper.getByLabel('套餐版本').inputValue(), plan.id)
  await button(shopper, '微信扫码支付').waitFor()
  await shopper.getByLabel('支付方式').selectOption('alipay_page')
  await button(shopper, '支付宝支付').waitFor()
  assert.deepEqual(errors, [])
})

test('workspace owners top up directly from the billing transactions tab', async t => {
  const { enterWorkspace, errors, orderRequests } = await setupBilling(t)
  const shopper = await enterWorkspace('topup-owner', [])
  await button(shopper, '套餐与账单').click()
  await button(shopper, '交易与账单').click()
  assert.equal(await shopper.getByLabel('交易类型').inputValue(), 'topup')
  await shopper.getByLabel('支付方式').selectOption('alipay_page')
  const amount = shopper.getByLabel('充值金额（CNY）')
  await amount.fill('9.99')
  await button(shopper, '支付宝支付').click()
  assert.equal(await amount.evaluate(input => input.validity.rangeUnderflow), true)
  assert.equal(orderRequests.length, 0)
  await amount.fill('10')
  await button(shopper, '支付宝支付').click()
  const checkout = shopper.getByRole('region', { name: '支付宝收银台' })
  await checkout.getByText('支付宝支付 CNY 10.00', { exact: true }).waitFor()
  await checkout.getByRole('link', { name: '打开支付宝收银台' }).waitFor()
  await button(shopper, '关闭').click()
  await shopper.getByLabel('支付方式').selectOption('wechat_native')
  await amount.fill('10.01')
  await button(shopper, '微信扫码支付').click()
  await shopper.getByRole('img', { name: '微信支付订单二维码' }).waitFor()
  assert.deepEqual(orderRequests, [
    { kind: 'topup', amount_minor: 1000, channel: 'alipay_page' },
    { kind: 'topup', amount_minor: 1001, channel: 'wechat_native' },
  ])
  assert.deepEqual(errors, [])
})

test('an unpaid Alipay plan order can coexist with a new WeChat checkout', async t => {
  const { enterWorkspace, errors, plans, orderRequests } = await setupBilling(t)
  const plan = {
    id: 'standard', code: 'standard', name: '标准版', revision: 1, status: 'active',
    billing_interval: 'month', currency: 'CNY', currency_exponent: 2, subscription_price_minor: 8900, entitlements: [],
  }
  plans.push(plan)
  const page = await enterWorkspace('plan-buyer', [])
  await button(page, '套餐与账单').click()
  await button(page, '选择套餐并支付').click()
  const channel = page.getByLabel('支付方式')
  await channel.selectOption('alipay_page')
  await button(page, '支付宝支付').click()
  const cashier = page.getByRole('region', { name: '支付宝收银台' })
  const qr = page.getByRole('region', { name: '微信支付二维码' })
  await cashier.getByText(/order-1/).waitFor()
  await page.getByLabel('套餐版本').selectOption(plan.id)
  await channel.selectOption('wechat_native')
  await button(page, '微信扫码支付').click()
  await qr.getByText(/order-2/).waitFor({ timeout: 5000 })
  assert.equal(await cashier.count(), 0)
  assert.equal(await page.getByLabel('套餐版本').inputValue(), plan.id)
  const rows = page.getByRole('row')
  await button(rows.filter({ hasText: 'order-1' }), '继续支付宝支付').click()
  assert.match(await cashier.getByRole('link').getAttribute('href'), /order=order-1$/)
  await button(rows.filter({ hasText: 'order-2' }), '继续微信支付').click()
  await qr.getByText(/order-2/).waitFor()
  assert.deepEqual(orderRequests, [
    { kind: 'purchase', plan_id: plan.id, channel: 'alipay_page' },
    { kind: 'purchase', plan_id: plan.id, channel: 'wechat_native' },
  ])
  const resultRequest = page.waitForRequest(req => req.method() === 'POST' && req.url().endsWith('/order-1/query'))
  await button(rows.filter({ hasText: 'order-1' }), '查询支付结果').click()
  await resultRequest
  await page.getByRole('status').filter({hasText:'等待付款'}).waitFor()
  assert.deepEqual(errors, [])
})

test('customers see refund decisions and finance managers issue original-channel refunds', async t => {
  const { enterWorkspace, errors } = await setupBilling(t)
  const buyer = await enterWorkspace('refund-buyer', [])
  const staff = await enterWorkspace('refund-staff', [
    'platform.billing.read', 'platform.billing.manage', 'platform.users.read', 'platform.models.read',
  ])
  const reader = await enterWorkspace('refund-reader', ['platform.billing.read'])
  const order = {
    id: 'paid-order', kind: 'purchase', provider: 'alipay_page', state: 'paid', amount_minor: 8900,
    refunded_minor: 0, refunds: [], currency: 'CNY', currency_exponent: 2, tenant_id: 'buyer-tenant',
    created_at: '2026-12-03T09:00:00Z', plan_name: '标准版', billing_interval: 'month',
  }
  const events = []
  await buyer.route('**/test-api/billing/statement*', route => route.fulfill({json: {orders: [order], ledger: []}}))
  await buyer.route('**/test-api/billing/orders/paid-order/refunds', route => {
    const body = route.request().postDataJSON()
    events.push(['request', body.amount_minor, body.reason])
    const item = {...body, id: 'request-' + events.length, state: 'requested', origin: 'customer'}
    order.refunds.unshift(item)
    return route.fulfill({status: 201, json: item})
  })
  for (const p of [staff, reader]) {
    await p.route(/\/test-api\/admin\/billing\/orders(?:\?|$)/, route => {
      const filter = new URL(route.request().url()).searchParams.get('refund_state')
      const items = !filter || order.refunds.some(r => r.state === filter) ? [order] : []
      return route.fulfill({json: {items, total: items.length}})
    })
  }
  await staff.route(/\/test-api\/admin\/billing\/orders\/paid-order\/refunds/, route => {
    const body = route.request().postDataJSON()
    const id = route.request().url().split('/').pop()
    const item = order.refunds.find(r => r.id === id)
    if (item) {
      events.push([body.action, body.note])
      item.state = body.action === 'reject' ? 'rejected' : 'pending'
      item.review_note = body.note
      return route.fulfill({json: item})
    }
    events.push(['direct', body.amount_minor])
    const direct = {id: 'direct', amount_minor: body.amount_minor, state: 'pending', origin: 'platform'}
    order.refunds.unshift(direct)
    return route.fulfill({status: 201, json: direct})
  })
  for (const name of ['模型管理', '用户管理', '订单管理', '权限管理']) await button(staff, name).waitFor()
  await staff.route('**/test-api/admin/platform/users?*', route => route.fulfill({json: {
    items: [{id: 'u', email: 'member@example.com', display_name: '会员', status: 'active',
      created_at: order.created_at, tenant_count: 1, membership: {state: 'active', expires_at: '2027-02-03T03:45:00Z'}}],
    total: 1,
  }}))
  await button(staff, '用户管理').click()
  const user = staff.getByRole('row').filter({hasText:'member@example.com'})
  await user.getByText('会员有效', {exact:true}).waitFor()
  assert.match(await user.innerText(), /2027.*2.*3.*11:45/)
  await button(buyer, '套餐与账单').click()
  await button(buyer, '交易与账单').click()
  const apply = async (amount, reason) => {
    await button(buyer, '申请退款').click()
    await buyer.getByLabel('退款金额 · CNY').fill(amount)
    await buyer.getByLabel('退款原因（选填）').fill(reason)
    await buyer.getByRole('button', {name: /提交退款/}).click()
    await buyer.getByRole('status').filter({hasText:/等待管理员审核/}).waitFor()
  }
  await apply('20', '金额有误')
  await button(staff, '订单管理').click()
  await staff.getByLabel('退款状态').selectOption('requested')
  await button(staff, '查询').click()
  await button(staff, '拒绝申请').click()
  await staff.getByLabel('拒绝原因').fill('已与客户核对')
  await button(staff, '确认拒绝').click()
  await staff.getByRole('status').filter({hasText:'已拒绝'}).waitFor()
  await button(buyer, '刷新状态').click()
  await buyer.getByText(/^退款 · 已拒绝.*已与客户核对/).waitFor()
  await apply('10', '重复购买')
  await button(staff, '刷新').click()
  await button(staff, '同意退款').click()
  await button(staff, '确认原路退款').click()
  await staff.getByRole('status').filter({hasText:'退款处理中'}).waitFor()
  await staff.getByLabel('退款状态').selectOption('')
  await button(staff, '查询').click()
  await button(staff, '发起退款').click()
  await staff.getByLabel('退款金额', {exact:true}).fill('5')
  await button(staff, '确认原路退款').click()
  await staff.getByRole('status').filter({hasText:'5.00'}).waitFor()
  await button(reader, '订单管理').click()
  await reader.getByText('paid-order', {exact:true}).waitFor()
  assert.equal(await button(reader, '发起退款').count(), 0)
  assert.deepEqual(events, [['request', 2000, '金额有误'], ['reject', '已与客户核对'],
    ['request', 1000, '重复购买'], ['approve', ''], ['direct', 500]])
  assert.deepEqual(errors, [])
})

test('finance reviews statement availability, four discrepancies and the linked refund action', async t => {
  const { enterWorkspace, errors } = await setupBilling(t)
  const page = await enterWorkspace('statement-manager', ['platform.billing.read','platform.billing.manage'])
  const localId = '00000000-0000-4000-8000-000000000001'
  const diffs = [
    ['internal_entry_missing', null], ['provider_entry_missing', localId],
    ['amount_minor_mismatch', localId], ['multiple_provider_entries', localId],
  ].map(([reason, order_id], i) => ({
    id: 'diff-' + i, kind: 'payment', reference_id: 'reference-' + i, reasons: [reason],
    order_id, local_rows: [], provider_rows: [],
  }))
  const base = { id: 'run', business_date: '2026-12-01', provider: 'alipay_page', merchant_id: 'sample',
    status: 'needs_review', created_at: '2026-12-02T05:00:00Z', totals: {}, matched: [], differences: [] }
  let report = { ...base, statement_status: 'not_ready', statement_message: '渠道尚未生成该日交易账单' }
  const requests = []
  await page.route('**/admin/billing/payment-reconciliations**', async route => {
    const req = route.request()
    if (req.method() === 'POST') {
      requests.push(req.postDataJSON())
      return route.fulfill({ status: 201, json: report })
    }
    return route.fulfill({ json: new URL(req.url()).pathname.endsWith('/run') ? report : [report] })
  })
  const order = {id:localId,kind:'purchase',provider:'alipay_page',currency:'CNY',currency_exponent:2,
    amount_minor:1000,refunded_minor:200,state:'partially_refunded',benefit_status:'conflict_partial',
    tenant_id:'sample-tenant',created_at:base.created_at,refunds:[]}
  const filters = []
  await page.route('**/admin/billing/orders?**', async route => {
    const params = new URL(route.request().url()).searchParams
    filters.push(Object.fromEntries(params))
    return route.fulfill({json:{total:1,items:[order]}})
  })
  await button(page,'订单管理').click()
  await page.getByLabel('会员权益').selectOption('pending')
  await button(page,'查询').click()
  await page.getByText('权益待处理 · 已部分退款').waitFor()
  assert.equal(filters.at(-1).benefit,'pending')
  await button(page,'日终对账').click()
  await page.getByLabel('账单渠道').selectOption('alipay_page')
  await page.getByLabel('账单日（北京时间）').fill(base.business_date)
  await button(page,'执行对账').click()
  await page.getByRole('status').filter({hasText:'账单尚未生成'}).waitFor()
  assert.equal(requests.at(-1).provider,'alipay_page')
  assert.equal(await page.getByText('无差异',{exact:true}).count(),0)
  report = {...base,statement_status:'fetch_failed',statement_message:'渠道连接超时'}
  await button(page,'执行对账').click()
  await page.getByRole('status').filter({hasText:'账单获取失败'}).waitFor()
  assert.equal(await page.getByText('无差异',{exact:true}).count(),0)
  const mismatch = '支付宝账单笔数不一致（汇总 1 笔，明细 0 笔）'
  report = {...base,statement_status:'invalid_statement',statement_message:mismatch}
  await button(page,'执行对账').click()
  await page.getByRole('status').filter({hasText:'账单校验失败'}).waitFor()
  await page.getByRole('row').filter({hasText:mismatch}).waitFor()
  await page.locator('section').filter({has:page.getByText(base.business_date+' 对账报告')})
    .getByText(mismatch,{exact:true}).waitFor()
  assert.equal(await page.getByText('无差异',{exact:true}).count(),0)
  report = {...base,statement_status:'verified',status:'completed',source_count:0,local_count:0}
  await button(page,'执行对账').click()
  await page.getByRole('status').filter({hasText:'无差异'}).waitFor()
  report = {...base,statement_status:'verified',differences:diffs}
  await button(page,'执行对账').click()
  await page.getByRole('status').filter({hasText:'存在差异'}).waitFor()
  for (const [i,label] of ['仅渠道有记录','仅平台有记录','金额不符','流水重复'].entries()) {
    await button(page,label+'（1）').click()
    await page.getByText('reference-'+i,{exact:false}).first().waitFor()
    assert.equal(await button(page,'查看本地订单').count(),i===0?0:1)
  }
  await button(page,'查看本地订单').click()
  await page.getByText(localId,{exact:true}).waitFor()
  assert.equal(filters.at(-1).q,localId)
  assert.equal(filters.at(-1).benefit,undefined)
  await button(page,'发起退款').click()
  assert.equal(await page.getByLabel('退款金额',{exact:true}).inputValue(),'8.00')
  assert.deepEqual(errors,[])
})
