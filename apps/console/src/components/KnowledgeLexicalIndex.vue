<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { apiRequest, type LexicalIndexState } from '../lib/api'

const props = defineProps<{ kbId: string; owner: boolean }>()
const emit = defineEmits<{ changed: [] }>()
const state = ref<LexicalIndexState | null>(null)
const busy = ref(false)
const error = ref('')
let alive = true
let timer: ReturnType<typeof setTimeout> | undefined

const labels = { off: '默认关键词检索', empty: '等待已就绪文档', building: '正在建立词法索引', ready: '中文 BM25 已生效', failed: '部分文档索引失败' }

async function sync(algorithm?: 'pg_trgm' | 'bm25_zh_v1') {
  if (busy.value) return
  clearTimeout(timer)
  busy.value = true
  error.value = ''
  try {
    const path = '/knowledge-bases/' + props.kbId + '/lexical-index'
    const next = await apiRequest<LexicalIndexState>(path, algorithm ? {
      method: 'PUT', body: JSON.stringify({ algorithm }),
    } : {})
    if (!alive) return
    const changed = state.value && state.value.effective_algorithm !== next.effective_algorithm
    state.value = next
    if (changed || algorithm) emit('changed')
    if (next.status === 'building') timer = setTimeout(() => { void sync() }, 2500)
  } catch (cause) {
    if (alive) error.value = cause instanceof Error ? cause.message : '读取词法索引失败'
  } finally {
    if (alive) busy.value = false
  }
}

onMounted(() => sync())
onBeforeUnmount(() => { alive = false; clearTimeout(timer) })
</script>

<template>
  <div class="lexical-index">
    <div>
      <strong>中文词法检索</strong>
      <span v-if="state" role="status">{{ labels[state.status] }}</span>
      <small v-if="state && state.algorithm === 'bm25_zh_v1'">已索引 {{ state.indexed_chunks }} / {{ state.total_chunks }} 个切片</small>
      <small v-if="state?.status === 'building' || state?.status === 'failed'">索引就绪前使用原关键词检索。</small>
    </div>
    <div class="actions">
      <button v-if="owner && state?.status === 'off'" class="btn secondary small" :disabled="busy" @click="sync('bm25_zh_v1')">启用中文 BM25</button>
      <button v-if="owner && state?.status === 'failed'" class="btn secondary small" :disabled="busy" @click="sync('bm25_zh_v1')">重试失败文档</button>
      <button v-if="owner && state && state.status !== 'off'" class="btn secondary small" :disabled="busy" @click="sync('pg_trgm')">切回默认检索</button>
      <button v-if="error || (state && state.status !== 'off')" class="btn secondary small" :disabled="busy" @click="sync()">刷新状态</button>
    </div>
    <small v-if="error" role="alert">{{ error }}</small>
  </div>
</template>

<style scoped>
.lexical-index { display: flex; align-items: center; flex-wrap: wrap; gap: 10px 20px; padding: 12px 20px; border-bottom: 1px solid #e4eaf2; }
.lexical-index strong, .lexical-index span { font-size: 13px; margin-right: 10px; }
.lexical-index small { display: block; margin-top: 3px; color: #596b83; }
.actions { display: flex; flex-wrap: wrap; gap: 8px; margin-left: auto; }
</style>
