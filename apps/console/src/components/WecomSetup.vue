<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { Copy } from 'lucide-vue-next'
import { API_BASE_URL, apiRequest } from '../lib/api'

const props = defineProps<{ accountId: string; canManage: boolean; enabled: boolean }>()
const emit = defineEmits<{ copy: [value: string]; changed: [] }>()
interface Setup { configured: boolean; callback_verified: boolean; callback_path: string }

const setup = ref<Setup | null>(null)
const error = ref('')
const busy = ref(false)
const editing = ref(false)
const emptyCredentials = () => ({ corp_id: '', app_secret: '', token: '', encoding_aes_key: '' })
const credentials = ref(emptyCredentials())
const path = `/channels/wecom-kf/${props.accountId}`
const callbackUrl = computed(() => setup.value
  ? new URL(API_BASE_URL + setup.value.callback_path, window.location.origin).href : '')

async function refresh() {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try {
    setup.value = await apiRequest<Setup>(`${path}/setup`)
  } catch (err) {
    error.value = err instanceof Error ? err.message : '读取回调配置失败'
  } finally { busy.value = false }
}
function cancel() {
  credentials.value = emptyCredentials()
  editing.value = false
}
watch(() => props.enabled, enabled => { if (enabled) cancel() })
async function save() {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try {
    await apiRequest(`${path}/credentials`, { method: 'POST', body: JSON.stringify(credentials.value) })
    cancel()
  } catch (err) {
    error.value = err instanceof Error ? err.message : '保存微信客服凭据失败'
    return
  } finally { busy.value = false }
  await refresh()
  emit('changed')
}
onMounted(refresh)
</script>

<template>
  <section class="official">
    <div class="panel-title"><b>微信客服接入</b>
      <button class="btn secondary small" :disabled="busy" @click="refresh">刷新验签状态</button>
    </div>
    <p>企业管理员在微信客服中授权可调用接口的应用及本客服账号，再将接收事件服务器设置为下方地址。</p>
    <div v-if="setup" class="endpoint">
      <div><small>回调 URL</small><code>{{ callbackUrl }}</code></div>
      <button aria-label="复制回调地址" @click="emit('copy', callbackUrl)"><Copy :size="15" /></button>
    </div>
    <p v-if="setup">应用凭据{{ setup.configured ? '已配置' : '待配置' }} · 回调{{ setup.callback_verified ? '已验签' : '待验签' }}</p>
    <p v-if="setup && canManage && enabled">停用账号后可更新应用凭据。</p>
    <button v-if="setup && canManage && !enabled && !editing" class="btn secondary small" @click="editing=true">
      {{ setup.configured ? '更新凭据' : '配置凭据' }}
    </button>
    <p v-if="setup?.configured && setup.callback_verified">启用账号后，请从客服入口发一条客户文字消息，在微信内查看回复并刷新收发统计。</p>
    <form v-if="canManage && !enabled && editing" @submit.prevent="save">
      <div class="form-grid">
        <label>企业 ID（CorpID）<input v-model.trim="credentials.corp_id" required></label>
        <label>应用 Secret<input v-model="credentials.app_secret" required type="password" autocomplete="new-password"></label>
        <label>回调 Token<input v-model="credentials.token" required type="password" autocomplete="new-password"></label>
        <label>回调 EncodingAESKey<input v-model.trim="credentials.encoding_aes_key" required minlength="43" maxlength="43" type="password" autocomplete="new-password"></label>
      </div>
      <div class="modal-actions">
        <button type="button" class="btn secondary" :disabled="busy" @click="cancel">取消</button>
        <button type="submit" class="btn primary" :disabled="busy">保存凭据</button>
      </div>
    </form>
    <p v-if="error" class="auth-error" role="alert">{{ error }}</p>
  </section>
</template>

<style scoped>
.official { border-top: 1px solid var(--line); padding-top: 18px; margin-top: 18px; }
.official p { font-size: 13px; color: #52627a; line-height: 1.65; }
.official .form-grid { padding: 12px 0 0; }
.official code { overflow-wrap: anywhere; }
</style>
