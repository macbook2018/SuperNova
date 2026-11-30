<script setup lang="ts">
import { computed, ref } from 'vue'
import { apiRequest, rerankStatusText, type ModelProvider } from '../lib/api'

type Source = 'platform' | 'byok'
interface Destination { source: Source; provider_id: string | null; model: string; endpoint: string; timeout_ms: number }
interface Policy extends Destination { knowledge_base_ids: string[] }
interface State {
  config: Policy | null
  platform: { model: string; endpoint: string } | null
  latest_attempt: { operation: string; status: string; latency_ms: number | null; candidate_count: number; input_tokens: number | null } | null
}
const props = defineProps<{ personaId: string; providers: ModelProvider[]; books: { id: string; name: string }[] }>()
const path = computed(() => '/personas/' + props.personaId + '/knowledge-rerank')
const state = ref<State | null>(null)
const source = ref<Source>('byok')
const providerId = ref('')
const model = ref('BAAI/bge-reranker-v2-m3')
const timeout = ref(1800)
const approved = ref<string[]>([])
const action = ref('')
const message = ref('')
const error = ref('')
const available = computed(() => props.providers.filter(p => p.enabled && p.has_api_key && p.provider_type !== 'anthropic'))
const endpoint = computed(() => {
  if (source.value === 'platform') return state.value?.platform?.endpoint || ''
  const base = available.value.find(p => p.id === providerId.value)?.base_url.replace(/\/+$/, '')
  if (!base) return ''
  return base.endsWith('/rerank') ? base : base + (base.endsWith('/v1') ? '/rerank' : '/v1/rerank')
})
const selectedModel = computed(() => source.value === 'platform' ? state.value?.platform?.model || '' : model.value.trim())
const ready = computed(() => !!(endpoint.value && selectedModel.value && Number.isInteger(timeout.value)
  && timeout.value >= 200 && timeout.value <= 5000))
function apply(data: State) {
  state.value = data
  const config = data.config
  if (!config) { approved.value = []; return }
  source.value = config.source
  providerId.value = config.provider_id || ''
  model.value = config.model
  timeout.value = config.timeout_ms
  approved.value = config.knowledge_base_ids.filter(id => props.books.some(b => b.id === id))
}
async function perform(kind: 'load' | 'save' | 'probe' | 'disable') {
  if (action.value) return
  action.value = kind
  error.value = message.value = ''
  try {
    if (kind === 'load') {
      apply(await apiRequest<State>(path.value))
    } else if (kind === 'disable') {
      apply(await apiRequest<State>(path.value, { method: 'DELETE' }))
      message.value = '已关闭精排'
    } else {
      const destination: Destination = { source: source.value, provider_id: source.value === 'byok' ? providerId.value : null,
        model: selectedModel.value, endpoint: endpoint.value, timeout_ms: timeout.value }
      if (kind === 'probe') {
        const result = await apiRequest<{ status: string; latency_ms: number; matched_expected: boolean | null }>(
          path.value + '/probe', { method: 'POST', body: JSON.stringify(destination) })
        message.value = result.status === 'succeeded'
          ? '探测成功，耗时 ' + result.latency_ms + ' ms，预期答案' + (result.matched_expected ? '排在首位' : '未排在首位')
          : '探测结果：' + rerankStatusText(result.status)
        if (state.value) state.value.latest_attempt = (await apiRequest<State>(path.value)).latest_attempt
      } else {
        apply(await apiRequest<State>(path.value, { method: 'PUT',
          body: JSON.stringify({ ...destination, knowledge_base_ids: approved.value }) }))
        message.value = '已保存精排授权'
      }
    }
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : '请求失败，请重试'
  } finally { action.value = '' }
}
function onToggle(event: Event) {
  if ((event.currentTarget as HTMLDetailsElement).open && !state.value) void perform('load')
}
</script>

<template>
  <details class="full rerank" @toggle="onToggle">
    <summary>知识检索精排<span v-if="state"> · {{ state.config ? '已配置' : '已关闭' }}</span></summary>
    <p v-if="action === 'load'">正在读取配置…</p>
    <fieldset v-if="state" :disabled="!!action">
      <legend>精排供应商</legend>
      <label>凭据来源<select v-model="source"><option value="byok">我的供应商（BYOK）</option>
        <option value="platform" :disabled="!state.platform">平台精排模型{{ state.platform ? '' : '（未配置）' }}</option></select></label>
      <template v-if="source === 'byok'">
        <label>供应商<select v-model="providerId"><option value="">请选择供应商</option>
          <option v-for="p in available" :key="p.id" :value="p.id">{{ p.name }}</option></select></label>
        <label>精排模型 ID<input v-model="model" maxlength="120"></label>
      </template>
      <p v-else-if="selectedModel">{{ selectedModel }}</p>
      <label>超时（毫秒）<input v-model.number="timeout" type="number" min="200" max="5000" step="100"></label>
      <p v-if="endpoint">数据接收地址 <code>{{ endpoint }}</code></p>
      <p v-if="state.config && state.config.endpoint !== endpoint">原授权地址为 {{ state.config.endpoint }}。保存后将使用上方地址。</p>
      <div><b>允许发送片段的知识库</b><p>精排会发送用户问题和最多 20 条候选片段。若候选来自未勾选的库，本次沿用原排序。</p></div>
      <div class="choices"><label v-for="book in books" :key="book.id">
        <input v-model="approved" type="checkbox" :value="book.id">{{ book.name }}</label></div>
      <div class="actions">
        <button type="button" class="btn secondary small" :disabled="!ready" @click="perform('probe')">用示例文本探测</button>
        <button type="button" class="btn primary small" :disabled="!ready || !approved.length" @click="perform('save')">保存精排授权</button>
        <button v-if="state.config" type="button" class="btn secondary small" @click="perform('disable')">关闭精排</button>
      </div>
      <small>探测会向所选供应商发送两条固定示例，供应商可能计费。</small>
      <p v-if="state.latest_attempt">最近{{ state.latest_attempt.operation === 'probe' ? '探测' : '精排' }} ·
        {{ rerankStatusText(state.latest_attempt.status) }} · {{ state.latest_attempt.candidate_count }} 条片段 ·
        {{ state.latest_attempt.latency_ms ?? '—' }} ms · 输入 Token {{ state.latest_attempt.input_tokens ?? '未知' }}</p>
    </fieldset>
    <p v-if="error" role="alert">{{ error }} <button v-if="!state" type="button" @click="perform('load')">重试</button></p>
    <p v-if="message" role="status">{{ message }}</p>
  </details>
</template>

<style scoped>
.rerank { border-top: 1px solid #e4eaf2; padding: 12px 0; }
summary { cursor: pointer; font-weight: 600; }
fieldset { min-width: 0; border: 0; padding: 12px 0 0; display: grid; gap: 10px; }
legend { position: absolute; width: 1px; height: 1px; overflow: hidden; }
p, small { margin: 3px 0; color: #576982; font-size: 13px; overflow-wrap: anywhere; }
.choices, .actions { display: flex; gap: 8px 14px; flex-wrap: wrap; }
.choices label { display: inline-flex; flex-direction: row; align-items: center; gap: 6px; }
.choices input { width: auto; }
</style>
