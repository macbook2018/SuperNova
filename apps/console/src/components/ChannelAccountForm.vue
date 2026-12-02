<script setup lang="ts">
import { computed, ref } from 'vue'
import { Plus, Trash2 } from 'lucide-vue-next'
import { apiRequest, type ApiKey, type Persona } from '../lib/api'
import { modeNames, type ChannelAccount, type ChannelGroupRule, type ChannelMode } from '../lib/channels'

const props = defineProps<{
  account?: ChannelAccount
  accounts: ChannelAccount[]
  personas: Persona[]
  apiKeys: ApiKey[]
}>()
const emit = defineEmits<{
  saved: [row: ChannelAccount]
  cancel: []
  createPersona: []
  createKey: []
}>()

const initial = props.account
const name = ref(initial?.name ?? '')
const wxid = ref(initial?.account_wxid ?? '')
const mode = ref<ChannelMode>(initial?.mode ?? 'wextool')
const personaId = ref(initial?.persona_id ?? '')
const keyId = ref(initial?.api_key_id ?? '')
const privateEnabled = ref(initial?.private_enabled ?? true)
const preventSelf = ref(initial?.prevent_self_reply ?? true)
const groups = ref(Object.entries(initial?.group_rules ?? {}).map(([id, rule], index) => ({
  index, id, ...rule, keywords: rule.keywords.join('\n'), allowlist: rule.allowlist.join('\n'),
})))
let nextIndex = groups.value.length
const modes: ChannelMode[] = initial?.platform === 'wecom_kf' ? ['official']
  : initial?.platform === 'wechat' ? ['wextool', 'astrbot'] : ['wextool', 'astrbot', 'official']
const availableKeys = computed(() => props.apiKeys.filter(key =>
  key.id === initial?.api_key_id || (key.status === 'active'
    && !props.accounts.some(row => row.api_key_id === key.id)),
))
const busy = ref(false)
const error = ref('')

