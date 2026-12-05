import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'
import { chromium } from 'playwright-core'

const assets = new URL('../../api/app/web_chat/assets/', import.meta.url)

test('a visitor renews, retries a lost response, and can write again after erasure', async t => {
  const browser = await chromium.launch({ executablePath: process.env.CHROME_BIN })
  t.after(() => browser.close())
  const page = await browser.newPage()
  const base = 'https://chat.example.test/web-chat/site/'
  const attempts = []
  const items = []
  let releaseStart
  const startGate = new Promise(resolve => { releaseStart = resolve })
  let accessVersion = 0
  let loseResponse = false
  let erase = false
  const invalid = { detail: { code: 'invalid_visitor' } }
  await page.route('https://chat.example.test/**', async route => {
    const req = route.request()
    const path = new URL(req.url()).pathname
    if (path.endsWith('/') || path.startsWith('/web-assets/')) {
      const file = path.endsWith('/') ? 'chat.html' : path.split('/').pop()
      const type = { html: 'text/html', js: 'text/javascript', css: 'text/css' }
      return route.fulfill({ contentType: type[file.split('.').pop()], body: await readFile(new URL(file, assets)) })
    }
    if (path.endsWith('/session')) {
      const mode = req.headers()['x-web-session']
      const headers = {}
      if (mode === 'start') {
        await startGate
        headers['set-cookie'] = 'resume=test; Path=/web-chat/site/session; HttpOnly; Secure; SameSite=None; Partitioned'
      } else if (mode !== 'resume' || !(await req.headerValue('cookie'))?.includes('resume=test')) {
        return route.fulfill({ status: 401, json: invalid })
      }
      return route.fulfill({ headers, json: { token: 'access-' + ++accessVersion, conversation_id: 'original' } })
    }
    if (req.headers().authorization !== 'Bearer access-' + accessVersion) {
      return route.fulfill({ status: 401, json: invalid })
    }
    if (path.endsWith('/history')) {
      return route.fulfill({ json: { name: '官网客服', state: 'open', items, total: items.length } })
    }
    assert.ok(path.endsWith('/messages'))
    const { event_id: id, text } = req.postDataJSON()
    attempts.push(id)
    if (erase) {
      erase = false
      return route.fulfill({ status: 410, json: { detail: { code: 'inbox_content_erased' } } })
    }
    if (!items.some(item => item.id === id)) {
      items.push({ id, role: 'customer', text, created_at: '2026-12-05T00:00:00Z' })
    }
    if (loseResponse) {
      loseResponse = false
      return route.abort('connectionreset')
    }
    return route.fulfill({ json: { state: 'open' } })
  })
  await page.goto(base)
  const send = page.locator('#send')
  const input = page.locator('#text')
  await input.fill('预算 3800 元')
  releaseStart()
  await page.waitForSelector('#send:enabled')
  assert.equal(await input.inputValue(), '预算 3800 元')
  accessVersion++ // The next request must renew before delivery.
  loseResponse = true
  await send.click()
  await page.waitForSelector('#text[readonly]')
  await page.getByRole('button', { name: '重试' }).waitFor()
  await page.reload()
  await page.getByText('预算 3800 元', { exact: true }).waitFor()
  await page.waitForSelector('#text:not([readonly])')
  assert.equal(attempts.length, 2)
  assert.equal(attempts[0], attempts[1])
  assert.equal(await page.locator('#messages article').count(), 1)

  erase = true
  await input.fill('已清除的消息')
  await send.click()
  await page.getByText('原消息已删除或过期，您可以发送新消息。').waitFor()
  assert.equal(await input.inputValue(), '')
  await page.reload()
  await page.waitForSelector('#send:enabled')
  assert.equal(attempts.length, 3)
  await input.fill('新的问题')
  await send.click()
  await page.getByText('新的问题', { exact: true }).waitFor()
  assert.equal(attempts.length, 4)
  assert.notEqual(attempts[2], attempts[3])
  assert.equal(await page.locator('#messages article').count(), 2)
})
