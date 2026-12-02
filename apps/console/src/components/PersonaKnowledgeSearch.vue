<script setup lang="ts">
import { onBeforeUnmount, ref } from 'vue'
import { apiRequest, locationText, rerankStatusText, type PersonaKnowledgeSearchResult } from '../lib/api'

const props = defineProps<{ personaId: string }>()
const query = ref('')
const result = ref<PersonaKnowledgeSearchResult | null>(null)
const error = ref('')
const busy = ref(false)
let active = true
onBeforeUnmount(() => { active = false })

async function search() {
  const question = query.value.trim()
  if (!question || busy.value) return
  busy.value = true
  error.value = ''
  result.value = null
  try {
    const data = await apiRequest<PersonaKnowledgeSearchResult>(
      '/personas/' + props.personaId + '/knowledge-search',
      { method: 'POST', body: JSON.stringify({ query: question }) },
    )
    if (active) result.value = data
  } catch (cause) {
    if (active) error.value = cause instanceof Error ? cause.message : '检索失败，请稍后重试'
  } finally {
    if (active) busy.value = false
  }
}
</script>

<template>
  <details class="full persona-search">
    <summary>测试人格知识检索</summary>
    <p>使用已保存的人格和关联知识库，按实际引用顺序显示结果。每次测试会调用查询向量模型。</p>
    <form @submit.prevent="search">
      <input v-model="query" aria-label="检索问题" placeholder="输入客户可能会问的问题" maxlength="4000">
      <button class="btn secondary small" type="submit" :disabled="busy || !query.trim()">{{ busy ? '检索中…' : '测试检索' }}</button>
    </form>
    <p v-if="error" role="alert">{{ error }}</p>
    <div v-if="result" aria-live="polite">
      <p>「{{ result.query }}」共 {{ result.citations.length }} 条引用</p>
      <p v-if="result.context_budget_tokens != null">单轮测试的参考资料估算用量上界 {{ result.context_used_upper_bound }} / {{ result.context_budget_tokens }} Token</p>
      <ol>
        <li v-for="hit in result.citations" :key="hit.chunk_id">
          <b>{{ hit.knowledge_base_name }} · {{ hit.document_name }}</b>
          <small v-if="hit.ranking_mode"> {{ hit.ranking_mode === 'cross_kb_interleaved' ? '分组交错 · 第 ' + hit.ranking_group + ' 组' : '跨库融合' }} · 向量名次 {{ hit.vector_rank ?? '—' }} · {{ hit.lexical_method === 'bm25_zh_v1' ? 'BM25' : '关键词' }}名次 {{ hit.lexical_rank ?? '—' }}</small>
          <small v-if="hit.rerank_status === 'succeeded'">精排前第 {{ hit.retrieval_rank }} 名 · 精排得分 {{ hit.rerank_score?.toFixed(3) }}</small>
          <small v-else-if="hit.rerank_status">沿用原排序 · {{ rerankStatusText(hit.rerank_status) }}</small>
          <template v-if="hit.context_passages">
            <small>文档索引 v{{ hit.document_index_version }}<template v-if="hit.heading_path?.length"> · {{ hit.heading_path.join(' › ') }}</template></small>
            <div v-for="part in hit.context_passages" :key="part.chunk_id + '-' + part.chunk_start" class="passage">
              <b>{{ ({match: '命中', section: '同章补充', neighbor: '相邻补充'})[part.kind] }}</b> · 片段 {{ part.chunk_index + 1 }}
              <small v-if="part.content_origin === 'manual'">人工编辑 · 以下为修改后的正文</small>
              <div>{{ part.text }}</div>
              <small v-for="(loc, i) in part.source_spans ?? part.original_locations ?? part.locations ?? []" :key="i">{{ locationText(loc) }}</small>
            </div>
          </template>
          <div v-else>{{ hit.snippet }}</div>
        </li>
      </ol>
    </div>
  </details>
</template>

<style scoped>
.persona-search { padding: 12px 0; border-top: 1px solid #e4eaf2; }
summary { cursor: pointer; font-weight: 600; }
form { display: flex; gap: 10px; }
form input { flex: 1; min-width: 0; }
button { flex-shrink: 0; }
p, small { color: #596b83; font-size: 13px; }
li { margin-bottom: 12px; overflow-wrap: anywhere; }
.passage { margin: 7px 0; padding-left: 10px; border-left: 2px solid #d9e4f6; white-space: pre-wrap; }
li small { display: block; margin: 3px 0; }
</style>
