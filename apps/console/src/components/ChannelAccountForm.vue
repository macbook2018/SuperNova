<script setup lang="ts">
import { computed, ref } from 'vue'
import { Plus } from 'lucide-vue-next'
import { apiRequest, type ApiKey, type Persona } from '../lib/api'
import { modeNames, type ChannelAccount } from '../lib/channels'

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
// Only personal WeChat is offered for new bindings. Keep existing accounts in their original mode.
const mode = initial?.mode ?? 'wextool'
const personaId = ref(initial?.persona_id ?? '')
const keyId = ref(initial?.api_key_id ?? '')
const privateEnabled = ref(initial?.private_enabled ?? true)
const preventSelf = ref(initial?.prevent_self_reply ?? true)
const availableKeys = computed(() => props.apiKeys.filter(key =>
  key.id === initial?.api_key_id || (key.status === 'active'
    && !props.accounts.some(row => row.api_key_id === key.id)),
))
const busy = ref(false)
const error = ref('')

async function save() {
  if (busy.value) return
  error.value = ''
  const payload: Record<string, unknown> = {
    name: name.value.trim(), private_enabled: privateEnabled.value,
    prevent_self_reply: preventSelf.value,
  }
  if (!initial || personaId.value !== initial.persona_id) payload.persona_id = personaId.value
  if (mode !== 'official' && (!initial || initial.api_key_id !== keyId.value)) {
    payload.api_key_id = keyId.value
  }
  if (!initial) {
    payload.mode = mode
    payload.account_wxid = wxid.value.trim()
    payload.platform = mode === 'official' ? 'wecom_kf' : 'wechat'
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
        <label>接入方式<input :value="modeNames[mode]" readonly></label>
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
        <small v-if="initial?.enabled" class="full">停用账号后可更换人格或专用密钥。</small>
        <template v-if="mode !== 'official'">
          <label class="full">账号专用 API Key<select v-model="keyId" :disabled="initial?.enabled" required>
            <option disabled value="">选择一把专用于该微信账号的密钥</option>
            <option v-for="key in availableKeys" :key="key.id" :value="key.id">{{ key.name }} · {{ key.key_prefix }}…{{ key.status !== 'active' ? '（失效）' : '' }}</option>
          </select><small>绑定后，此密钥的微信请求将归属该账号，并限制到所选人格。</small>
          <small v-if="initial && keyId !== initial.api_key_id" class="key-change">保存后原密钥将立即撤销。请同步更新客户端的 API Key。</small></label>
          <div v-if="!initial?.enabled" class="full"><button class="btn secondary small" type="button" @click="emit('createKey')"><Plus :size="14" />创建专用 API Key</button></div>
        </template>
      </div>
      <p v-if="mode === 'astrbot'" class="warning">此版本尚未接入托管微信适配器，绑定后可保存配置。</p>
      <div class="channel-checks">
        <label><input type="checkbox" v-model="privateEnabled">回复私聊</label>
        <label v-if="mode !== 'official'"><input type="checkbox" v-model="preventSelf">私聊过滤登录账号自己的发言</label>
      </div>
      <p v-if="error" role="alert" class="auth-error">{{ error }}</p>
      <div class="modal-actions"><button type="button" class="btn secondary" @click="emit('cancel')">取消</button>
        <button type="submit" class="btn primary">{{ busy ? '保存中…' : '保存绑定' }}</button></div>
    </fieldset>
  </form>
</template>

<style scoped>
fieldset { border: 0; margin: 0; padding: 0; min-width: 0; }
.channel-form small { color: #52627a; font-size: 13px; }
.channel-form .form-grid { padding: 0; }
.channel-form .form-grid label { min-width: 0; }
.channel-checks { display: flex; gap: 10px 22px; flex-wrap: wrap; margin: 16px 0; }
.channel-checks label { display: flex; align-items: center; gap: 7px; font-size: 13px; }
.channel-form .modal-actions { margin-top: 18px; padding-bottom: 0; }
</style>
