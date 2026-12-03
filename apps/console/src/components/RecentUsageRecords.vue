<script setup lang="ts">
import { Activity } from 'lucide-vue-next'
import type { UsageRecord } from '../lib/api'

defineProps<{
  records: UsageRecord[] | null
  failed: boolean
  limit: number
  detailed?: boolean
}>()
defineEmits<{ retry: []; viewAll: [] }>()
</script>

<template>
  <section class="panel" :aria-label="detailed ? '最近调用记录' : '最近调用'">
    <div class="panel-title">
      <div>
        <b>{{ detailed ? '最近调用记录' : '最近调用' }}</b>
        <small v-if="detailed">记录助手、供应商模型、状态、Token 和响应时间；不保存对话正文。</small>
        <small v-else>最多展示最新 {{ limit }} 条模型网关请求</small>
      </div>
      <button v-if="!detailed" class="btn secondary small" @click="$emit('viewAll')">查看全部 →</button>
    </div>
    <div v-if="failed" class="empty">
      <b role="alert">最近调用读取失败</b>
      <button class="btn secondary small" @click="$emit('retry')">重试最近调用</button>
    </div>
    <div v-else-if="records === null" class="empty" role="status">正在读取最近调用…</div>
    <div v-else-if="records.length" class="usage-list">
      <div v-for="record in records" :key="record.id" class="usage-row">
        <div>
          <b>{{ record.persona_slug }}</b>
          <small><template v-if="detailed">{{ record.model_source === 'platform' ? '平台模型' : '自定义模型' }} · {{ record.model_name }} · </template>{{ new Date(record.created_at).toLocaleString() }}</small>
        </div>
        <span v-if="detailed">{{ record.prompt_tokens?.toLocaleString() ?? '—' }} / {{ record.completion_tokens?.toLocaleString() ?? '—' }}</span>
        <span>{{ record.total_tokens?.toLocaleString() ?? '未统计' }} Token</span>
        <label :class="record.status === 'succeeded' ? 'running' : 'paused'">{{ record.status === 'succeeded' ? '成功' : record.status === 'cancelled' ? '已取消' : '失败' }}</label>
        <small v-if="detailed">{{ record.latency_ms.toLocaleString() }} ms</small>
      </div>
    </div>
    <div v-else class="empty">
      <Activity :size="26" />
      <b>{{ detailed ? '暂无模型调用记录' : '暂时没有调用记录' }}</b>
      <small>{{ detailed ? '通过 API 接口发起一次模型请求后，真实记录会显示在这里。' : '创建 API Key 并通过 /v1/chat/completions 发起一次请求后，这里会显示真实用量。' }}</small>
    </div>
  </section>
</template>
