import assert from 'node:assert/strict'
import test from 'node:test'
import { chromium } from 'playwright-core'
import { createServer } from 'vite'

test('a member reopens local turns when the optional archive is unavailable', async t => {
  const server = await createServer({
    server: { host: '127.0.0.1', port: 0 },
    define: { 'import.meta.env.VITE_API_BASE_URL': JSON.stringify('/test-api') },
  })
  await server.listen()
  t.after(() => server.close())
  const browser = await chromium.launch({ executablePath: process.env.CHROME_BIN })
  t.after(() => browser.close())
  const page = await browser.newPage()
  const user = { id: 'agent-a', display_name: '坐席', email: 'agent@example.invalid' }
  const tenant = { id: 'tenant', role: 'member', name: '演示空间' }
  const cid = '11111111-1111-4111-8111-111111111111'
  const updated = '2026-12-01T10:38:00Z'
  const conversation = { id: cid, title: '陈女士', external_id: 'wxid_qa', platform: 'wechat',
    source_name: '小天服务号', kind: 'private', state: 'waiting', assignee_id: null,
    assignee_name: null, updated_at: updated, unread: 1, preview: '预算是 3800 元' }
  const messages = ['本次预算是 3800 元', '预算是 3800 元'].map((text, index) => ({
    id: String(index + 1), seq: index + 1, role: index ? 'assistant' : 'customer',
    sender_id: index ? 'bot' : 'peer', sender_name: index ? '小天' : '陈女士', text,
    created_at: updated, delivery: index ? 'gateway_returned' : 'received',
  }))
  await page.addInitScript(s => localStorage.setItem('supernova.auth.session.v1', JSON.stringify(s)),
    { user, tenant, access_token: 'test-session' })
  await page.route('https://**/*', route => route.abort())
  await page.route('**/test-api/**', async route => {
    const url = new URL(route.request().url())
    const path = url.pathname.slice('/test-api'.length)
    if (path === '/auth/me') return route.fulfill({ json: { user, tenant } })
    if (path === '/admin/platform/access') return route.fulfill({ json: { permissions: [] } })
    if (['/usage/summary', '/billing/entitlements'].includes(path)) return route.fulfill({ body: 'null' })
    if (path === '/inbox/settings') return route.fulfill({ json: { enabled: true, retention_days: 30 } })
    if (path === '/inbox/astrbot/instances') return route.fulfill({ status: 503, json: { detail: { message: '历史实例暂时不可用' } } })
    if (path === '/inbox/conversations') return route.fulfill({ json: { total: 1, items: [conversation] } })
    if (path.endsWith('/messages')) return route.fulfill({ json: { total: 2, items: messages } })
    if (path.endsWith('/read')) {
      assert.equal(url.searchParams.get('through_seq'), '2')
      conversation.unread = 0
      return route.fulfill({ json: { state: conversation.state } })
    }
    if (path.endsWith('/claim')) {
      conversation.state = 'human'
      conversation.assignee_id = user.id
      conversation.assignee_name = user.display_name
      return route.fulfill({ json: { state: 'human', assignee_id: user.id } })
    }
    return route.fulfill({ json: [] })
  })
  await page.goto(server.resolvedUrls.local[0])
  await page.getByRole('button', { name: '对话记录', exact: true }).click()
  await page.locator('.conversation-row').filter({ hasText: '陈女士' }).click()
  await page.getByText('网关已返回', { exact: true }).waitFor()
  await page.locator('.conversation-row .count').waitFor({ state: 'detached' })
  assert.equal(await page.getByRole('button', { name: '删除会话' }).count(), 0)
  await page.reload()
  await page.getByText('本次预算是 3800 元', { exact: true }).waitFor()
  await page.getByRole('button', { name: '接手会话' }).click()
  await page.locator('.thread-title .state-label').getByText('人工接待').waitFor()
  assert.equal(await page.locator('.owner').innerText(), '坐席')
})
