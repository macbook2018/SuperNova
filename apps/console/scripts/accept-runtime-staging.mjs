// SSH runs accept-phase7.py --browser; only its test receipts go to stdout.
// Browser commands and responses stay in the two processes' private stdio pipes.
import { spawn } from 'node:child_process'
import { once } from 'node:events'
import { createInterface } from 'node:readline'
import { chromium } from 'playwright-core'

const consoleOrigin = 'https://bot.siyubot.com'
const apiOrigin = 'https://api.siyubot.com'
const permittedOrigins = new Set([consoleOrigin, apiOrigin])

async function newTenantPage(browser, task) {
  const context = await browser.newContext({ serviceWorkers: 'block' })
  await context.route('**/*', route => permittedOrigins.has(new URL(route.request().url()).origin)
    ? route.continue() : route.abort())
  await context.addInitScript(({ origin, token }) => {
    if (location.origin === origin) {
      localStorage.setItem('supernova.auth.session.v1', JSON.stringify({ access_token: token }))
    }
  }, { origin: consoleOrigin, token: task.token })
  const page = await context.newPage()
  page.setDefaultTimeout(25_000)
  const [identity] = await Promise.all([
    page.waitForResponse(response => response.url() === apiOrigin + '/auth/me'
      && response.request().method() === 'GET' && response.ok()),
    page.goto(consoleOrigin, { waitUntil: 'domcontentloaded' }),
  ])
  if ((await identity.json()).tenant.id !== task.tenant) throw new Error('tenant mismatch')
  await page.getByRole('button', { name: '机器人实例', exact: true }).click()
  return page
}

async function perform(page, task) {
  const button = name => page.getByRole('button', { name, exact: true })
  let path, submit, expected
  if (task.action === 'create') {
    await page.getByLabel('实例名称').fill(task.name)
    await page.getByLabel('绑定人格').selectOption(task.persona_id)
    path = '/bot-instances'
    submit = button('创建实例')
    expected = 201
  } else {
    if (!/^[a-f0-9-]{36}$/.test(task.bot)) throw new Error('invalid bot')
    await page.locator(`button[data-bot-id="${task.bot}"]`).click()
    path = '/bot-instances/' + task.bot + '/' + task.action
    if (task.action === 'start') {
      submit = button('启动')
      expected = 202
    } else if (task.action === 'chat') {
      await page.getByLabel('测试消息').fill(task.message)
      submit = button('发送消息')
      expected = 200
    } else throw new Error('unsupported command')
  }
  const [response] = await Promise.all([
    page.waitForResponse(r => r.url() === apiOrigin + path && r.request().method() === 'POST',
      { timeout: 150_000 }),
    submit.click(),
  ])
  if (response.status() !== expected) throw new Error('unexpected HTTP status')
  const result = await response.json()
  if (task.action === 'create') {
    await page.locator(`button[data-bot-id="${result.id}"][aria-pressed="true"]`).waitFor()
  } else if (task.action === 'chat') {
    // Prove the user actually sees the same content and references as the API returned.
    const reply = page.locator('.reply')
    if (!result.reply || !result.citations?.length) throw new Error('empty reply or citations')
    await reply.getByText(result.reply, { exact: true }).waitFor()
    for (const item of result.citations) {
      await reply.getByText(`${item.knowledge_base_name} · ${item.document_name}`, { exact: true }).first().waitFor()
    }
  }
  return result
}

async function main() {
  const [program, ...args] = process.argv.slice(2)
  if (!program) throw new Error('missing transport')
  const browser = await chromium.launch({ executablePath: process.env.CHROME_BIN })
  const child = spawn(program, args, { stdio: ['pipe', 'pipe', 'pipe'] })
  // SSH accepts no interactive input except the structured messages sent below.
  child.stderr.resume()
  child.stdin.on('error', () => {})
  const lines = createInterface({ input: child.stdout, crlfDelay: Infinity })
  const exited = once(child, 'close')
  const tenants = new Map()
  const requiredActions = ['create', 'start', 'chat']
  let browserFailed = false
  try {
    child.stdin.write('{"browser_driver_ready":true}\n')
    for await (const line of lines) {
      let packet
      try { packet = JSON.parse(line) } catch { continue }
      if (!packet || typeof packet !== 'object') continue
      if (!Object.hasOwn(packet, 'browser_task')) {
        if (typeof packet.test === 'string') console.log(JSON.stringify(packet))
        continue
      }
      const task = packet.browser_task
      try {
        if (!tenants.has(task.tenant)) {
          if (tenants.size >= 2 || task.action !== 'create') throw new Error('unexpected tenant')
          tenants.set(task.tenant, { page: await newTenantPage(browser, task), completed: 0 })
        }
        const tenant = tenants.get(task.tenant)
        if (requiredActions[tenant.completed] !== task.action) throw new Error('unexpected action')
        const result = await perform(tenant.page, task)
        tenant.completed++
        child.stdin.write(JSON.stringify({ ok: true, result }) + '\n')
        console.log(JSON.stringify({ test: 'deployed tenant console', action: task.action, status: 'passed' }))
      } catch {
        // Playwright diagnostics may include input text/tokens. Emit no traces or screenshots.
        browserFailed = true
        child.stdin.write('{"ok":false}\n')
        console.error('A deployed console action failed.')
      }
    }
    const [exitCode] = await exited
    if (exitCode !== 0) return exitCode ?? 1
    if (browserFailed || tenants.size !== 2 || [...tenants.values()].some(t => t.completed !== requiredActions.length)) {
      console.error('Missing successful browser receipts for two tenants.')
      return 1
    }
    return 0
  } finally {
    child.kill()
    await browser.close()
  }
}

try {
  process.exitCode = await main()
} catch {
  console.error('Could not complete deployed console acceptance.')
  process.exitCode = 1
}
