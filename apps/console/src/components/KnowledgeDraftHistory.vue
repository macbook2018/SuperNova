<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { apiRequest, type DraftHistoryEntry, type DraftState } from '../lib/api'
const props = defineProps<{ path: string; draftId?: string }>()
const emit = defineEmits<{ back: [] }>()
const drafts = ref<(DraftState & { created_at: string })[]>([])
const entries = ref<DraftHistoryEntry[]>([])
const selected = ref(props.draftId ?? '')
const moreDrafts = ref(false)
const moreEntries = ref(false)
const busy = ref(false)
const error = ref('')
const operations: Record<string, string> = { edit: '编辑', merge: '合并', split: '拆分' }
let alive = true
async function load(append = false) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try {
    if (selected.value) {
      const rows = append ? entries.value : []
      const cursor = rows.length ? '&before=' + rows[rows.length - 1].revision : ''
      const next = await apiRequest<DraftHistoryEntry[]>(props.path + '/' + selected.value + '/changes?limit=10' + cursor)
      if (!alive) return
      entries.value = rows.concat(next)
      moreEntries.value = next.length === 10 && next[next.length - 1].revision > 1
    } else {
      const rows = append ? drafts.value : []
      const next = await apiRequest<(DraftState & { created_at: string })[]>(props.path + '?limit=10&offset=' + rows.length)
      if (!alive) return
      drafts.value = rows.concat(next)
      moreDrafts.value = next.length === 10
    }
  } catch (err) { if (alive) error.value = err instanceof Error ? err.message : '读取修改记录失败' }
  finally { if (alive) busy.value = false }
}
function selectDraft(id: string) { selected.value = id; entries.value = []; moreEntries.value = false; void load() }
onMounted(() => load())
onBeforeUnmount(() => { alive = false })
</script>
<template>
  <section class="history">
    <button v-if="selected && !draftId" class="btn secondary small" :disabled="busy" @click="selected = ''">返回草稿列表</button>
    <button v-else class="btn secondary small" @click="emit('back')">返回正文</button>
    <p v-if="error" role="alert">{{ error }} <button class="btn secondary small" @click="load()">重新读取</button></p>
    <template v-if="selected">
      <p v-if="!busy && !error && !entries.length">还没有修改记录。</p>
      <article v-for="entry in entries" :key="entry.revision">
        <h3>修订 {{ entry.revision }} · {{ operations[entry.operation] }}</h3>
        <small>{{ new Date(entry.created_at).toLocaleString() }} · 操作者 {{ entry.actor_id }}</small>
        <details><summary>查看修改前后正文</summary>
          <b>修改前</b><p v-for="row in entry.before" :key="row.id" class="before">{{ row.content }}</p>
          <b>修改后</b><p v-for="row in entry.after" :key="row.id" class="after">{{ row.content }}</p>
        </details>
      </article>
      <button v-if="moreEntries" class="btn secondary small" :disabled="busy" @click="load(true)">更早的修改</button>
    </template>
    <template v-else>
      <p v-if="!busy && !error && !drafts.length">这份文档还没有保存过修改。</p>
      <article v-for="draft in drafts" :key="draft.id">
        <h3>{{ new Date(draft.created_at).toLocaleString() }} · {{ draft.revision }} 次修改</h3>
        <span>{{ draft.candidate_status === 'published' ? '有发布记录' : '草稿' }} · {{ draft.item_count }} 片 </span>
        <button class="btn secondary small" :disabled="busy" @click="selectDraft(draft.id)">查看修改记录</button>
      </article>
      <button v-if="moreDrafts" class="btn secondary small" :disabled="busy" @click="load(true)">更多草稿</button>
    </template>
  </section>
</template>
<style scoped>
.history { padding: 16px 20px; overflow-y: auto; } article { padding: 12px 0; border-bottom: 1px solid #e0e7ef; }
h3 { margin: 0 0 5px; font-size: 14px; } small, span { color: #596b83; font-size: 12px; }
details { margin-top: 8px; } summary { cursor: pointer; } details b { display: block; margin-top: 8px; }
.before, .after { margin: 6px 0; padding: 8px; border-radius: 6px; white-space: pre-wrap; overflow-wrap: anywhere; }
.before { background: #fff0ef; } .after { background: #edf6f0; }
</style>
