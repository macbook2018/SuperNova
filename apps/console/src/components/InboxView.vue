<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import {
  Bot,
  ChevronLeft,
  ChevronRight,
  Inbox,
  MessageCircle,
  Search,
  Settings2,
  UserRound,
  UsersRound,
} from 'lucide-vue-next'
import { ApiError, apiRequest } from '../lib/api'
import { inboxHash, inboxLocation, inboxNames, type InboxPlatform } from '../lib/inbox'
import AstrbotHistory from './AstrbotHistory.vue'

const props = defineProps<{ platform: InboxPlatform; owner: boolean; userId: string }>()
const emit = defineEmits<{
  openInPlatform: [platform: InboxPlatform, id: string]
  notify: [message: string]
}>()
type Row = {
  id: string
  title: string
  external_id: string
  platform: InboxPlatform
  source_name: string
  kind: string
  state: string
  assignee_id: string | null
  assignee_name: string | null
  updated_at: string
  unread: number
  preview: string
}
type Message = {
  seq: number
  id: string
  role: string
  sender_id: string
  sender_name: string
  text: string
  created_at: string
  delivery: string
}
type Option = { id: string; name: string }
type Result<T> = { items: T[]; total: number }
const policy = ref({ enabled: false, retention_days: 30 }),
  draft = ref({ ...policy.value }),
  editing = ref(false)
const sources = ref<Option[]>([]),
  instances = ref<Option[]>([]),
  archived = ref(false)
const rows = ref<Row[]>([]),
  total = ref(0),
  page = ref(1),
  size = 12
const selected = ref<Row | null>(null),
  messages = ref<Message[]>([]),
  messageTotal = ref(0),
  messagePage = ref(1)
const filters = ref({ keyword: '', source_id: '', kind: '', updated_from: '', updated_to: '' })
const tab = ref(''),
  problem = ref(''),
  detailProblem = ref(''),
  busy = ref(false),
  loading = ref(false),
  detailLoading = ref(false)
const checkedIds = ref<string[]>([])
const allChecked = computed(() => rows.value.length > 0 && checkedIds.value.length === rows.value.length)
const deleteDialog = ref<HTMLDialogElement | null>(null)
const pendingIds = ref<string[]>([])
const deleteProblem = ref('')
const tabs = [
  ['', '全部'],
  ['unread', '未读'],
  ['waiting', '待人工'],
  ['human', '接待中'],
  ['closed', '已结束'],
]
const visibleTabs = computed(() => props.platform === 'web' ? tabs : tabs.slice(0, 2))
const states: Record<string, string> = {
  open: 'AI 接待',
  waiting: '待人工',
  human: '人工接待',
  closed: '已结束',
}
const channels: Record<string, string> = {
  wechat: '个人微信',
  web: '网页客服',
}
const roles: Record<string, string> = { customer: '客户', assistant: 'AI 助手', human: '人工客服' }
const statuses: Record<string, string> = {
  received: '已接收',
  pending: '待发送',
  released: '已交给适配器',
  gateway_returned: '网关已返回',
  accepted: '渠道已接受',
  failed: '投递失败',
  suppressed: '已拦截',
}
const canClose = computed(
  () =>
    !!selected.value &&
    selected.value.state !== 'closed' &&
    (props.owner || !selected.value.assignee_id || selected.value.assignee_id === props.userId),
)
const date = (value: string, full = false) =>
  new Date(value).toLocaleString(
    'zh-CN',
    full
      ? {
          year: 'numeric',
          month: '2-digit',
          day: '2-digit',
          hour: '2-digit',
          minute: '2-digit',
          hour12: false,
        }
      : { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false },
  )
let listVersion = 0,
  threadVersion = 0