function addGroup() {
  groups.value.push({ index: nextIndex++, id: '', enabled: true, require_at: false,
    keywords: '', allowlist: '', prevent_self_reply: true })
}
function lines(value: string) {
  return [...new Set(value.split('\n').map(line => line.trim()).filter(Boolean))]
}
async function save() {
  if (busy.value) return
  error.value = ''
  const groupRules: Record<string, ChannelGroupRule> = {}
  if (mode.value !== 'official') {
    for (const group of groups.value) {
      const id = group.id.trim()
      if (!id.endsWith('@chatroom') || Object.prototype.hasOwnProperty.call(groupRules, id)) {
        error.value = '请为每项群规则填写唯一的微信原始群 ID（以 @chatroom 结尾）。'
        return
      }
      groupRules[id] = { enabled: group.enabled, require_at: group.require_at,
        prevent_self_reply: group.prevent_self_reply, keywords: lines(group.keywords), allowlist: lines(group.allowlist) }
    }
  }
  const payload: Record<string, unknown> = {
    name: name.value.trim(), private_enabled: privateEnabled.value,
    group_rules: groupRules, prevent_self_reply: preventSelf.value,
  }
  if (!initial || mode.value !== initial.mode) payload.mode = mode.value
  if (!initial || personaId.value !== initial.persona_id) payload.persona_id = personaId.value
  if (mode.value !== 'official' && (!initial || initial.api_key_id !== keyId.value)) {
    payload.api_key_id = keyId.value
  }
  if (!initial) {
    payload.account_wxid = wxid.value.trim()
    payload.platform = mode.value === 'official' ? 'wecom_kf' : 'wechat'
  }
  busy.value = true
  try {
    const path = initial ? `/channel-accounts/${initial.id}` : '/channel-accounts'
    const row = await apiRequest<ChannelAccount>(path, {
      method: initial ? 'PATCH' : 'POST', body: JSON.stringify(payload),
    })
    emit('saved', row)
  } catch (err) {
    error.value = err instanceof Error ? err.message : '保存渠道账号失败'
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <form class="panel channel-form" @submit.prevent="save">
    <div class="panel-title"><b>{{ initial ? '编辑账号设置' : '绑定微信账号' }}</b></div>
    <fieldset :disabled="busy">
      <div class="form-grid">
        <label>账号名称<input v-model.trim="name" required maxlength="80" placeholder="例如，售前客服"></label>
        <label>接入方式<select v-model="mode" :disabled="initial?.enabled" required>
          <option v-for="item in modes" :key="item" :value="item">{{ modeNames[item] }}</option>
        </select></label>
        <label class="full">{{ mode === 'official' ? '客服账号 ID（open_kfid）' : '登录微信的 wxid（account_wxid）' }}
          <input v-model.trim="wxid" required :disabled="!!initial" maxlength="255"
            :placeholder="mode === 'official' ? '企业微信分配的客服账号 ID' : 'WeXTool 当前登录的微信账号标识'">
        </label>
        <label class="full">回复人格<select v-model="personaId" :disabled="initial?.enabled" required>
          <option disabled value="">选择已启用的人格</option>
          <option v-for="p in personas.filter(item => item.enabled)" :key="p.id" :value="p.id">{{ p.name }} · {{ p.slug }}</option>
        </select></label>
        <div v-if="!personas.some(p => p.enabled)" class="full">
          <button type="button" class="btn secondary small" @click="emit('createPersona')">创建人格</button>
        </div>
        <small v-if="initial?.enabled" class="full">停用账号后可更换人格、接入方式或专用密钥。</small>
        <template v-if="mode !== 'official'">
          <label class="full">账号专用 API Key<select v-model="keyId" :disabled="initial?.enabled" required>
            <option disabled value="">选择一把专用于该微信账号的密钥</option>
            <option v-for="key in availableKeys" :key="key.id" :value="key.id">{{ key.name }} · {{ key.key_prefix }}…{{ key.status !== 'active' ? '（失效）' : '' }}</option>
          </select><small>绑定后，此密钥的微信请求将归属该账号，并限制到所选人格。</small>
          <small v-if="initial && keyId !== initial.api_key_id" class="key-change">保存后原密钥将立即撤销。请同步更新客户端的 API Key。</small></label>
          <div v-if="!initial?.enabled" class="full"><button class="btn secondary small" type="button" @click="emit('createKey')"><Plus :size="14" />创建专用 API Key</button></div>
        </template>
      </div>
      <p v-if="mode === 'astrbot'" class="warning">此版本尚未接入托管微信适配器，绑定后可保存配置。真机接入请选 WeXTool 直连。</p>
      <div class="channel-checks">
        <label><input type="checkbox" v-model="privateEnabled">回复私聊</label>
        <label v-if="mode !== 'official'"><input type="checkbox" v-model="preventSelf">私聊过滤登录账号自己的发言</label>
      </div>
      <template v-if="mode !== 'official'">
        <h3>群聊规则</h3>
        <small>只处理已启用的群。关键词和发言人白名单均可留空，每行一个值。</small>
        <section v-for="(group, i) in groups" :key="group.index" class="group-rule">
          <div class="panel-title"><b>群规则 {{ i + 1 }}</b>
            <button type="button" class="btn secondary small" :aria-label="'移除群规则 ' + (i + 1)" @click="groups.splice(i, 1)"><Trash2 :size="14" />移除</button>
          </div>
          <div class="form-grid">
            <label class="full">群 ID<input required v-model.trim="group.id" maxlength="255" placeholder="例如，123456789@chatroom"></label>
            <label>关键词<textarea v-model="group.keywords" rows="2"></textarea></label>
            <label>发言人白名单（wxid）<textarea v-model="group.allowlist" rows="2"></textarea></label>
          </div>
          <div class="channel-checks">
            <label><input type="checkbox" v-model="group.enabled">启用此群</label>
            <label><input type="checkbox" v-model="group.require_at">仅被 @ 时回复</label>
            <label><input type="checkbox" v-model="group.prevent_self_reply">过滤账号自己的发言</label>
          </div>
          <small v-if="group.require_at">需要客户端上报真实的 @ 标记。WeXTool 0.3.15 未上报该字段，启用后服务端会过滤此群的请求。</small>
        </section>
        <p v-if="mode === 'wextool'" class="channel-help">WeXTool 0.3.15 会把服务端过滤结果显示为“模型暂时无法回复”。请在客户端先过滤群消息，以便静默跳过。</p>
        <button type="button" class="btn secondary small" @click="addGroup"><Plus :size="14" />添加群规则</button>
      </template>
      <p v-else class="channel-help">微信客服接收客户主动发起的一对一文字咨询。群聊规则仅适用于个人微信。</p>
      <p v-if="error" role="alert" class="auth-error">{{ error }}</p>
      <div class="modal-actions"><button type="button" class="btn secondary" @click="emit('cancel')">取消</button>
        <button type="submit" class="btn primary">{{ busy ? '保存中…' : '保存绑定' }}</button></div>
    </fieldset>
  </form>
</template>

<style scoped>
fieldset { border: 0; margin: 0; padding: 0; min-width: 0; }
.channel-form h3 { margin: 22px 0 6px; font-size: 15px; }
.channel-form small, .channel-help { color: #52627a; font-size: 13px; }
.channel-form .form-grid { padding: 0; }
.channel-form .form-grid label { min-width: 0; }
.channel-checks { display: flex; gap: 10px 22px; flex-wrap: wrap; margin: 16px 0; }
.channel-checks label { display: flex; align-items: center; gap: 7px; font-size: 13px; }
.group-rule { background: #f7f9fd; padding: 15px; margin: 12px 0; border-radius: 10px; }
.channel-form .modal-actions { margin-top: 18px; padding-bottom: 0; }
.channel-form > fieldset > button { margin-top: 10px; }
</style>
