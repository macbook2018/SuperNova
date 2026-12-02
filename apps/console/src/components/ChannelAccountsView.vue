<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { Copy, MessageSquare, Plus, RotateCw } from 'lucide-vue-next'
import { apiRequest, type ApiKey, type Persona } from '../lib/api'
import { modeNames, type ChannelAccount } from '../lib/channels'
import ChannelAccountForm from './ChannelAccountForm.vue'
import WecomSetup from './WecomSetup.vue'

const props = defineProps<{ canManage: boolean; personas: Persona[]; apiKeys: ApiKey[]; baseUrl: string }>()
const emit = defineEmits<{
  notify: [message: string]
  copy: [value: string]
  createPersona: []
  createKey: []
}>()
const accounts = ref<ChannelAccount[]>([])
const selectedId = ref('')
const form = ref<'create' | 'edit' | null>(null)
const selected = computed(() => accounts.value.find(row => row.id === selectedId.value))
const keyInfo = computed(() => props.apiKeys.find(key => key.id === selected.value?.api_key_id))
const loading = ref(false)
const writing = ref(false)
const checking = ref(false)
const busy = computed(() => loading.value || writing.value || checking.value)
const loaded = ref(false)
const error = ref('')
const endpoint = new URL(props.baseUrl, window.location.origin).href
const statusText = { stopped: '已停用', waiting: '等待回复验证', connected: '回复已生成', error: '发生错误', unavailable: '接入方式不可用' }
function statusLabel(account: ChannelAccount) {
  return account.status === 'connected' && account.mode === 'official' ? '客服接口已接受' : statusText[account.status]
}
type Reading = { at: string; account: ChannelAccount }
const initial = ref<Reading | null>(null)
const latest = ref<Reading | null>(null)
const result = computed(() => {
  if (!initial.value || !latest.value) return null
  const first = initial.value.account
  const last = latest.value.account
  return {
    channel_id: last.id, mode: last.mode, from: initial.value.at, to: latest.value.at,
    received: last.received_count - first.received_count,
    replies: last.sent_count - first.sent_count,
    failed: last.failed_count - first.failed_count,
    status: last.status, last_error_code: last.last_error_code, terminal_delivery: 'unverified',
  }
})
let checkVersion = 0
function resetCheck() {
  checkVersion++
  checking.value = false
  initial.value = null
  latest.value = null
}
watch([selectedId, form], resetCheck, { flush: 'sync' })
async function checkDelivery(account: ChannelAccount, start: boolean) {
  if (busy.value) return
  const version = checkVersion
  checking.value = true
  error.value = ''
  latest.value = null
  try {
    const row = await apiRequest<ChannelAccount>(`/channel-accounts/${account.id}`, { cache: 'no-store' })
    if (version !== checkVersion) return
    if (row.id !== account.id) throw new Error('读取的渠道账号不一致，请刷新后重试。')
    apply(row)
    const reading = { at: new Date().toISOString(), account: row }
    if (start || !initial.value) {
      initial.value = reading
    } else if (initial.value.account.mode !== row.mode ||
      initial.value.account.persona_id !== row.persona_id ||
      initial.value.account.api_key_id !== row.api_key_id) {
      resetCheck()
      error.value = '验证期间渠道绑定已更改，请重新开始。'
    } else {
      latest.value = reading
    }
  } catch (err) {
    if (version === checkVersion) error.value = err instanceof Error ? err.message : '读取收发计数失败'
  } finally {
    if (version === checkVersion) checking.value = false
  }
}
const diagnostics: Record<string, string> = {
  channel_account_identity_missing: '请检查 WeXTool 当前登录的账号，确认它随聊天请求上报 account_wxid。',
  channel_account_mismatch: 'WeXTool 登录的 wxid 与绑定不同，请核对账号和专用密钥。',
  channel_persona_mismatch: '请将客户端的 model 改为下方人格调用标识。',
  wecom_credentials_missing: '请在微信客服接入中保存应用凭据。',
  wecom_callback_unverified: '请在企业微信管理后台保存回调 URL，完成验签后再启用账号。',
  wecom_reply_window_expired: '客户回复窗口已过期。请等客户再次发起咨询。',
  channel_wrong_route: '请核对本账号的接入方式，停用另一条回复路径。',
  channel_stopped: '账号已停用。需要回复时请先启用。',
  channel_sender_unavailable: '请检查客户端是否上报实际发言人的 sender_profile.wxid。',
  channel_mention_unavailable: '客户端未上报真实 @ 标记。请检查群规则与客户端上报能力。',
  api_key_not_active: '专用密钥已失效。请停用账号，在设置中换绑有效密钥。',
  persona_disabled: '请启用绑定的人格，或在停用渠道后换绑其他人格。',
  provider_timeout: '上游模型响应超时。请核对服务状态和供应商配置。',
  provider_connection_error: '网关连接上游失败。请检查模型供应商地址和服务状态。',
  provider_http_error: '上游拒绝了请求。图片消息需使用支持图像输入的模型。',
  upstream_error: '上游拒绝了请求。请检查供应商配置，图片消息需选择支持视觉输入的模型。',
  idempotency_outcome_unknown: '这次投递的处理结果待核对。请按原事件检查客户端发送记录和渠道用量。',
  invalid_transcription_response: '语音服务未返回有效文字。请核对转写模型和服务状态。',
  astrbot_adapter_unavailable: '当前部署尚未接入 AstrBot 微信适配器。',
  audio_transcription_unavailable: '请检查平台语音服务配置及运行状态。',
}
const audioLabels: Record<string, string> = {
  SUPERNOVA_AUDIO_TRANSCRIPTION_BASE_URL: '转写服务地址',
  SUPERNOVA_AUDIO_TRANSCRIPTION_MODEL: '转写模型',
  SUPERNOVA_AUDIO_TRANSCRIPTION_CREDENTIAL_REF: '转写凭据引用',
  SUPERNOVA_PLATFORM_CREDENTIALS_JSON: '平台凭据中对应的转写密钥',
}