let active = true
onBeforeUnmount(() => {
  active = false
  ++listVersion
  ++threadVersion
})
function bookmark(id = '') {
  if (active) history.replaceState(null, '', inboxHash(props.platform, id))
}
function editSettings() {
  draft.value = { ...policy.value }
  editing.value = !editing.value
}
function chooseTab(key: string) {
  tab.value = key
  void list(true)
}
function changePage(step: number) {
  page.value += step
  checkedIds.value = []
  void list()
}
async function list(reset = false) {
  if (!active) return
  if (reset) {
    page.value = 1
    selected.value = null
    checkedIds.value = []
    ++threadVersion
    bookmark()
  }
  const version = ++listVersion
  loading.value = true
  problem.value = ''
  const q = new URLSearchParams({ platform: props.platform, page: String(page.value), page_size: String(size) })
  for (const [k, v] of Object.entries(filters.value))
    if (v) {
      q.set(
        k,
        k.startsWith('updated_')
          ? new Date(v + (k === 'updated_to' ? 'T23:59:59.999' : 'T00:00:00')).toISOString()
          : v,
      )
    }
  if (tab.value === 'unread') q.set('unread', 'true')
  else if (tab.value) q.set('state', tab.value)
  try {
    const data = await apiRequest<Result<Row>>('/inbox/conversations?' + q)
    if (version !== listVersion) return
    const lastPage = Math.max(1, Math.ceil(data.total / size))
    if (page.value > lastPage) {
      page.value = lastPage
      checkedIds.value = []
      await list()
      return
    }
    rows.value = data.items
    total.value = data.total
    checkedIds.value = checkedIds.value.filter((id) => data.items.some((row) => row.id === id))
    if (selected.value) {
      const updated = data.items.find((r) => r.id === selected.value?.id)
      if (updated) selected.value = updated
    }
  } catch (e) {
    if (version === listVersion) {
      problem.value = (e as Error).message
      rows.value = []
      total.value = 0
      checkedIds.value = []
    }
  } finally {
    if (version === listVersion) loading.value = false
  }
}
async function open(row: Row, p = 1) {
  if (!active || row.platform !== props.platform) return
  const version = ++threadVersion
  if (selected.value?.id !== row.id) replyText.value = ''
  selected.value = row
  messagePage.value = p
  messages.value = []
  detailProblem.value = ''
  detailLoading.value = true
  bookmark(row.id)
  try {
    const data = await apiRequest<Result<Message>>(
      `/inbox/conversations/${row.id}/messages?page=${p}&page_size=30`,
    )
    if (version !== threadVersion) return
    messages.value = data.items
    messageTotal.value = data.total
    if (row.unread && p === 1) {
      await apiRequest('/inbox/conversations/' + row.id + '/read?through_seq=' + (data.items[data.items.length - 1]?.seq ?? 0), { method: 'POST' })
      if (version === threadVersion) {
        row.unread = 0
        const listed = rows.value.find((item) => item.id === row.id)
        if (listed) listed.unread = 0
        if (tab.value === 'unread') await list()
      }
    }
  } catch (e) {
    if (version === threadVersion) detailProblem.value = (e as Error).message
  } finally {
    if (version === threadVersion) detailLoading.value = false
  }
}
const replyText = ref('')
let draftEvent: { cid:string, text:string, event_id:string } | null = null
async function reply() {
  const row = selected.value
  const text = replyText.value.trim()
  if (!row || !text || busy.value) return
  if (!draftEvent || draftEvent.cid !== row.id || draftEvent.text !== text) {
    draftEvent = { cid:row.id, text, event_id:crypto.randomUUID() }
  }
  busy.value = true
  detailProblem.value = ''
  try {
    await apiRequest('/web-sites/conversations/' + row.id + '/reply', {
      method:'POST', body:JSON.stringify({text, event_id:draftEvent.event_id}),
    })
    if (selected.value?.id === row.id) {
      replyText.value = ''
      await open(row)
    }
    await list()
  } catch(e) { if (selected.value?.id === row.id) detailProblem.value = (e as Error).message }
  finally { busy.value = false }
}
async function action(command: 'handoff' | 'claim' | 'close') {
  const row = selected.value
  if (row?.platform !== 'web' || busy.value) return
  busy.value = true
  detailProblem.value = ''
  try {
    await apiRequest('/inbox/conversations/' + row.id + '/' + command, { method: 'POST' })
    await list()
    if (active && selected.value?.id === row.id) {
      const item = await apiRequest<Result<Row>>('/inbox/conversations?platform=web&conversation_id=' + row.id)
      if (item.items[0] && selected.value?.id === row.id) await open(item.items[0])
    }
  } catch (e) {
    detailProblem.value = (e as Error).message
    await list()
  } finally {
    busy.value = false
  }
}
function togglePage() {
  checkedIds.value = allChecked.value ? [] : rows.value.map((row) => row.id)
}
function askDelete(ids: string[]) {
  if (!props.owner || !ids.length || busy.value) return
  pendingIds.value = [...ids]
  deleteProblem.value = ''
  deleteDialog.value?.showModal()
}
function clearDeletedThread(ids: string[]) {
  if (selected.value && ids.includes(selected.value.id)) {
    ++threadVersion
    selected.value = null
    messages.value = []
    replyText.value = ''
    bookmark()
  }
}
async function deleteConversations() {
  if (!props.owner || busy.value || !pendingIds.value.length) return
  const ids = pendingIds.value
  busy.value = true
  deleteProblem.value = ''
  try {
    const result = await apiRequest<{ deleted_count: number }>('/inbox/conversations/bulk-delete', {
      method: 'POST', body: JSON.stringify({ platform: props.platform, conversation_ids: ids }),
    })
    if (!active) return
    clearDeletedThread(ids)
    checkedIds.value = checkedIds.value.filter((id) => !ids.includes(id))
    deleteDialog.value?.close()
    emit('notify', '已删除 ' + result.deleted_count + ' 个会话')
    await list()
  } catch (e) {
    if (!active) return
    if (e instanceof ApiError && e.code === 'conversation_not_found') {
      clearDeletedThread(ids)
      deleteDialog.value?.close()
      await list()
      if (!problem.value) problem.value = e.message + '，请重新核对后删除。'
    } else {
      deleteProblem.value = (e as Error).message
    }
  } finally {
    busy.value = false
  }
}
async function save() {
  busy.value = true
  try {
    policy.value = await apiRequest('/inbox/settings', {
      method: 'PUT',
      body: JSON.stringify(draft.value),
    })
    editing.value = false
    selected.value = null
    ++threadVersion
    bookmark()
    await list()
  } catch (e) {
    problem.value = (e as Error).message
  } finally {
    busy.value = false
  }
}
onMounted(async () => {
  const initialHash = location.hash
  const route = inboxLocation(initialHash)
  try {
    // Archive configuration is optional. A failure there must not hide local conversations.
    const archive = apiRequest<Option[]>('/inbox/astrbot/instances').then(
      (bots) => { instances.value = bots; return '' },
      (e: Error) => e.message,
    )
    const [s, accounts] = await Promise.all([
      apiRequest<typeof policy.value>('/inbox/settings'),
      apiRequest<Option[]>('/inbox/sources?platform=' + props.platform),
    ])
    if (!active) return
    policy.value = s
    sources.value = accounts
    await list()
    if (!active || location.hash !== initialHash) return
    if (route?.conversationId) {
      const query = new URLSearchParams({ conversation_id: route.conversationId })
      if (route.platform) query.set('platform', route.platform)
      const result = await apiRequest<Result<Row>>('/inbox/conversations?' + query)
      if (!active || location.hash !== initialHash) return
      const row = result.items[0]
      if (!route.platform && row && row.platform !== props.platform) {
        emit('openInPlatform', row.platform, row.id)
        return
      }
      if (row?.platform === props.platform) await open(row)
      else bookmark()
    } else bookmark()
    const archiveError = await archive
    if (archiveError && !problem.value) problem.value = archiveError
  } catch (e) {
    problem.value = (e as Error).message
  }
})
</script>
<template>
  <section class="inbox-view">
    <div class="inbox-top">
      <div class="source-tabs" v-if="instances.length">
        <button :class="{ chosen: !archived }" @click="archived = false">渠道会话</button
        ><button :class="{ chosen: archived }" @click="archived = true">AstrBot 历史</button>
      </div>
      <span v-else class="recording"
        ><i :class="{ on: policy.enabled }" />{{
          policy.enabled ? '记录已启用 · 保留 ' + policy.retention_days + ' 天' : '尚未启用记录'
        }}</span
      >
      <button
        v-if="owner"
        class="btn secondary small"
        @click="editSettings()"
      >
        <Settings2 :size="15" />记录设置
      </button>
    </div>
    <form v-if="editing" class="policy panel" @submit.prevent="save">
      <label><input v-model="draft.enabled" type="checkbox" />启用对话记录</label
      ><label
        >保留
        <input v-model.number="draft.retention_days" type="number" min="1" max="365" required />
        天</label
      ><button class="btn primary small" :disabled="busy">保存</button
      ><button type="button" class="btn secondary small" @click="editing = false">取消</button>
    </form>
    <p v-if="problem" role="alert" class="error-text">{{ problem }}</p>
    <AstrbotHistory v-if="archived" :instances="instances" />
    <template v-else>
      <form class="inbox-filter" @submit.prevent="list(true)">
        <label class="term"
          ><Search :size="16" /><input
            v-model.trim="filters.keyword"
            placeholder="搜索会话、发言人或消息"
            aria-label="关键词"
        /></label>
        <select v-model="filters.source_id" :aria-label="platform === 'web' ? '网页站点' : '微信账号'">
          <option value="">{{ platform === 'web' ? '全部网页站点' : '全部微信账号' }}</option>
          <option v-for="s in sources" :key="s.id" :value="s.id">{{ s.name }}</option>
        </select>
        <select v-model="filters.kind" aria-label="会话类型">
          <option value="">全部会话类型</option>
          <option value="private">私聊</option>
          <option value="group">群聊</option>
        </select>
        <label class="range"
          >更新于 <input type="date" v-model="filters.updated_from" aria-label="更新起始日期"
        /></label>
        <label class="range"
          >至
          <input
            type="date"
            v-model="filters.updated_to"
            :min="filters.updated_from"
            aria-label="更新结束日期"
        /></label>
        <button class="btn secondary small">查询</button>
      </form>
      <div class="inbox-grid panel">
        <aside class="queue">
          <header>
            <b>会话列表</b><span>{{ total }} 个会话</span>
          </header>
          <div class="queue-tabs">
            <button
              v-for="[key, title] in visibleTabs"
              :key="key"
              :class="{ chosen: tab === key }"
              @click="chooseTab(key)"
            >
              {{ title }}
            </button>
          </div>
          <div v-if="owner && rows.length" class="bulk-tools">
            <label><input type="checkbox" :checked="allChecked"
              :indeterminate="checkedIds.length > 0 && !allChecked" :disabled="loading || busy"
              @change="togglePage" />全选本页</label>
            <span v-if="checkedIds.length">已选 {{ checkedIds.length }} 个</span>
            <button class="erase" :disabled="!checkedIds.length || loading || busy"
              @click="askDelete(checkedIds)">批量删除</button>
          </div>
          <div class="queue-body">
            <div v-for="r in rows" :key="r.id" class="queue-entry" :class="{ active: selected?.id === r.id }">
              <input v-if="owner" type="checkbox" v-model="checkedIds" :value="r.id"
                :aria-label="'选择会话 ' + r.title" :disabled="loading || busy" />
              <button class="conversation-row" @click="open(r)">
                <span class="avatar" :class="r.platform">
                  <component :is="r.kind === 'group' ? UsersRound : MessageCircle" :size="17" />
                </span>
                <span class="row-text">
                  <span class="row-title">
                    <strong>{{ r.title }}</strong><strong v-if="r.unread" class="count">{{ r.unread }}</strong>
                  </span>
                  <span class="preview">{{ r.preview }}</span>
                  <small>{{ r.source_name }} · {{ states[r.state] }}</small>
                </span>
              </button>
            </div>
            <p v-if="!rows.length" class="placeholder">
              {{
                loading
                  ? '正在读取会话…'
                  : policy.enabled
                    ? '没有匹配的会话'
                    : '启用后将在此显示新会话'
              }}
            </p>
          </div>
          <footer>
            <button
              aria-label="上一页会话"
              :disabled="loading || page <= 1"
              @click="changePage(-1)"
            >
              <ChevronLeft :size="15" /></button
            >{{ page }} / {{ Math.max(1, Math.ceil(total / size))
            }}<button
              aria-label="下一页会话"
              :disabled="loading || page * size >= total"
              @click="changePage(1)"
            >
              <ChevronRight :size="15" />
            </button>
          </footer>
        </aside>
        <section class="thread">
          <template v-if="selected">
            <header class="thread-title">
              <div>
                <div class="name-line">
                  <h2>{{ selected.title }}</h2>
                  <span class="state-label" :class="selected.state">{{
                    states[selected.state]
                  }}</span>
                </div>
                <small
                  >{{ channels[selected.platform] }} · {{ selected.source_name }} ·
                  {{ selected.kind === 'group' ? '群聊' : '私聊' }}</small
                >
              </div>
              <span class="owner"
                ><UserRound :size="14" />{{ selected.assignee_name || '未分配' }}</span
              >
            </header>
            <div class="thread-meta">
              <span
                >会话 ID <code>{{ selected.external_id }}</code></span
              ><span>{{ date(selected.updated_at, true) }} 更新</span>
            </div>
            <div class="timeline">
              <p v-if="detailProblem" role="alert" class="error-text">{{ detailProblem }}</p>
              <p v-if="detailLoading" class="placeholder">正在读取消息…</p>
              <article v-for="m in messages" :key="m.id" class="turn" :class="m.role">
                <span class="turn-avatar"
                  ><component :is="m.role === 'assistant' ? Bot : UserRound" :size="15"
                /></span>
                <div>
                  <div class="byline">
                    <b>{{
                      m.sender_name ||
                      (m.role === 'customer' && selected.kind === 'private'
                        ? selected.title
                        : m.role === 'assistant'
                          ? 'AI 助手'
                          : m.sender_id)
                    }}</b
                    ><span>{{ roles[m.role] }} · {{ date(m.created_at) }}</span>
                  </div>
                  <p>{{ m.text }}</p>
                  <small class="delivery">{{ statuses[m.delivery] }}</small>
                </div>
              </article>
              <div v-if="messageTotal > 30" class="pages">
                <button
                  :disabled="messagePage * 30 >= messageTotal"
                  @click="open(selected, messagePage + 1)"
                >
                  更早消息</button
                >{{ messagePage }} / {{ Math.ceil(messageTotal / 30)
                }}<button :disabled="messagePage === 1" @click="open(selected, messagePage - 1)">
                  更新消息
                </button>
              </div>
            </div>
            <form class="agent-reply" v-if="selected.platform === 'web' && selected.state === 'human' && selected.assignee_id === userId" @submit.prevent="reply">
              <textarea v-model="replyText" aria-label="人工回复" maxlength="4000" rows="2" placeholder="回复这位访客…" required></textarea>
              <button class="btn primary small" :disabled="busy || !replyText.trim()">发送回复</button>
            </form>
            <div v-if="selected.platform === 'web' || owner" class="actions">
              <template v-if="selected.platform === 'web'">
                <button v-if="selected.state === 'open'" class="btn secondary small"
                  :disabled="busy" @click="action('handoff')">转人工</button>
                <button v-if="['open', 'waiting'].includes(selected.state)" class="btn primary small"
                  :disabled="busy" @click="action('claim')">接手会话</button>
                <button v-if="canClose" class="btn secondary small"
                  :disabled="busy" @click="action('close')">结束接待</button>
              </template>
              <button v-if="owner" class="erase" :disabled="busy" @click="askDelete([selected.id])">删除会话</button>
            </div>
          </template>
          <div v-else class="unselected"><Inbox :size="32" /><b>选择会话查看逐轮问答</b></div>
        </section>
      </div>
    </template>
    <dialog ref="deleteDialog" class="inbox-delete-dialog" aria-labelledby="inbox-delete-title"
      aria-describedby="inbox-delete-description" @cancel="busy && $event.preventDefault()">
      <h2 id="inbox-delete-title">删除{{ inboxNames[platform] }}中的 {{ pendingIds.length }} 个会话？</h2>
      <p id="inbox-delete-description">所选会话及其中的全部消息将被永久删除。</p>
      <p v-if="deleteProblem" role="alert" class="error-text">{{ deleteProblem }}</p>
      <div class="dialog-actions">
        <button type="button" class="btn secondary small" autofocus :disabled="busy" @click="deleteDialog?.close()">取消</button>
        <button type="button" class="btn small delete-submit" :disabled="busy" @click="deleteConversations">
          {{ busy ? '正在删除…' : '确认删除' }}
        </button>
      </div>
    </dialog>
  </section>
