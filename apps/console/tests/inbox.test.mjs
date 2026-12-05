import assert from 'node:assert/strict'
import test from 'node:test'
import { chromium } from 'playwright-core'
import { createServer } from 'vite'

const updated = '2026-12-01T10:38:00Z'
function conversation(platform, index) {
  const wechat = platform === 'wechat'
  return {
    id: (wechat ? '11111111' : '22222222') + '-1111-4111-8111-' + String(index).padStart(12, '0'),
    platform, title: (wechat ? '微信客户' : '网页访客') + index,
    external_id: 'peer-' + index, source_name: wechat ? '小天服务号' : '官网',
    kind: 'private', state: 'open', assignee_id: null, assignee_name: null,
    updated_at: updated, unread: 1, preview: '预算是 3800 元',
  }
}

async function workspace(t, { role = 'owner', wechatCount = 2, webCount = 3, hash = '' } = {}) {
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
  const tenant = { id: 'tenant', role, name: '演示空间' }
  const rows = [
    ...Array.from({ length: wechatCount }, (_, i) => conversation('wechat', i + 1)),
    ...Array.from({ length: webCount }, (_, i) => conversation('web', i + 1)),
  ]
  const deletes = []
  await page.addInitScript(s => localStorage.setItem('supernova.auth.session.v1', JSON.stringify(s)),
    { user, tenant, access_token: 'test-session' })
  await page.route('https://**/*', route => route.abort())
  await page.route('**/test-api/**', async route => {
    const url = new URL(route.request().url())
    const path = url.pathname.slice('/test-api'.length)
    const q = url.searchParams
    if (path === '/auth/me') return route.fulfill({ json: { user, tenant } })
    if (path === '/admin/platform/access') return route.fulfill({ json: { permissions: [] } })
    if (['/usage/summary', '/billing/entitlements'].includes(path)) return route.fulfill({ body: 'null' })
    if (path === '/inbox/settings') return route.fulfill({ json: { enabled: true, retention_days: 30 } })
    if (path === '/inbox/astrbot/instances') return route.fulfill({ status: 503, json: { detail: { message: '历史实例暂时不可用' } } })
    if (path === '/inbox/sources') {
      return route.fulfill({ json: [{ id: 'site', name: q.get('platform') === 'web' ? '官网' : '小天服务号' }] })
    }
    if (path === '/inbox/conversations') {
      const items = rows.filter(r =>
        (!q.has('platform') || r.platform === q.get('platform')) &&
        (!q.has('conversation_id') || r.id === q.get('conversation_id')) &&
        (!q.has('unread') || r.unread > 0))
      const size = Number(q.get('page_size') || 20)
      const start = (Number(q.get('page') || 1) - 1) * size
      return route.fulfill({ json: { total: items.length, items: items.slice(start, start + size) } })
    }
    if (path === '/inbox/conversations/bulk-delete') {
      const body = route.request().postDataJSON()
      const ids = body.conversation_ids
      deletes.push(body)
      for (const id of ids) {
        const index = rows.findIndex(r => r.id === id && r.platform === body.platform)
        assert.notEqual(index, -1)
        rows.splice(index, 1)
      }
      return route.fulfill({ json: { deleted_count: ids.length } })
    }
    const row = rows.find(r => path.split('/')[3] === r.id)
    if (row && path.endsWith('/messages')) {
      const items = ['本次预算是 3800 元', '预算是 3800 元'].map((text, i) => ({
        id: String(i + 1), seq: i + 1, role: i ? 'assistant' : 'customer', text,
        sender_id: i ? 'bot' : 'peer', sender_name: i ? '小天' : row.title,
        created_at: updated, delivery: i ? 'gateway_returned' : 'received',
      }))
      return route.fulfill({ json: { items, total: items.length } })
    }
    if (row && path.endsWith('/read')) {
      assert.equal(q.get('through_seq'), '2')
      row.unread = 0
      return route.fulfill({ json: { state: row.state } })
    }
    if (row && path.endsWith('/claim')) {
      Object.assign(row, { state: 'human', assignee_id: user.id, assignee_name: user.display_name })
      return route.fulfill({ json: { state: row.state, assignee_id: user.id } })
    }
    return route.fulfill({ json: [] })
  })
  await page.goto(server.resolvedUrls.local[0] + hash)
  if (!hash) await page.getByRole('button', { name: '对话记录', exact: true }).click()
  return { page, deletes, rows }
}