async function load() {
  if (busy.value) return
  loading.value = true
  error.value = ''
  try {
    accounts.value = await apiRequest<ChannelAccount[]>('/channel-accounts')
    if (!accounts.value.some(row => row.id === selectedId.value)) selectedId.value = accounts.value[0]?.id ?? ''
    loaded.value = true
  } catch (err) {
    error.value = err instanceof Error ? err.message : '读取渠道账号失败'
  } finally { loading.value = false }
}
function apply(row: ChannelAccount) {
  const index = accounts.value.findIndex(item => item.id === row.id)
  if (index >= 0) accounts.value.splice(index, 1, row)
  else accounts.value.unshift(row)
  selectedId.value = row.id
}
function saved(row: ChannelAccount) {
  form.value = null
  apply(row)
  error.value = ''
  emit('notify', '渠道账号已保存')
}
async function changeState(row: ChannelAccount, command: 'start' | 'stop' | 'reconnect') {
  if (busy.value) return
  writing.value = true
  error.value = ''
  try {
    apply(await apiRequest<ChannelAccount>(`/channel-accounts/${row.id}/${command}`, { method: 'POST' }))
    resetCheck()
  } catch (err) {
    error.value = err instanceof Error ? err.message : '更改账号状态失败'
  } finally { writing.value = false }
}
onMounted(load)
</script>

