<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { apiRequest, type Persona } from '../lib/api'
import BotChat from './BotChat.vue'

const props = defineProps<{ personas: Persona[] }>()
defineEmits<{ managePersonas: [] }>()
const states = {
  pending: '待启动', provisioning: '准备资源中', starting: '启动中', running: '运行中',
  stopping: '停止中', stopped: '已停止', unhealthy: '运行异常', failed: '失败', deleting: '删除中',
}
type Instance = {
  id: string; name: string; persona_id: string; actual_state: keyof typeof states
  desired_state: 'running' | 'stopped' | 'deleting'; last_heartbeat_at: string | null
  last_error_code: string | null; runtime_version: string; config_version: number
}
const actions = { start: '启动', stop: '停止', restart: '重启', delete: '删除' }
type Action = keyof typeof actions
type RuntimeEvent = {
  id: string; event_type: string; occurred_at: string
  payload: { component?: string; level?: string; error_code?: string; code?: string }
}

const instances = ref<Instance[]>([])
const selectedId = ref('')
const selected = computed(() => instances.value.find(bot => bot.id === selectedId.value))
const enabledPersonas = computed(() => props.personas.filter(persona => persona.enabled))
const canEdit = computed(() => selected.value?.desired_state === 'stopped'
  && ['pending', 'stopped', 'failed'].includes(selected.value.actual_state))
const name = ref('')
const personaId = ref('')
const editing = ref(false)
const editName = ref('')
const editPersonaId = ref('')
const busy = ref(false)
const loading = ref(true)
const loadError = ref('')
const actionError = ref('')
const notice = ref('')
const events = ref<RuntimeEvent[] | null>(null)
const logsLoading = ref(false)
const logsError = ref('')
let alive = true
let refreshSequence = 0
let logsSequence = 0
let timer: number
let pendingCommand: { bot: string; action: Action; key: string } | undefined

function personaName(id: string) {
  return props.personas.find(persona => persona.id === id)?.name ?? id
}

function errorText(cause: unknown) {
  return cause instanceof Error ? cause.message : '请求失败，请重试'
}

async function refresh() {
  const sequence = ++refreshSequence
  try {
    const result = await apiRequest<Instance[]>('/bot-instances')
    if (!alive || sequence !== refreshSequence) return
    instances.value = result
    if (!result.some(bot => bot.id === selectedId.value)) selectedId.value = result[0]?.id ?? ''
    loadError.value = ''
  } catch (cause) {
    if (alive && sequence === refreshSequence) loadError.value = errorText(cause)
  } finally {
    if (alive && sequence === refreshSequence) loading.value = false
  }
}

async function poll() {
  if (!document.hidden && !busy.value) await refresh()
  if (alive) timer = window.setTimeout(poll, 5000)
}

onMounted(async () => {
  await refresh()
  if (alive) timer = window.setTimeout(poll, 5000)
})
onBeforeUnmount(() => { alive = false; window.clearTimeout(timer) })

watch(selectedId, () => {
  editing.value = false
  events.value = null
  logsLoading.value = false
  logsError.value = ''
  actionError.value = ''
  pendingCommand = undefined
  logsSequence++
}, { flush: 'sync' })

function edit(bot: Instance) {
  editName.value = bot.name
  editPersonaId.value = bot.persona_id
  editing.value = true
}

async function save(editingBot?: Instance) {
  if (busy.value) return
  const value = editingBot ? editName.value.trim() : name.value.trim()
  const persona = editingBot ? editPersonaId.value : personaId.value
  if (!value || !persona) return
  busy.value = true
  actionError.value = ''
  notice.value = ''
  try {
    const bot = await apiRequest<Instance>(editingBot ? `/bot-instances/${editingBot.id}` : '/bot-instances', {
      method: editingBot ? 'PATCH' : 'POST',
      body: JSON.stringify({ name: value, persona_id: persona }),
    })
    if (!alive) return
    // Discard any earlier list request before selecting the saved instance.
    refreshSequence++
    instances.value = [bot, ...instances.value.filter(item => item.id !== bot.id)]
    selectedId.value = bot.id
    if (!editingBot) { name.value = ''; personaId.value = '' }
    editing.value = false
    notice.value = editingBot ? '实例配置已保存' : '实例已创建'
    await refresh()
  } catch (cause) {
    if (alive) actionError.value = errorText(cause)
  } finally {
    if (alive) busy.value = false
  }
}

