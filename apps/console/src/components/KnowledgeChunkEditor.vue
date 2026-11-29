<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import KnowledgeDraftHistory from './KnowledgeDraftHistory.vue'
import { apiRequest, jsonBody, type DraftPage, type DraftState, type PreviewChunk } from '../lib/api'

const props = defineProps<{ path: string; snapshot: string }>()
const emit = defineEmits<{ back: []; published: [] }>()
const page = ref<DraftPage | null>(null)
const offset = ref(0)
const busy = ref(false)
const error = ref('')
const mode = ref<'edit' | 'split' | 'merge' | null>(null)
const selected = ref<PreviewChunk | null>(null)
const neighbor = ref<PreviewChunk | null>(null)
const text = ref('')
const splitAt = ref(0)
const history = ref(false)
const confirmPublish = ref(false)
const size = 10
let alive = true
let timer: ReturnType<typeof setTimeout> | undefined

const canEdit = computed(() => !busy.value && page.value?.candidate_status !== 'building' && page.value?.candidate_status !== 'published')
const statusText: Record<string, string> = {
  building: '正在构建待发布索引…', ready: '索引已就绪，可以发布', failed: '构建失败，可修改草稿或重试', published: '此修订已发布',
}

function clearEdit() {
  selected.value = null
  mode.value = null
  neighbor.value = null
  confirmPublish.value = false
}

function guard() {
  return { snapshot: props.snapshot, revision: page.value!.revision }
}

async function perform(work: () => Promise<void>) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try { await work() }
  catch (err) { if (alive) error.value = err instanceof Error ? err.message : '操作失败' }
  finally { if (alive) busy.value = false }
}

function scheduleRefresh() {
  clearTimeout(timer)
  if (!alive || page.value?.candidate_status !== 'building') return
  timer = setTimeout(() => {
    if (busy.value) scheduleRefresh()
    else void perform(() => readPage(offset.value, page.value!.id, page.value!.revision))
  }, 2000)
}

async function readPage(start: number, id: string, revision?: number) {
  const params = new URLSearchParams({ offset: String(start), limit: String(size) })
  if (revision !== undefined) params.set('revision', String(revision))
  const data = await apiRequest<DraftPage>(props.path + '/' + id + '?' + params)
  if (!alive) return
  page.value = data
  offset.value = start
  scheduleRefresh()
}

function open() {
  return perform(async () => {
    const state = await apiRequest<DraftState>(props.path, jsonBody({ snapshot: props.snapshot }))
    if (!alive) return
    await readPage(0, state.id, state.revision)
    if (alive) { clearEdit(); history.value = false }
  })
}

function switchPage(start: number) {
  return perform(async () => {
    await readPage(start, page.value!.id, page.value!.revision)
    clearEdit()
  })
}

function startEdit(chunk: PreviewChunk, action: 'edit' | 'split' | 'merge') {
  return perform(async () => {
    clearEdit()
    if (action === 'merge') {
      const next = await apiRequest<DraftPage>(props.path + '/' + page.value!.id + '?limit=1&offset=' + (chunk.chunk_index + 1) + '&revision=' + page.value!.revision)
      if (!alive) return
      neighbor.value = next.items[0]
      if (!neighbor.value) throw new Error('没有可合并的下一片')
    }
    selected.value = chunk
    mode.value = action
    text.value = chunk.content
    splitAt.value = 0
  })
}

function captureCaret(event: Event) {
  const input = event.target as HTMLTextAreaElement
  // JavaScript selection offsets use UTF-16. The API counts Unicode code points.
  splitAt.value = Array.from(input.value.slice(0, input.selectionStart)).length
}

function save() {
  return perform(async () => {
    const chunk = selected.value!
    const kind = mode.value!
    const change = { kind, chunk_id: chunk.id, ...(kind === 'edit' ? { content: text.value }
      : kind === 'split' ? { at: splitAt.value } : { next_id: neighbor.value!.id }) }
    const state = await apiRequest<DraftState>(props.path + '/' + page.value!.id + '/changes', jsonBody({ ...guard(), change }))
    if (!alive) return
    clearEdit()
    history.value = false
    await readPage(Math.min(offset.value, Math.floor((state.item_count - 1) / size) * size), state.id, state.revision)
  })
}

function prepare() {
  return perform(async () => {
    const state = await apiRequest<DraftState>(props.path + '/' + page.value!.id + '/prepare', jsonBody(guard()))
    if (alive) await readPage(offset.value, state.id, state.revision)
  })
}

function publish() {
  return perform(async () => {
    await apiRequest(props.path + '/' + page.value!.id + '/publish', jsonBody(guard()))
    if (alive) emit('published')
  })
}

onMounted(open)
onBeforeUnmount(() => { alive = false; clearTimeout(timer) })
</script>