<template>
  <div class="channels">
    <div class="channels-toolbar">
      <button class="btn secondary small" :disabled="busy || !!form" @click="load">
        <RotateCw :size="14" />{{ loading ? '读取中…' : '刷新状态' }}
      </button>
      <button v-if="canManage && loaded" class="btn primary small" :disabled="!!form || busy"
        @click="error=''; form='create'"><Plus :size="15" />绑定账号</button>
    </div>
    <p v-if="error" class="auth-error" role="alert">{{ error }}</p>
    <ChannelAccountForm v-if="form" :key="form + selectedId" :accounts="accounts"
      :account="form === 'edit' ? selected : undefined" :personas="personas" :api-keys="apiKeys"
      @saved="saved" @cancel="form=null" @create-persona="emit('createPersona')" @create-key="emit('createKey')" />
    <div v-else-if="loaded && !accounts.length" class="panel empty">
      <MessageSquare :size="26" /><b>还没有微信渠道</b>
      <small>{{ canManage ? '绑定登录账号和一个已启用的人格后，就可以开始接收消息。' : '请工作空间所有者绑定账号。' }}</small>
    </div>
    <div v-else-if="selected" class="channels-layout">
      <aside class="panel accounts">
        <div class="panel-title"><b>已绑定账号</b><small>{{ accounts.length }} 个</small></div>
        <button v-for="row in accounts" :key="row.id" :class="{selected: row.id === selectedId}"
          :aria-pressed="row.id === selectedId" :disabled="writing" @click="selectedId=row.id; error=''">
          <b>{{ row.name }}</b><small>{{ modeNames[row.mode] }} · {{ statusLabel(row) }}</small>
        </button>
      </aside>
      <article class="panel account-details">
        <div class="panel-title"><div><b>{{ selected.name }}</b><small>{{ selected.account_wxid }}</small></div>
          <span :class="selected.enabled && selected.status !== 'error' ? 'running' : 'paused'">{{ statusLabel(selected) }}</span>
        </div>
        <div v-if="canManage && selected.can_manage" class="account-actions">
          <button v-if="!selected.enabled" class="btn primary small" :disabled="busy || selected.mode === 'astrbot'" @click="changeState(selected, 'start')">启用</button>
          <button v-else class="btn secondary small" :disabled="busy" @click="changeState(selected, 'stop')">停用</button>
          <button class="btn secondary small" :disabled="!selected.enabled || busy" @click="changeState(selected, 'reconnect')">重连</button>
          <button class="btn secondary small" :disabled="busy" @click="form='edit'; error=''">编辑设置</button>
        </div>
        <p v-if="selected.last_error_code" :class="selected.status === 'error' ? 'auth-error' : 'error-history'"
          :role="selected.status === 'error' ? 'alert' : 'status'">
          最近错误<span v-if="selected.last_error_at">（{{ new Date(selected.last_error_at).toLocaleString() }}）</span> <code>{{ selected.last_error_code }}</code>
          <span v-if="diagnostics[selected.last_error_code]"> · {{ diagnostics[selected.last_error_code] }}</span>
        </p>
        <dl class="counts">
          <div><dt>收到请求</dt><dd>{{ selected.received_count }}</dd></div>
          <div><dt>{{ selected.mode === 'official' ? '客服接口已接受' : '已生成回复' }}</dt><dd>{{ selected.sent_count }}</dd></div>
          <div><dt>失败</dt><dd>{{ selected.failed_count }}</dd></div>
        </dl>
        <section v-if="selected.mode !== 'astrbot' && (selected.enabled || initial)" class="delivery-check" aria-label="收发验证">
          <div class="account-actions">
            <button class="btn secondary small" :disabled="busy" @click="checkDelivery(selected, true)">{{ initial ? '重新开始验证' : '开始收发验证' }}</button>
            <button v-if="initial" class="btn primary small" :disabled="busy" @click="checkDelivery(selected, false)">查看验证结果</button>
          </div>
          <p v-if="initial && !result" role="status">已记录起点。请从另一个微信账号发一条符合规则的消息，再查看验证结果。</p>
          <div v-if="result" role="status">
            <p>{{ new Date(result.from).toLocaleString() }} 至 {{ new Date(result.to).toLocaleString() }}，此账号全部消息的计数变化</p>
            <dl class="check-deltas">
              <div><dt>收到请求</dt><dd>{{ result.received }}</dd></div>
              <div><dt>{{ result.mode === 'official' ? '客服接口已接受' : '已生成回复' }}</dt><dd>{{ result.replies }}</dd></div>
              <div><dt>失败</dt><dd>{{ result.failed }}</dd></div>
            </dl>
            <p>请在收件方微信确认实际收到的回复条数。</p>
            <button class="btn secondary small" @click="emit('copy', JSON.stringify(result, null, 2))"><Copy :size="14" />复制验证摘要</button>
          </div>
        </section>
        <div v-if="selected.mode === 'wextool'" class="setup">
          <h3>WeXTool 连接信息</h3>
          <div class="endpoint"><div><small>Base URL</small><code>{{ endpoint }}</code></div>
            <button aria-label="复制 Base URL" @click="emit('copy', endpoint)"><Copy :size="15" /></button></div>
          <div class="endpoint"><div><small>API Key</small><span>{{ keyInfo ? keyInfo.name + ' · ' + keyInfo.key_prefix + '…' : '绑定时保存的专用密钥' }}</span></div></div>
          <div class="endpoint"><div><small>model（人格调用标识）</small><code>{{ selected.persona_slug }}</code></div>
            <button aria-label="复制人格调用标识" @click="emit('copy', selected.persona_slug)"><Copy :size="15" /></button></div>
          <p>在 WeXTool 填好以上三项并启用账号，然后点击「开始收发验证」。</p>
          <details><summary>未收到预期的回复</summary>
            <p>请求计数未变时，请核对 Base URL、登录 wxid 和专用密钥。语音消息还需检查 WeXTool 的语音服务运行状态。普通图片需要支持视觉输入的人格模型。</p>
            <p>WeXTool 0.3.15 对过滤结果会发送失败提示。要静默跳过消息，请在客户端先应用群规则。跨重投去重需要客户端为同一消息发送稳定的幂等键，并在微信发送端去重。</p>
          </details>
          <div v-if="selected.audio_missing.length" class="audio-issues" role="status">
            <b>语音转写缺少配置</b><ul><li v-for="field in selected.audio_missing" :key="field">{{ audioLabels[field] || '平台配置' }} · <code>{{ field }}</code></li></ul>
            <small>请平台管理员补齐配置后刷新。</small>
          </div>
        </div>
        <WecomSetup v-else-if="selected.mode === 'official'" :key="selected.id" :account-id="selected.id"
          :can-manage="canManage && selected.can_manage" :enabled="selected.enabled" @copy="emit('copy', $event)" @changed="load" />
        <p v-else class="warning">AstrBot 微信适配器尚未接入。可编辑接入方式，切换至 WeXTool 直连。</p>
        <dl class="policy"><div v-if="selected.last_activity_at"><dt>最近活动</dt><dd>{{ new Date(selected.last_activity_at).toLocaleString() }}</dd></div><div><dt>回复人格</dt><dd>{{ selected.persona_slug }}</dd></div>
          <div><dt>私聊回复</dt><dd>{{ selected.private_enabled ? '开启' : '关闭' }}</dd></div>
          <div v-if="selected.platform === 'wechat'"><dt>已启用群聊</dt><dd>{{ Object.values(selected.group_rules).filter(rule => rule.enabled).length }} 个</dd></div>
          <div v-else><dt>支持场景</dt><dd>一对一文字咨询</dd></div>
        </dl>
        <details v-if="selected.platform === 'wechat' && Object.keys(selected.group_rules).length" class="group-summary">
          <summary>查看各群规则</summary>
          <dl v-for="(rule, groupId) in selected.group_rules" :key="groupId">
            <dt>{{ groupId }} · {{ rule.enabled ? '开启' : '关闭' }}</dt>
            <dd>触发方式 · {{ rule.require_at ? '需要真实 @ 标记' : '无需 @' }}</dd>
            <dd>关键词 · {{ rule.keywords.join('、') || '不限' }}</dd>
            <dd>发言人白名单 · {{ rule.allowlist.join('、') || '不限' }}</dd>
            <dd>自回复过滤 · {{ rule.prevent_self_reply ? '开启' : '关闭' }}</dd>
          </dl>
        </details>
      </article>
    </div>
  </div>
