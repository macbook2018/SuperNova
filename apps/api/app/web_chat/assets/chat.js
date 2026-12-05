const $ = (selector) => document.querySelector(selector)
const base = location.pathname
const storageKey = 'supernova-visitor:' + base
const pendingKey = storageKey + ':pending'
const stateNames = {
  open: 'AI 助手接待中',
  waiting: '等待人工接待 · 您可以继续留言',
  human: '人工客服接待中',
  closed: '接待已结束 · 发送消息可再次咨询',
}
const roles = { customer: '您', assistant: 'AI 助手', human: '人工客服' }
let token,
  pending,
  busy = false,
  refreshing = false,
  page = 1,
  generation = 0
let previous = ''
const feedback = (text) => {
  $('#feedback').textContent = text
}

async function request(path, body) {
  const headers = {}
  if (token) headers.Authorization = 'Bearer ' + token
  if (body) headers['Content-Type'] = 'application/json'
  const res = await fetch(base + path, {
    method: body ? 'POST' : 'GET',
    headers,
    body: body ? JSON.stringify(body) : undefined,
    cache: 'no-store',
  })
  const data = await res.json()
  if (!res.ok) {
    const err = new Error(data.detail?.message || '连接暂时中断，请稍后重试')
    err.code = data.detail?.code
    throw err
  }
  return data
}

function setState(state) {
  $('#state').textContent = stateNames[state]
  $('#handoff').disabled = ['human', 'waiting', 'closed'].includes(state)
  $('#text').placeholder =
    state === 'waiting' ? '请留言，客服接手后会在这里回复…' : '请输入您的问题…'
}

function render(items, total) {
  const list = $('#messages'),
    scroll = $('.history')
  $('#earlier').hidden = page * 50 >= total
  $('#latest').hidden = page === 1
  const fingerprint = items.map((item) => item.id).join()
  if (fingerprint === previous) return
  const bottom =
    scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 70
  const first = list.firstElementChild
  const offset = first?.getBoundingClientRect().top
  const nodes = items.map((m) => {
    const article = document.createElement('article'),
      label = document.createElement('small')
    const p = document.createElement('p')
    article.className = m.role
    article.dataset.message = m.id
    label.textContent =
      roles[m.role] +
      ' · ' +
      new Date(m.created_at).toLocaleTimeString('zh-CN', {
        hour: '2-digit',
        minute: '2-digit',
      })
    p.textContent = m.text
    article.append(label, p)
    return article
  })
  list.replaceChildren(...nodes)
  if (bottom || !previous) scroll.scrollTop = scroll.scrollHeight
  else if (first && offset !== undefined) {
    const anchor = nodes.find(
      (n) => n.dataset.message === first.dataset.message,
    )
    if (anchor) scroll.scrollTop += anchor.getBoundingClientRect().top - offset
  }
  previous = fingerprint
}

async function refresh() {
  if (!token || refreshing) return
  refreshing = true
  const epoch = generation
  try {
    const data = await request('history?page=' + page)
    if (epoch !== generation) return
    $('h1').textContent = data.name
    document.title = data.name + ' · 在线客服'
    setState(data.state)
    render(data.items, data.total)
    if (!pending && !busy) feedback('')
  } catch (err) {
    if (err.code === 'invalid_visitor') {
      localStorage.removeItem(storageKey)
      $('#send').disabled = true
      $('#handoff').disabled = true
      token = null
      feedback('会话凭证已失效，请刷新后开始新咨询')
    } else feedback(err.message)
  } finally {
    refreshing = false
  }
}

async function sendPending() {
  if (!pending || busy || !token) return
  busy = true
  $('#send').disabled = true
  feedback('正在发送…')
  try {
    const result = await request('messages', pending)
    generation++
    page = 1
    setState(result.state)
    sessionStorage.removeItem(pendingKey)
    pending = null
    $('#text').readOnly = false
    $('#text').value = ''
    feedback('')
    await refresh()
  } catch (err) {
    feedback(
      err.code === 'idempotency_in_progress'
        ? err.message
        : '发送尚未确认，可重试同一条消息。' + err.message,
    )
  } finally {
    busy = false
    $('#send').textContent = pending ? '重试' : '发送'
    $('#send').disabled = !token
  }
}

$('form').onsubmit = async (e) => {
  e.preventDefault()
  if (!token || busy) return
  const text = $('#text').value.trim()
  if (!text) return
  if (!pending) {
    pending = { event_id: crypto.randomUUID(), text }
    sessionStorage.setItem(pendingKey, JSON.stringify({ token, message: pending }))
    $('#text').readOnly = true
  }
  await sendPending()
}
$('#text').onkeydown = (e) => {
  if (
    e.key === 'Enter' &&
    !e.isComposing &&
    !e.shiftKey &&
    matchMedia('(pointer:fine)').matches
  ) {
    e.preventDefault()
    $('form').requestSubmit()
  }
}
$('#handoff').onclick = async () => {
  try {
    const data = await request('handoff', {})
    generation++
    setState(data.state)
    await refresh()
  } catch (err) {
    feedback(err.message)
  }
}
$('#earlier').onclick = async () => {
  if (!refreshing) {
    page++
    await refresh()
  }
}
$('#latest').onclick = async () => {
  if (!refreshing) {
    page = 1
    await refresh()
  }
}
let starting = false
window.addEventListener('online', () => {
  if (!token) start()
  else if (pending) sendPending()
  else refresh()
})
setInterval(() => {
  if (!document.hidden && navigator.onLine) refresh()
}, 3000)
async function start() {
  if (starting) return
  starting = true
  try {
    token = localStorage.getItem(storageKey)
    if (!token) {
      sessionStorage.removeItem(pendingKey)
      token = (await request('session', {})).token
      localStorage.setItem(storageKey, token)
    }
    await refresh()
    if (!token) return
    const saved = JSON.parse(sessionStorage.getItem(pendingKey) || 'null')
    pending = saved?.token === token ? saved.message : null
    $('#send').disabled = false
    if (pending) {
      $('#text').value = pending.text
      $('#text').readOnly = true
      await sendPending()
    }
  } catch (err) {
    token = null
    const blockedStorage = err.name === 'SecurityError' || err.name === 'QuotaExceededError'
    feedback(blockedStorage ? '当前浏览器限制会话存储，请在独立窗口咨询。' : err.message)
    $('#standalone').hidden = window.top === window.self
    $('#state').textContent = '暂时无法连接'
  } finally {
    starting = false
  }
}
start()