async function command(bot: Instance, action: Action) {
  if (busy.value || bot.desired_state === 'deleting') return
  if (action === 'delete' && !window.confirm(`删除「${bot.name}」及其实例数据？此操作无法撤销。`)) return
  if (pendingCommand?.bot !== bot.id || pendingCommand.action !== action) {
    pendingCommand = { bot: bot.id, action, key: crypto.randomUUID() }
  }
  const root = `/bot-instances/${bot.id}`
  busy.value = true
  actionError.value = ''
  notice.value = ''
  try {
    const response = await apiRequest<{ already_satisfied: boolean }>(action === 'delete' ? root : `${root}/${action}`, {
      method: action === 'delete' ? 'DELETE' : 'POST',
      headers: { 'Idempotency-Key': pendingCommand.key },
    })
    if (!alive) return
    pendingCommand = undefined
    notice.value = response.already_satisfied ? '实例已处于目标状态' : `「${bot.name}」的${actions[action]}命令已提交`
    await refresh()
  } catch (cause) {
    if (alive) actionError.value = errorText(cause)
  } finally {
    if (alive) busy.value = false
  }
}

async function loadEvents(bot: Instance) {
  const sequence = ++logsSequence
  logsError.value = ''
  logsLoading.value = true
  try {
    const result = await apiRequest<{ items: RuntimeEvent[] }>(`/bot-instances/${bot.id}/logs?limit=20`)
    if (alive && sequence === logsSequence) events.value = result.items
  } catch (cause) {
    if (alive && sequence === logsSequence) logsError.value = errorText(cause)
  } finally {
    if (alive && sequence === logsSequence) logsLoading.value = false
  }
}
</script>