</template>
<style scoped>
.agent-reply {display:flex;gap:8px;align-items:center;padding:12px 16px}.agent-reply textarea {flex:1;min-width:0;font:inherit;padding:8px;border:1px solid #ccd6df;border-radius:8px}
.inbox-view {
  color: #263750;
}
.inbox-top,
.policy,
.inbox-filter,
.queue header,
.queue footer,
.thread-title,
.name-line,
.thread-meta,
.byline,
.actions,
.pages,
.source-tabs,
.owner,
.recording {
  display: flex;
  align-items: center;
  gap: 10px;
}
.inbox-top,
.thread-title,
.queue header,
.thread-meta {
  justify-content: space-between;
}
.inbox-top {
  margin-bottom: 13px;
}
.recording,
.range,
.thread-title small,
.thread-meta,
.queue header span,
.owner,
.delivery,
.queue footer,
.pages {
  font-size: 12px;
  color: #627389;
}
.recording i {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: #aab4c3;
}
.recording i.on {
  background: #269673;
}
.policy {
  padding: 12px 16px;
  margin-bottom: 12px;
  flex-wrap: wrap;
}
.policy input[type='number'] {
  width: 65px;
}
.inbox-filter {
  flex-wrap: wrap;
  margin-bottom: 15px;
}
.inbox-filter input,
.inbox-filter select,
.policy input[type='number'] {
  border: 1px solid #dce3ed;
  padding: 8px 9px;
  background: white;
  color: #394b63;
  border-radius: 7px;
  font-size: 12px;
  min-width: 0;
}
.term {
  display: flex;
  align-items: center;
  gap: 5px;
  padding-left: 9px;
  border: 1px solid #dce3ed;
  border-radius: 7px;
  background: white;
  color: #8190a4;
  flex: 1;
  min-width: 155px;
}
.term input {
  border: none;
  width: 100%;
}
.range {
  display: flex;
  align-items: center;
  gap: 5px;
}
.inbox-grid {
  display: grid;
  grid-template-columns: minmax(240px, 30%) minmax(0, 1fr);
  padding: 0;
  overflow: hidden;
  min-height: 490px;
  background: white;
}
.queue {
  display: flex;
  flex-direction: column;
  border-right: 1px solid #dfe6ef;
  min-width: 0;
}
.queue header,
.thread-title {
  padding: 18px 19px;
}
.queue header b {
  font-size: 15px;
}
.queue-tabs,
.source-tabs {
  display: flex;
  gap: 3px;
  flex-wrap: wrap;
}
.queue-tabs {
  padding: 0 12px 12px;
  border-bottom: 1px solid #e8edf4;
}
.queue-tabs button,
.source-tabs button,
.queue footer button,
.pages button,
.erase {
  border: 0;
  background: transparent;
  color: #5e7089;
  border-radius: 6px;
  padding: 5px 7px;
  font-size: 12px;
}
.queue-tabs .chosen,
.source-tabs .chosen {
  background: #e9f0ff;
  color: #255ab2;
  font-weight: 650;
}
.queue-body {
  flex: 1;
}
.bulk-tools {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  padding: 6px 12px;
  border-bottom: 1px solid #e8edf4;
  color: #5e7089;
  font-size: 12px;
}
.bulk-tools label, .queue-entry {
  display: flex;
  align-items: center;
}
.bulk-tools input, .queue-entry input {
  margin: 0 6px 0 0;
  accent-color: #3477ee;
}
.queue-entry {
  border-bottom: 1px solid #edf1f6;
  border-left: 3px solid transparent;
}
.queue-entry > input {
  margin: 0 0 0 9px;
  flex: none;
}
.conversation-row {
  flex: 1;
  min-width: 0;
  display: flex;
  align-items: flex-start;
  gap: 9px;
  padding: 14px 15px;
  color: inherit;
  text-align: left;
  background: transparent;
  border: 0;
}
.queue-entry.active {
  background: #f0f5ff;
  border-left-color: #407be3;
}
.row-text,
.row-title {
  min-width: 0;
  display: flex;
}
.row-text {
  flex: 1;
  flex-direction: column;
  gap: 5px;
}
.row-title {
  justify-content: space-between;
  align-items: center;
}
.row-title strong,
.preview {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.row-text small,
.preview {
  font-size: 11px;
  color: #64758d;
}
.row-title strong {
  font-size: 14px;
}
.row-title .count {
  font-size: 10px;
  color: white;
  background: #3b73cf;
  border-radius: 20px;
  padding: 1px 5px;
}
.avatar,
.turn-avatar {
  border-radius: 9px;
  width: 32px;
  height: 32px;
  display: grid;
  place-items: center;
  flex: none;
  background: #e9f1ff;
  color: #3c6ea9;
}
.wechat {
  background: #e2f3ec;
  color: #27785c;
}
.queue footer,
.pages {
  justify-content: center;
  border-top: 1px solid #edf1f6;
  padding: 9px;
}
.thread {
  display: flex;
  flex-direction: column;
  min-width: 0;
}
.thread-title h2 {
  font-size: 18px;
  margin: 0;
}
.thread-title small {
  display: block;
  margin-top: 4px;
}
.state-label {
  font-size: 11px;
  padding: 3px 8px;
  border-radius: 20px;
  background: #e8f4ed;
  color: #297353;
}
.state-label.waiting {
  background: #fff1dc;
  color: #85551a;
}
.state-label.human {
  background: #eaf0ff;
  color: #4169a8;
}
.state-label.closed {
  background: #edf0f5;
  color: #627389;
}
.thread-meta {
  font-size: 11px;
  padding: 9px 20px;
  background: #f8fafc;
  flex-wrap: wrap;
  border-block: 1px solid #e8edf4;
}
.thread-meta code {
  overflow-wrap: anywhere;
}
.timeline {
  padding: 19px;
  flex: 1;
  max-height: 570px;
  overflow-y: auto;
}
.turn {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  margin-bottom: 17px;
}
.turn > div {
  max-width: 83%;
  min-width: 0;
}
.turn-avatar {
  width: 26px;
  height: 26px;
  border-radius: 50%;
  background: #e8eef4;
  color: #56697e;
}
.byline {
  gap: 7px;
  flex-wrap: wrap;
  font-size: 12px;
}
.byline span,
.delivery {
  color: #718095;
  font-size: 10px;
}
.turn p {
  margin: 4px 0 2px;
  background: #f1f4f8;
  padding: 9px 12px;
  border-radius: 0 10px 10px;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  font-size: 14px;
  line-height: 1.55;
}
.turn.assistant,
.turn.human {
  flex-direction: row-reverse;
}
.turn.assistant .byline,
.turn.human .byline {
  justify-content: flex-end;
}
.assistant p,
.human p {
  border-radius: 10px 0 10px 10px;
  background: #eaf2ff;
}
.assistant .turn-avatar {
  color: #386ac1;
  background: #e2edff;
}
.human p {
  background: #e6f5ee;
}
.assistant .delivery,
.human .delivery {
  display: block;
  text-align: right;
}
.actions {
  padding: 12px 18px;
  border-top: 1px solid #e8edf4;
  flex-wrap: wrap;
}
.erase {
  margin-left: auto;
  color: #ab4343;
}
.inbox-delete-dialog {
  width: min(390px, calc(100% - 32px));
  border: 1px solid #dce3ed;
  border-radius: 12px;
  padding: 22px;
  color: #263750;
}
.inbox-delete-dialog::backdrop { background: #17243b57; }
.inbox-delete-dialog h2 { font-size: 17px; margin: 0 0 10px; }
.inbox-delete-dialog p { font-size: 13px; }
.dialog-actions { display: flex; justify-content: flex-end; gap: 8px; margin-top: 18px; }
.delete-submit { background: #ae3939; color: white; }
.placeholder,
.unselected {
  padding: 25px;
  color: #687b93;
  font-size: 13px;
}
.unselected {
  margin: auto;
  display: grid;
  justify-items: center;
  gap: 12px;
}
.error-text {
  color: #a53f3f;
  font-size: 13px;
}
button:disabled {
  opacity: 0.45;
  cursor: default;
}
@media (max-width: 850px) {
  .inbox-grid {
    grid-template-columns: minmax(195px, 31%) minmax(0, 1fr);
  }
  .thread-meta {
    gap: 4px;
  }
}
@media (max-width: 650px) {
  .inbox-grid {
    display: flex;
    flex-direction: column;
  }
  .queue {
    border: 0;
    border-bottom: 1px solid #dfe6ef;
  }
  .queue-body {
    max-height: 240px;
    overflow: auto;
  }
  .thread {
    min-height: 300px;
  }
  .range input {
    max-width: 125px;
  }
}
</style>
