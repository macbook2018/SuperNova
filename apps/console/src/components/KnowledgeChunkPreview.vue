<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { ChevronLeft, ChevronRight, X } from 'lucide-vue-next'
import KnowledgeDraftHistory from './KnowledgeDraftHistory.vue'
import KnowledgeChunkEditor from './KnowledgeChunkEditor.vue'
import { apiRequest, jsonBody, type ChunkLocation, type DocumentChunkPage, type KnowledgeDocument } from '../lib/api'

const props = defineProps<{ document: KnowledgeDocument; canEdit: boolean }>()
const emit = defineEmits<{ close: []; changed: [] }>()
const editing = ref(false)
const archived = ref(false)
const confirmRestore = ref(false)
const documentPath = computed(() => '/knowledge-bases/' + props.document.knowledge_base_id + '/documents/' + props.document.id)
const dialog = ref<HTMLDialogElement | null>(null)
const list = ref<HTMLElement | null>(null)
const result = ref<DocumentChunkPage | null>(null)
const error = ref('')
const loading = ref(false)
const offset = ref(0)
const pageSize = 10
let requestNumber = 0

async function loadPage(start: number, snapshot?: string) {
  const request = ++requestNumber
  const query = new URLSearchParams({ limit: String(pageSize), offset: String(start) })
  if (snapshot) query.set('snapshot', snapshot)
  loading.value = true
  error.value = ''
  try {
    const page = await apiRequest<DocumentChunkPage>(documentPath.value + '/chunks?' + query)
    if (request !== requestNumber) return
    result.value = page
    offset.value = start
    list.value?.scrollTo(0, 0)
  } catch (cause) {
    if (request !== requestNumber) return
    result.value = null
    error.value = cause instanceof Error ? cause.message : '读取切片失败'
  } finally {
    if (request === requestNumber) loading.value = false
  }
}

function returnToLive(changed = false) {
  editing.value = false
  archived.value = false
  confirmRestore.value = false
  if (changed) emit('changed')
  void loadPage(0)
}

async function restore() {
  if (!result.value?.edited_draft_id || loading.value) return
  const request = ++requestNumber
  loading.value = true
  try {
    await apiRequest(documentPath.value + '/chunk-drafts/' + result.value.edited_draft_id + '/restore', jsonBody({ snapshot: result.value.snapshot }))
    if (request === requestNumber) returnToLive(true)
  } catch (cause) {
    if (request !== requestNumber) return
    error.value = cause instanceof Error ? cause.message : '恢复版本失败'
    confirmRestore.value = false
    loading.value = false
  }
}

function range(start: number, end = start) {
  return start === end ? String(start) : start + '–' + end
}

function locationText(loc: ChunkLocation) {
  const parts: string[] = []
  if (loc.page_number != null) parts.push('第 ' + loc.page_number + ' 页')
  if (loc.slide_number != null) parts.push('幻灯片 ' + loc.slide_number)
  if (loc.sheet_name) parts.push('工作表 ' + loc.sheet_name)
  if (loc.table_index != null) parts.push('表格 ' + (loc.table_index + 1))
  if (loc.cell_range) parts.push(loc.cell_range)
  if (loc.line_start != null) parts.push('第 ' + range(loc.line_start, loc.line_end) + ' 行')
  else if (loc.row_number != null) parts.push('第 ' + loc.row_number + ' 行')
  else if (loc.row_start != null) parts.push('第 ' + range(loc.row_start, loc.row_end) + ' 行')
  if (loc.paragraph_index != null) parts.push('段落 ' + (loc.paragraph_index + 1))
  if (loc.element_index != null) parts.push('元素 ' + (loc.element_index + 1))
  if (loc.page_char_start != null && loc.page_char_end != null) {
    parts.push('页内字符 ' + range(loc.page_char_start + 1, loc.page_char_end))
  } else {
    if (loc.block_index != null && (!parts.length || loc.start != null)) {
      parts.push('原文块 ' + (loc.block_index + 1))
    }
    if (loc.start != null && loc.end != null) parts.push('块内字符 ' + range(loc.start + 1, loc.end))
  }
  return parts.join(' · ')
}

onMounted(() => {
  dialog.value?.showModal()
  void loadPage(0)
})
onBeforeUnmount(() => { requestNumber++ })
</script>