<template>
  <section class="panel bots">
    <h2>创建实例</h2>
    <form v-if="enabledPersonas.length" class="editor" @submit.prevent="save()">
      <label>实例名称<input v-model="name" required maxlength="100"></label>
      <label>绑定助手<select v-model="personaId" required><option disabled value="">选择助手</option><option v-for="p in enabledPersonas" :key="p.id" :value="p.id">{{ p.name }}</option></select></label>
      <button class="btn primary" :disabled="busy || !name.trim() || !personaId">创建实例</button>
    </form>
    <div v-else>请先创建并启用一个助手。 <button class="btn secondary small" @click="$emit('managePersonas')">管理助手</button></div>
  </section>
  <section class="panel bots">
    <div class="title-row"><h2>我的实例</h2><button class="btn secondary small" :disabled="busy" @click="refresh">刷新状态</button></div>
    <p v-if="loadError" role="alert">{{ loadError }}</p>
    <p v-if="actionError" role="alert">{{ actionError }}</p>
    <p v-if="notice" role="status">{{ notice }}</p>
    <p v-if="loading">正在读取实例…</p>
    <p v-else-if="!instances.length && !loadError">当前工作空间还没有机器人实例。</p>
    <template v-if="selected">
      <div class="instances" aria-label="选择实例">
        <button v-for="bot in instances" :key="bot.id" class="choice" :data-bot-id="bot.id" :aria-pressed="selectedId === bot.id"
          :disabled="busy" @click="selectedId = bot.id; notice = ''">
          <b>{{ bot.name }}</b><small>{{ states[bot.actual_state] }}</small>
        </button>
      </div>
      <h3>{{ selected.name }}</h3>
      <dl>
        <div><dt>绑定助手</dt><dd>{{ personaName(selected.persona_id) }}</dd></div>
        <div><dt>运行状态</dt><dd>{{ states[selected.actual_state] }}</dd></div>
        <div><dt>目标状态</dt><dd>{{ states[selected.desired_state] }}</dd></div>
        <div><dt>最近心跳</dt><dd>{{ selected.last_heartbeat_at ? new Date(selected.last_heartbeat_at).toLocaleString() : '尚未收到' }}</dd></div>
        <div><dt>AstrBot 版本</dt><dd>{{ selected.runtime_version }}</dd></div>
        <div><dt>实例 ID</dt><dd><code>{{ selected.id }}</code></dd></div>
      </dl>
      <p v-if="selected.last_error_code" role="alert">最近错误 <code>{{ selected.last_error_code }}</code></p>
      <div class="buttons">
        <button class="btn primary small" :disabled="busy || selected.desired_state === 'deleting' || (selected.desired_state === 'running' && !['unhealthy', 'failed'].includes(selected.actual_state))" @click="command(selected, 'start')">启动</button>
        <button class="btn secondary small" :disabled="busy || selected.desired_state !== 'running'" @click="command(selected, 'stop')">停止</button>
        <button class="btn secondary small" :disabled="busy || selected.desired_state !== 'running'" @click="command(selected, 'restart')">重启</button>
        <button class="btn secondary small" :disabled="busy || !canEdit" @click="edit(selected)">编辑配置</button>
        <button class="btn secondary small danger" :disabled="busy || selected.desired_state === 'deleting'" @click="command(selected, 'delete')">删除实例</button>
      </div>
      <form v-if="editing && canEdit" class="editor" @submit.prevent="save(selected)">
        <label>新名称<input v-model="editName" required maxlength="100"></label>
        <label>改绑助手<select v-model="editPersonaId" required><option v-for="p in enabledPersonas" :key="p.id" :value="p.id">{{ p.name }}</option></select></label>
        <button class="btn primary small" :disabled="busy || !editName.trim() || !enabledPersonas.some(p => p.id === editPersonaId)">保存配置</button>
        <button type="button" class="btn secondary small" :disabled="busy" @click="editing = false">取消</button>
      </form>
      <BotChat v-if="selected.actual_state === 'running' && selected.desired_state === 'running'"
        :key="selected.id + ':' + selected.config_version" :bot-id="selected.id" :persona-name="personaName(selected.persona_id)" />
      <section class="logs">
        <div class="title-row"><h3>运行日志</h3><button class="btn secondary small" :disabled="logsLoading" @click="loadEvents(selected)">查看最近事件</button></div>
        <p v-if="logsError" role="alert">{{ logsError }}</p>
        <p v-if="events && !events.length">暂无运行日志或错误事件。</p>
        <ul v-if="events?.length"><li v-for="event in events" :key="event.id">
          <time>{{ new Date(event.occurred_at).toLocaleString() }}</time>
          {{ event.event_type }} {{ event.payload.component }} <code>{{ event.payload.error_code || event.payload.code }}</code>
        </li></ul>
      </section>
    </template>
  </section>
</template>

<style scoped>
.bots { padding: 20px; }
h2, h3 { margin: 0; }
h2 { font-size: 16px; }
h3 { font-size: 14px; }
p, li, dd { overflow-wrap: anywhere; font-size: 13px; }
[role=alert], .danger { color: #a03330; }
[role=status] { color: #186145; }
.title-row, .buttons, .editor, .instances { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.title-row { justify-content: space-between; }
.editor { margin-top: 14px; align-items: end; }
label { display: grid; gap: 5px; flex: 1 1 180px; color: #596b83; font-size: 12px; }
input, select { min-width: 0; width: 100%; height: 38px; border: 1px solid #d2dae7; background: white; color: #17243b; border-radius: 8px; padding: 0 10px; }
.instances { padding: 16px 0; }
.choice { background: white; border: 1px solid #d2dae7; border-radius: 8px; padding: 8px 12px; max-width: 100%; overflow-wrap: anywhere; }
.choice[aria-pressed=true] { border-color: #3477ee; color: #205ba8; background: #edf4ff; }
.choice small { margin-left: 8px; }
dl { display: grid; gap: 12px; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); }
dt, time { color: #596b83; font-size: 12px; }
dd { margin: 4px 0 0; }
.logs { margin-top: 18px; border-top: 1px solid var(--line); padding-top: 14px; }
button:disabled { opacity: .55; cursor: default; }
</style>