<template>
  <section class="draft-body">
    <div class="bar"><button class="btn secondary small" @click="emit('back')">返回已发布切片</button><strong v-if="page">草稿修订 {{ page.revision }} · {{ page.item_count }} 片</strong></div>
    <div v-if="error" role="alert" class="error">{{ error }} <button class="btn secondary small" :disabled="busy" @click="open">重新读取草稿</button></div>
    <p v-if="!page && !error" role="status">正在读取草稿…</p>
    <template v-if="page">
      <div class="bar tools">
        <button class="btn secondary small" :disabled="busy" @click="history = !history">{{ history ? '返回草稿正文' : '修改记录与差异' }}</button>
        <span v-if="page.candidate_status" role="status">{{ statusText[page.candidate_status] }}</span>
        <button v-if="!page.candidate_status || page.candidate_status === 'failed'" class="btn primary small" :disabled="busy || !page.revision || !!selected" @click="prepare">{{ page.candidate_status === 'failed' ? '重新构建' : '构建待发布版本' }}</button>
        <button v-if="page.candidate_status === 'ready' && !confirmPublish" class="btn primary small" :disabled="busy || !!selected" @click="confirmPublish = true">发布到检索</button>
      </div>
      <div v-if="confirmPublish" class="confirm"><p>发布后，绑定此知识库的机器人会使用本次修改。</p><button class="btn primary small" :disabled="busy" @click="publish">确认发布</button> <button class="btn secondary small" :disabled="busy" @click="confirmPublish = false">取消</button></div>
      <KnowledgeDraftHistory v-if="history" :path="path" :draft-id="page.id" @back="history = false" />
      <template v-else>
        <article v-for="chunk in page.items" :key="chunk.id">
          <h3>切片 {{ chunk.chunk_index + 1 }} <small v-if="chunk.content_origin === 'manual'">人工编辑</small></h3>
          <p v-if="chunk.heading_path.length" class="path">{{ chunk.heading_path.join(' › ') }}</p>
          <p class="text">{{ chunk.content }}</p>
          <template v-if="selected?.id === chunk.id">
            <label v-if="mode === 'edit'">修改后的正文<textarea v-model="text" rows="5" :disabled="busy" /></label>
            <label v-else-if="mode === 'split'">在正文中点击或用方向键定位拆分处<textarea readonly :value="chunk.content" rows="5" @click="captureCaret" @keyup="captureCaret" @select="captureCaret" /><small>拆分位置 · 第 {{ splitAt }} 个字符后</small></label>
            <div v-else-if="neighbor"><strong>将接在本片之后的正文</strong><p class="text after">{{ neighbor.content }}</p></div>
            <div class="bar"><button class="btn primary small" :disabled="busy || (mode === 'split' && (splitAt <= 0 || splitAt >= Array.from(chunk.content).length))" @click="save">保存到草稿</button><button class="btn secondary small" :disabled="busy" @click="clearEdit">取消</button></div>
          </template>
          <div v-else class="bar">
            <button class="btn secondary small" :disabled="!canEdit || !!selected" @click="startEdit(chunk, 'edit')">编辑正文</button>
            <button class="btn secondary small" :disabled="!canEdit || !!selected" @click="startEdit(chunk, 'split')">拆分</button>
            <button v-if="chunk.chunk_index + 1 < page.item_count" class="btn secondary small" :disabled="!canEdit || !!selected" @click="startEdit(chunk, 'merge')">合并下一片</button>
          </div>
        </article>
        <div class="bar pages"><small>第 {{ Math.floor(offset / size) + 1 }} 页</small>
          <button class="btn secondary small" :disabled="busy || !!selected || !offset" @click="switchPage(offset - size)">上一页</button>
          <button class="btn secondary small" :disabled="busy || !!selected || offset + size >= page.item_count" @click="switchPage(offset + size)">下一页</button></div>
      </template>
    </template>
  </section>
</template>

<style scoped>
.draft-body { overflow-y: auto; padding: 16px 20px; overscroll-behavior: contain; }
.bar { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.tools, .pages, .confirm, .error { margin: 14px 0; }
article { border-top: 1px solid #e0e7ef; padding: 14px 0; }
h3 { margin: 0; font-size: 14px; } small, .path { color: #596b83; }
.text, textarea { white-space: pre-wrap; overflow-wrap: anywhere; line-height: 1.6; }
.text { margin: 8px 0 12px; } label, textarea, details strong { display: block; }
textarea { width: 100%; padding: 8px; margin: 5px 0 10px; font: inherit; border: 1px solid #a7b4c6; border-radius: 6px; }
details { margin: 8px 0; } summary { cursor: pointer; } .before, .after, .confirm, .error { padding: 10px; border-radius: 6px; }
.before { background: #fff0ef; } .after { background: #edf6f0; } .confirm { background: #f0f4fb; } .error { color: #922; background: #fff4f1; }
</style>