<template>
  <dialog ref="dialog" class="chunk-preview" aria-labelledby="chunk-preview-title" @close="emit('close')">
    <header>
      <div>
        <h2 id="chunk-preview-title">{{ archived ? '历史草稿' : editing ? '切片草稿' : '切片预览' }}</h2>
        <p>{{ document.original_filename }}</p>
      </div>
      <button class="btn secondary small" autofocus aria-label="关闭切片预览" @click="dialog?.close()"><X :size="16" /></button>
    </header>
    <KnowledgeDraftHistory v-if="archived && canEdit" :path="documentPath + '/chunk-drafts'" @back="returnToLive()" />
    <KnowledgeChunkEditor v-else-if="editing && result && canEdit" :path="documentPath + '/chunk-drafts'" :snapshot="result.snapshot" @back="returnToLive()" @published="returnToLive(true)" />
    <div v-else ref="list" class="chunks" :aria-busy="loading">
      <div v-if="error" class="status" role="alert">
        <p>{{ error }}</p><button class="btn secondary small" @click="loadPage(0)">重新读取首页</button>
      </div>
      <p v-else-if="!result" class="status" role="status">正在读取已发布切片…</p>
      <template v-else>
        <p class="version">{{ result.release_revision === null ? '文档索引 v' + result.document_index_version : '知识库发布版本 ' + result.release_revision }}</p>
        <div v-if="canEdit" class="draft-tools"><button class="btn secondary small" :disabled="loading" @click="editing = true">编辑草稿</button>
          <button class="btn secondary small" :disabled="loading" @click="archived = true">历史草稿</button>
          <button v-if="result.edited_draft_id && !confirmRestore" class="btn secondary small" :disabled="loading" @click="confirmRestore = true">恢复发布前版本</button>
          <template v-if="confirmRestore"><span>恢复后，机器人会重新使用发布前的索引。</span><button class="btn secondary small" :disabled="loading" @click="restore">确认恢复</button><button class="btn secondary small" :disabled="loading" @click="confirmRestore = false">取消</button></template>
        </div>
        <p v-if="!result.items.length" class="status">此版本没有切片。</p>
        <article v-for="chunk in result.items" :key="chunk.id">
          <h3>切片 {{ chunk.chunk_index + 1 }} <small v-if="chunk.content_origin === 'manual'">人工编辑</small></h3>
          <p v-if="chunk.heading_path.length" class="heading-path">{{ chunk.heading_path.join(' › ') }}</p>
          <p class="body">{{ chunk.content }}</p>
          <details v-if="chunk.locations.length > 1">
            <summary>{{ chunk.content_origin === 'manual' ? '改写所据原文' : '原文位置' }} · {{ locationText(chunk.locations[0]) }}</summary>
            <ul>
              <li v-for="(loc, i) in chunk.locations.slice(1)" :key="i">{{ locationText(loc) }}</li>
            </ul>
          </details>
          <small v-else-if="chunk.locations.length">{{ chunk.content_origin === 'manual' ? '改写所据原文' : '原文位置' }} · {{ locationText(chunk.locations[0]) }}</small>
          <small v-else>此索引未记录原文位置</small>
        </article>
      </template>
    </div>
    <footer v-if="!editing && !archived && result && result.items.length">
      <small aria-live="polite">第 {{ Math.floor(offset / pageSize) + 1 }} 页</small>
      <div>
        <button class="btn secondary small" :disabled="loading || offset === 0" @click="loadPage(offset - pageSize, result.snapshot)"><ChevronLeft :size="15" />上一页</button>
        <button class="btn secondary small" :disabled="loading || !result.has_more" @click="loadPage(offset + pageSize, result.snapshot)">下一页<ChevronRight :size="15" /></button>
      </div>
    </footer>
  </dialog>
</template>

<style scoped>
.chunk-preview { width: min(720px, calc(100% - 32px)); max-height: 85vh; margin: auto; padding: 0; border: 1px solid #dce4ef; border-radius: 16px; color: #273750; background: white; box-shadow: 0 20px 65px #192b4d28; }
.chunk-preview[open] { display: flex; flex-direction: column; }
.chunk-preview::backdrop { background: #15233f66; }
header, footer { display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 16px 20px; }
header { border-bottom: 1px solid #e5ebf3; }
header div { min-width: 0; }
h2, h3, p, ul { margin: 0; }
h2 { font-size: 18px; } h3 { font-size: 14px; }
header p, .version, .heading-path, details, small { color: #596b83; font-size: 13px; }
header p { margin-top: 3px; overflow-wrap: anywhere; }
.draft-tools { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; margin: 12px 0; }
.chunks { overflow-y: auto; overscroll-behavior: contain; padding: 16px 20px; }
article { padding: 16px 0; border-bottom: 1px solid #e5ebf3; }
article:last-child { border-bottom: 0; }
.body { white-space: pre-wrap; overflow-wrap: anywhere; margin: 8px 0; line-height: 1.65; }
.heading-path, .status p { margin: 6px 0; }
details, .heading-path { overflow-wrap: anywhere; }
summary { cursor: pointer; } ul { padding-left: 22px; }
footer { border-top: 1px solid #e5ebf3; } footer div { display: flex; gap: 8px; }
</style>
