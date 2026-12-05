<script setup lang="ts">
import { ref, watch } from 'vue'
import { apiRequest } from '../lib/api'

const props = defineProps<{ instances: { id: string; name: string }[] }>()
const instance = ref(props.instances[0]?.id || '')
const keyword = ref(''),
  page = ref(1),
  total = ref(0),
  error = ref('')
type Item = { cid: string; user_id: string; title: string; updated_at: string }
const rows = ref<Item[]>([]),
  selected = ref<Item | null>(null)
const history = ref<{ role: string; text: string; sender: string | null }[]>([])
let sequence = 0,
  detail = 0
async function load() {
  const sequenceNow = ++sequence
  ++detail
  selected.value = null
  history.value = []
  rows.value = []
  total.value = 0
  error.value = ''
  try {
    const q = new URLSearchParams({ page: String(page.value), keyword: keyword.value })
    const data = await apiRequest<{ items: Item[]; total: number }>(
      `/inbox/astrbot/${instance.value}/conversations?${q}`,
    )
    if (sequenceNow === sequence) {
      rows.value = data.items
      total.value = data.total
    }
  } catch (e) {
    if (sequenceNow === sequence) error.value = (e as Error).message
  }
}
async function open(row: Item) {
  const id = ++detail
  selected.value = row
  history.value = []
  error.value = ''
  try {
    const q = new URLSearchParams({ cid: row.cid, user_id: row.user_id })
    const data = await apiRequest<{ items: typeof history.value }>(
      `/inbox/astrbot/${instance.value}/history?${q}`,
    )
    if (id === detail) history.value = data.items
  } catch (e) {
    if (id === detail) error.value = (e as Error).message
  }
}
function search() {
  if (page.value === 1) void load()
  else page.value = 1
}
watch(instance, search)
watch(page, load, { immediate: true })
</script>
<template>
  <section class="panel archive">
    <form @submit.prevent="search">
      <select v-model="instance" aria-label="历史实例">
        <option v-for="i in instances" :key="i.id" :value="i.id">{{ i.name }}</option>
      </select>
      <input v-model="keyword" placeholder="搜索历史会话" /><button class="btn secondary">
        查询
      </button>
    </form>
    <p v-if="error" role="alert">{{ error }}</p>
    <div class="archive-grid">
      <aside>
        <button v-for="r in rows" :key="r.user_id + r.cid" @click="open(r)">
          {{ r.title || r.user_id }}<small>{{ r.updated_at }}</small>
        </button>
        <p v-if="!rows.length && !error">暂无历史会话</p>
        <footer>
          <button :disabled="page === 1" @click="page--">上一页</button> {{ page }} /
          {{ Math.max(1, Math.ceil(total / 20)) }}
          <button :disabled="page * 20 >= total" @click="page++">下一页</button>
        </footer>
      </aside>
      <section>
        <h3>{{ selected?.title || selected?.user_id || '选择历史会话' }}</h3>
        <p v-for="(m, i) in history" :key="i">
          <b>{{ m.sender || (m.role === 'user' ? '客户' : 'AI 助手') }}</b
          ><br />{{ m.text }}
        </p>
        <small v-if="selected && !history.length && !error">暂无文字消息</small>
      </section>
    </div>
  </section>
</template>
<style scoped>
.archive {
  padding: 20px;
}
.archive form,
.archive footer {
  display: flex;
  align-items: center;
  gap: 8px;
}
.archive input,
.archive select,
.archive button {
  padding: 7px;
  border: 1px solid #dce3ed;
  background: white;
  border-radius: 7px;
}
.archive-grid {
  display: grid;
  grid-template-columns: minmax(180px, 32%) 1fr;
  gap: 20px;
  margin-top: 18px;
}
.archive aside > button {
  display: block;
  text-align: left;
  width: 100%;
  margin-bottom: 7px;
}
.archive small {
  display: block;
  color: #67758a;
}
.archive p {
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
.archive h3 {
  margin-top: 0;
}
</style>