</template>

<style scoped>
.channels { display: grid; gap: 16px; }
.channels .panel { margin: 0; min-width: 0; }
.channels-toolbar, .account-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.channels-toolbar { justify-content: flex-end; }
.channels-layout { display: grid; grid-template-columns: minmax(180px, 0.7fr) minmax(0, 2fr); gap: 16px; align-items: start; }
.accounts > button { width: 100%; display: grid; gap: 5px; text-align: left; padding: 12px; background: transparent; border: 1px solid transparent; border-radius: 8px; overflow-wrap: anywhere; }
.accounts > button.selected { background: #eef4ff; color: #26488f; border-color: #d0e0ff; }
.accounts small, .account-actions small, .setup p, .policy, .counts dt { color: #52627a; font-size: 13px; }
.account-details h3 { font-size: 15px; margin: 16px 0 8px; }
.account-details .endpoint code, .account-details .endpoint span, .account-details .panel-title, .audio-issues code { overflow-wrap: anywhere; }
.error-history { color: #52627a; font-size: 13px; }
.counts { margin: 16px 0; display: grid; grid-template-columns: repeat(3, 1fr); background: #f7f9fd; border-radius: 10px; }
.counts > div { padding: 13px; }
.counts dd { margin: 5px 0 0; font-size: 22px; font-weight: 600; }
.policy { margin: 16px 0 0; padding-top: 12px; border-top: 1px solid var(--line); }
.policy > div { display: flex; gap: 12px; padding: 3px 0; }
.policy dt { flex: 0 0 90px; }
.policy dd { margin: 0; color: #17243b; overflow-wrap: anywhere; }
.setup details { color: #52627a; font-size: 13px; margin-bottom: 14px; }
.group-summary { margin-top: 12px; font-size: 13px; }
.group-summary dl { margin: 8px 0; border-top: 1px solid var(--line); padding-top: 8px; overflow-wrap: anywhere; }
.group-summary dd { margin: 4px 0; color: #52627a; }
.group-summary summary, .setup summary { cursor: pointer; }
.setup p, .delivery-check p { line-height: 1.65; }
.delivery-check p { font-size: 13px; color: #52627a; margin: 8px 0; }
.check-deltas, .check-deltas div { display: flex; flex-wrap: wrap; align-items: baseline; gap: 8px; }
.check-deltas { gap: 16px; margin: 8px 0; }
.check-deltas dt { font-size: 13px; }
.check-deltas dd { margin: 0; font-weight: 600; }
.audio-issues { padding: 12px; border-radius: 8px; background: #fff6e5; color: #774407; font-size: 13px; }
.audio-issues ul { padding-left: 20px; margin: 6px 0; }
@media (max-width: 850px) { .channels-layout { grid-template-columns: 1fr; } }
</style>
