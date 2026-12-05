<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { API_BASE_URL, apiRequest } from '../lib/api'

type Site = { id: string; name: string; persona_id: string; origins: string[] }
const props = defineProps<{
  owner: boolean
  personas: { id: string; name: string; enabled: boolean }[]
}>()
const sites = ref<Site[]>([]),
  editing = ref(false),
  busy = ref(false),
  notice = ref('')
const recording = ref(false)
const draft = ref({ id: '', name: '', persona_id: '', origins: '' })
const available = computed(() => props.personas.filter((p) => p.enabled))
const api = new URL(API_BASE_URL, location.origin).href.replace(/\/$/, '')
const link = (site: Site) => api + '/web-chat/' + site.id + '/'
const embed = (site: Site) =>
  '<script defer src="' +
  api +
  '/web-assets/widget.js" data-site="' +
  site.id +
  '"><' +
  '/script>'
async function load() {
  try {
    const [list, policy] = await Promise.all([
      apiRequest<Site[]>('/web-sites'),
      apiRequest<{ enabled: boolean }>('/inbox/settings'),
    ])
    sites.value = list
    recording.value = policy.enabled
  } catch (e) {
    notice.value = (e as Error).message
  }
}
function edit(site?: Site) {
  draft.value = site
    ? { ...site, origins: site.origins.join('\n') }
    : {
        id: '',
        name: '',
        persona_id: available.value[0]?.id || '',
        origins: '',
      }
  editing.value = true
  notice.value = ''
}
async function save() {
  busy.value = true
  try {
    const d = draft.value
    await apiRequest('/web-sites' + (d.id ? '/' + d.id : ''), {
      method: d.id ? 'PUT' : 'POST',
      body: JSON.stringify({
        name: d.name.trim(),
        persona_id: d.persona_id,
        origins: d.origins.split(/[\s,，]+/).filter(Boolean),
      }),
    })
    editing.value = false
    await load()
  } catch (e) {
    notice.value = (e as Error).message
  } finally {
    busy.value = false
  }
}
async function copy(value: string) {
  try {
    await navigator.clipboard.writeText(value)
    notice.value = '已复制'
  } catch {
    notice.value = '请选中下方内容后手动复制'
  }
}
onMounted(load)
</script>
<template>
  <section class="sites">
    <div class="site-head">
      <h2>客服站点</h2>
      <button v-if="owner" class="btn primary" @click="edit()">创建站点</button>
    </div>
    <p v-if="!recording" class="note">
      开放咨询前，请在「对话记录」的设置中启用记录并选择保留期限。
    </p>
    <p v-if="notice" role="status">{{ notice }}</p>
    <form v-if="editing" class="panel site-form" @submit.prevent="save">
      <h3>{{ draft.id ? '编辑站点' : '创建客服站点' }}</h3>
      <label
        >站点名称<input
          required
          maxlength="80"
          v-model.trim="draft.name"
          placeholder="例如，品牌官网客服"
      /></label>
      <label
        >AI 助手<select required v-model="draft.persona_id">
          <option disabled value="">请选择已启用的助手</option>
          <option v-for="p in available" :key="p.id" :value="p.id">
            {{ p.name }}
          </option>
        </select></label
      >
      <label
        >允许嵌入的网站<textarea
          rows="3"
          v-model="draft.origins"
          placeholder="https://www.example.com"
        ></textarea
        ><small>每行一个网站来源。留空时仅开放独立客服链接。</small></label
      >
      <div>
        <button
          class="btn primary"
          :disabled="busy || !draft.name || !draft.persona_id"
        >
          保存
        </button>
        <button class="btn secondary" type="button" @click="editing = false">
          取消
        </button>
      </div>
    </form>
    <p v-if="!sites.length && !editing">暂无客服站点</p>
    <article v-for="s in sites" :key="s.id" class="panel site-card">
      <div class="site-head">
        <div>
          <h3>{{ s.name }}</h3>
          <small
            >{{ personas.find((p) => p.id === s.persona_id)?.name }} ·
            {{ s.origins.join('、') || '仅独立链接' }}</small
          >
        </div>
        <button v-if="owner" class="btn secondary small" @click="edit(s)">
          编辑站点
        </button>
      </div>
      <label
        >独立客服链接 <a :href="link(s)" target="_blank" rel="noopener">打开</a>
        <div>
          <input readonly :value="link(s)" /><button
            class="btn secondary"
            @click="copy(link(s))"
          >
            复制链接
          </button>
        </div></label
      >
      <label
        >网站悬浮按钮代码
        <div>
          <textarea rows="2" readonly :value="embed(s)"></textarea
          ><button class="btn secondary" @click="copy(embed(s))">
            复制代码
          </button>
        </div></label
      >
    </article>
  </section>
</template>
<style scoped>
.sites {
  display: grid;
  gap: 16px;
  max-width: 900px;
}
.sites h2,
.sites h3 {
  margin: 0;
}
.site-head,
.site-card label div {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
}
.site-form,
.site-card {
  display: grid;
  gap: 16px;
  padding: 20px;
}
.sites label {
  display: grid;
  gap: 6px;
  font-weight: 600;
}
.site-card label {
  display: block;
}
.site-card label div {
  margin-top: 6px;
}
.sites input,
.sites select,
.sites textarea {
  min-width: 0;
  width: 100%;
  padding: 9px;
  border: 1px solid #cbd5df;
  border-radius: 7px;
  font: inherit;
}
.sites small {
  font-weight: 400;
  color: #58677a;
}
.sites button {
  white-space: nowrap;
}
.note {
  background: #fff7dc;
  padding: 10px 14px;
  border-radius: 8px;
}
</style>
