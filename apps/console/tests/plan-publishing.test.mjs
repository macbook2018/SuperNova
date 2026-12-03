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
  const errors = []
  const orderRequests = []

  async function enterWorkspace(account, permissions) {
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
        legacy_unmetered: false, subscription: null, resources: [],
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
        if (!checkout) return route.fulfill({ json: order })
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

  return { enterWorkspace, errors, plans, orderRequests }
}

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
    ['人格数量上限', 'persona_slots', 2], ['每月 AI 点数', 'ai_points', 1234],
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
  await button(records, '用户记录').click()
  await records.getByRole('table').getByText('records@example.invalid', { exact: true }).waitFor()
  await button(records, '订单记录').click()
  await records.getByText('暂无订单。', { exact: true }).waitFor()
  assert.equal(await button(records, '执行对账').count(), 0)
  await button(records, '日终对账').click()
  const utcInput = records.getByLabel('交易日（UTC）')
  await utcInput.fill('2099-12-31')
  assert.equal(await utcInput.evaluate(input => input.validity.rangeOverflow), true)
  const shopper = await enterWorkspace('checkout-owner', [])
  assert.equal(await button(shopper, '订单记录').count(), 0)
  assert.equal(await button(shopper, '用户记录').count(), 0)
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
  assert.deepEqual(errors, [])
})