test('members reopen WeChat turns and only see agent controls in the web inbox', async t => {
  const { page } = await workspace(t, { role: 'member' })
  await page.getByRole('heading', { name: '微信记录' }).waitFor()
  await page.locator('.conversation-row').filter({ hasText: '微信客户1' }).click()
  await page.getByText('网关已返回', { exact: true }).waitFor()
  await page.locator('.queue-entry.active .count').waitFor({ state: 'detached' })
  assert.equal(await page.locator('.conversation-row').count(), 2)
  assert.equal(await page.getByRole('checkbox').count(), 0)
  assert.equal(await page.getByRole('button', { name: /转人工|接手会话|结束接待|删除会话|批量删除/ }).count(), 0)
  await page.reload()
  await page.getByText('本次预算是 3800 元', { exact: true }).waitFor()
  await page.getByRole('button', { name: '网页记录', exact: true }).click()
  await page.locator('.conversation-row').filter({ hasText: '网页访客1' }).click()
  assert.equal(await page.locator('.conversation-row').count(), 3)
  assert.equal(await page.getByRole('combobox', { name: '网页站点' }).innerText(), '全部网页站点\n官网')
  for (const name of ['转人工', '接手会话', '结束接待']) await page.getByRole('button', { name }).waitFor()
  await page.getByRole('button', { name: '接手会话' }).click()
  await page.locator('.thread-title .state-label').getByText('人工接待').waitFor()
  assert.equal(await page.locator('.owner').innerText(), '坐席')
  await page.getByRole('textbox', { name: '人工回复' }).waitFor()
})

test('owners cancel, switch channels, and delete exactly the checked conversations', async t => {
  const { page, deletes } = await workspace(t)
  const check = name => page.getByRole('checkbox', { name, exact: true })
  const button = name => page.getByRole('button', { name, exact: true })
  const dialog = page.getByRole('dialog')
  await check('全选本页').check()
  await button('批量删除').click()
  await dialog.getByText('删除微信记录中的 2 个会话？').waitFor()
  await dialog.getByRole('button', { name: '取消' }).click()
  assert.equal(deletes.length, 0)
  await button('网页记录').click()
  await check('选择会话 网页访客1').waitFor()
  assert.equal(await button('批量删除').isDisabled(), true)
  await page.locator('.conversation-row').filter({ hasText: '网页访客1' }).click()
  await check('选择会话 网页访客1').check()
  await check('选择会话 网页访客2').check()
  assert.equal(await check('全选本页').evaluate(input => input.indeterminate), true)
  await button('批量删除').click()
  await dialog.getByText('删除网页记录中的 2 个会话？').waitFor()
  await dialog.getByRole('button', { name: '确认删除' }).click()
  await page.getByText('1 个会话', { exact: true }).waitFor()
  await page.getByText('选择会话查看逐轮问答').waitFor()
  assert.deepEqual(deletes[0], { platform: 'web', conversation_ids: [conversation('web', 1).id, conversation('web', 2).id] })
  await button('微信记录').click()
  await page.getByText('2 个会话', { exact: true }).waitFor()
  assert.equal(await button('批量删除').isDisabled(), true)
  await check('全选本页').check()
  await button('批量删除').click()
  await dialog.getByRole('button', { name: '确认删除' }).click()
  await page.getByText('没有匹配的会话').waitFor()
  assert.deepEqual(deletes[1], { platform: 'wechat', conversation_ids: [conversation('wechat', 1).id, conversation('wechat', 2).id] })
  await button('网页记录').click()
  await check('选择会话 网页访客3').waitFor()
  assert.equal(await page.locator('.conversation-row').count(), 1)
})

test('legacy bookmarks route to the matching channel and deleting the last page returns to a valid page', async t => {
  const id = conversation('web', 13).id
  const { page, deletes } = await workspace(t, { webCount: 13, hash: '#inbox/' + id })
  await page.locator('.thread-title h2').getByText('网页访客13').waitFor()
  assert.equal(new URL(page.url()).hash, '#inbox/web/' + id)
  await page.getByRole('checkbox', { name: '全选本页' }).check()
  await page.getByRole('button', { name: '下一页会话' }).click()
  await page.getByRole('checkbox', { name: '选择会话 网页访客13' }).waitFor()
  const bulk = page.getByRole('button', { name: '批量删除' })
  assert.equal(await bulk.isDisabled(), true)
  await page.getByRole('checkbox', { name: '全选本页' }).check()
  await bulk.click()
  await page.getByRole('dialog').getByRole('button', { name: '确认删除' }).click()
  await page.getByText('12 个会话', { exact: true }).waitFor()
  assert.equal(await page.locator('.queue footer').innerText(), '1 / 1')
  assert.equal(await page.locator('.conversation-row').count(), 12)
  assert.deepEqual(deletes, [{ platform: 'web', conversation_ids: [id] }])
})
