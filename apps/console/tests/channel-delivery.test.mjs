import assert from 'node:assert/strict'
import test from 'node:test'
import { chromium } from 'playwright-core'
import { createServer } from 'vite'

test('a member compares live channel counters without mixing accounts or disclosing contact data', async t => {
  const server = await createServer({
    server: { host: '127.0.0.1', port: 0 },
    define: { 'import.meta.env.VITE_API_BASE_URL': JSON.stringify('/test-api') },
  })
  await server.listen()
  t.after(() => server.close())
  const browser = await chromium.launch({ executablePath: process.env.CHROME_BIN })
  t.after(() => browser.close())
  const page = await browser.newPage()
  const user = { id: 'member', display_name: '只读成员', email: 'member@example.invalid' }
  const tenant = { id: 'tenant', role: 'member', name: '测试空间' }
  await page.addInitScript(session => {
    localStorage.setItem('supernova.auth.session.v1', JSON.stringify(session))
    Object.defineProperty(navigator, 'clipboard', { value: { writeText: text => { window.copied = text } } })
  }, { access_token: 'session-test', user, tenant })
  const direct = {
    id: '66a6f818-cdbc-491e-ad52-521f9755583c', name: '私人咨询', mode: 'wextool', platform: 'wechat',
    source_account_id: 'source', account_wxid: 'wxid_secret', persona_id: 'persona', persona_slug: 'persona-secret',
    api_key_id: 'key-private', can_manage: false, enabled: true, private_enabled: true,
    audio_missing: [], group_rules: {}, received_count: 10, sent_count: 8, failed_count: 1,
    status: 'connected', last_error_code: null,
  }
  const official = { ...direct, id: 'a2748a64-8d07-4433-9ed5-c2e1bce23316', name: '外部客服', mode: 'official', platform: 'wecom_kf' }
  let releaseRead
  let holdRead = false
  await page.route('https://**/*', route => route.abort())
  await page.route('**/test-api/**', async route => {
    const req = route.request()
    const path = new URL(req.url()).pathname.slice('/test-api'.length)
    assert.equal(req.method(), 'GET')
    assert.equal(req.headers().authorization, 'Bearer session-test')
    if (path === '/auth/me') return route.fulfill({ json: { user, tenant } })
    if (['/usage/summary', '/billing/entitlements'].includes(path)) return route.fulfill({ body: 'null' })
    if (path === '/admin/platform/access') return route.fulfill({ json: { permissions: [] } })
    if (path === '/channel-accounts') return route.fulfill({ json: [direct, official] })
    if (path === '/channel-accounts/' + direct.id) {
      if (holdRead) await new Promise(resolve => { releaseRead = resolve })
      return route.fulfill({ json: direct })
    }
    if (path === '/channel-accounts/' + official.id) return route.fulfill({ json: official })
    if (path.endsWith('/setup')) return route.fulfill({ json: { configured: false, callback_verified: false, callback_path: '/callback' } })
    return route.fulfill({ json: [] })
  })
  await page.goto(server.resolvedUrls.local[0])
  const button = name => page.getByRole('button', { name, exact: true })
  await button('绑定渠道').click()
  await button('微信账号').click()
  await button('开始收发验证').waitFor()
  assert.equal(await button('编辑设置').count(), 0)
  direct.received_count += 5 // the list view is older than the first detail GET
  await button('开始收发验证').click()
  await button('查看验证结果').click()
  const results = page.getByRole('region', { name: '收发验证' })
  const values = results.locator('dd')
  await values.first().waitFor()
  assert.deepEqual(await values.allTextContents(), ['0', '0', '0'])
  direct.received_count++
  direct.sent_count++
  await button('查看验证结果').click()
  await results.getByText('1', { exact: true }).first().waitFor()
  assert.deepEqual(await values.allTextContents(), ['1', '1', '0'])
  await button('复制验证摘要').click()
  const copied = await page.evaluate(() => window.copied)
  const report = JSON.parse(copied)
  assert.equal(report.channel_id, direct.id)
  assert.equal(report.terminal_delivery, 'unverified')
  assert.doesNotMatch(copied, /wxid_secret|persona-secret|key-private|session-test|私人咨询/)

  direct.api_key_id = 'rotated-test-key'
  await button('查看验证结果').click()
  await page.getByText('验证期间渠道绑定已更改，请重新开始。', { exact: true }).waitFor()
  assert.equal(await button('复制验证摘要').count(), 0)
  await button('开始收发验证').click()

  // A delayed result from the previous channel must not restore its selection or baseline.
  holdRead = true
  const pending = page.waitForRequest(req => req.url().endsWith('/channel-accounts/' + direct.id))
  await button('查看验证结果').click()
  await pending
  await page.getByRole('button', { name: /外部客服/ }).click()
  await button('开始收发验证').click()
  await button('查看验证结果').waitFor()
  const settled = page.waitForResponse(resp => resp.url().endsWith('/channel-accounts/' + direct.id))
  releaseRead()
  await settled
  official.sent_count-- // asynchronous provider rejection revises an accepted send
  official.failed_count++
  await button('查看验证结果').click()
  await results.getByText('客服接口已接受', { exact: true }).waitFor()
  assert.deepEqual(await values.allTextContents(), ['0', '-1', '1'])
  assert.equal(await page.getByRole('button', { name: /外部客服/ }).getAttribute('aria-pressed'), 'true')
})
