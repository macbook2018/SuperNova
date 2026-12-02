<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { apiRequest } from '../lib/api'
import { amountLabel, stateLabel } from '../lib/billing'

defineProps<{canManage: boolean}>()
interface Difference {
  id: string
  kind: string
  reference_id: string
  reasons: string[]
  local_rows: unknown[]
  provider_rows: unknown[]
  review_note: string | null
  reviewed_at: string | null
}
interface Run {
  id: string
  business_date: string
  provider: string
  merchant_id: string
  status: string
  source_count: number
  local_count: number
  created_at: string
}
interface Report extends Run {
  totals: Record<string, {
    provider_received_minor: number; local_received_minor: number
    provider_refunded_minor: number; local_refunded_minor: number
  }>
  matched: Array<{kind: string; reference_id: string; order_id: string; journal_id: string; amount_minor: number; currency: string; provider_reference: string}>
  differences: Difference[]
}
const reasons: Record<string, string> = {
  provider_entry_missing: '缺少渠道记录', multiple_provider_entries: '同笔交易存在多条渠道记录',
  internal_entry_missing: '缺少平台交易', amount_minor_mismatch: '金额不一致',
  currency_mismatch: '币种不一致', provider_reference_mismatch: '渠道流水号不一致',
  order_id_mismatch: '订单号不一致', journal_missing: '缺少记账凭证',
  journal_reference_mismatch: '凭证与原交易不一致', reversal_reference_mismatch: '退款关联原交易不一致',
  journal_unbalanced: '借贷不平衡', journal_posting_mismatch: '科目或分录金额不一致',
  subscription_benefit_conflict: '到账后套餐周期发生冲突', orphan_journal: '账本凭证缺少订单关联',
}
const endpoint = '/admin/billing/payment-reconciliations'
const utcToday = () => new Date().toISOString().slice(0, 10)
const date = ref(utcToday())
const runs = ref<Run[]>([])
const selected = ref<Report | null>(null)
const busy = ref(false)
const error = ref('')
const notice = ref('')
const notes = ref<Record<string, string>>({})

async function withStatus(task: () => Promise<void>) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  notice.value = ''
  try {
    await task()
  } catch (e) {
    error.value = e instanceof Error ? e.message : '支付对账请求失败。'
  } finally {
    busy.value = false
  }
}
async function detail(id: string) {
  const report = await apiRequest<Report>(`${endpoint}/${id}`)
  selected.value = report
  notes.value = {}
}
async function load() {
  runs.value = await apiRequest<Run[]>(endpoint)
  if (selected.value) await detail(selected.value.id)
}
async function run() {
  if (!date.value || date.value > utcToday()) throw new Error('请选择 UTC 今天或更早的交易日。')
  const report = await apiRequest<Report>(endpoint, {
    method: 'POST', body: JSON.stringify({ business_date: date.value }),
  })
  selected.value = report
  await load()
  notice.value = `${date.value} 日终对账已完成。`
}
async function review(diff: Difference) {
  const id = selected.value?.id
  const note = notes.value[diff.id]?.trim()
  if (!note || !id) return
  await apiRequest(`${endpoint}/${id}/differences/${diff.id}/review`, {
    method: 'POST', body: JSON.stringify({ note }),
  })
  await load()
  notice.value = '已保存差异核对记录。'
}
onMounted(() => withStatus(load))
</script>

<template>
  <p v-if="error" class="billing-feedback" role="alert">{{ error }}</p>
  <p v-if="notice" class="billing-feedback" role="status">{{ notice }}</p>
  <section class="panel billing-panel">
    <div class="panel-title"><div><b>日终对账记录</b><small>测试支付渠道，按 UTC 交易日核对。</small></div><button class="btn secondary small" :disabled="busy" @click="withStatus(load)">刷新</button></div>
    <form v-if="canManage" class="billing-form" @submit.prevent="withStatus(run)">
      <label>交易日（UTC）<input v-model="date" type="date" :max="utcToday()" required></label><button class="btn primary" :disabled="busy">执行对账</button>
    </form>
    <div v-if="runs.length" class="billing-table-wrap"><table class="billing-table">
      <thead><tr><th>交易日（UTC）</th><th>渠道 / 商户</th><th>渠道记录</th><th>本地记录</th><th>对账结果</th><th></th></tr></thead>
      <tbody><tr v-for="row in runs" :key="row.id">
        <td>{{ row.business_date }}<small>执行于 {{ new Date(row.created_at).toLocaleString() }}</small></td>
        <td>{{ row.provider }}<small>{{ row.merchant_id }}</small></td><td>{{ row.source_count }}</td><td>{{ row.local_count }}</td><td>{{ stateLabel(row.status) }}</td>
        <td><button class="btn secondary small" :disabled="busy" @click="withStatus(() => detail(row.id))">查看报告</button></td>
      </tr></tbody>
    </table></div><p v-else-if="!busy && !error">尚无支付对账记录。</p>
  </section>
  <section v-if="selected" class="panel billing-panel">
    <div class="panel-title"><div><b>{{ selected.business_date }} 对账报告</b><small>{{ selected.id }}</small></div></div>
    <p>{{ stateLabel(selected.status) }} · {{ selected.differences.length }} 条差异</p>
    <div v-if="Object.keys(selected.totals).length" class="billing-table-wrap"><table class="billing-table">
      <thead><tr><th>币种</th><th>渠道收款</th><th>本地收款</th><th>渠道退款</th><th>本地退款</th></tr></thead>
      <tbody><tr v-for="(totals, currency) in selected.totals" :key="currency"><td>{{ currency }}</td>
        <td>{{ amountLabel(totals.provider_received_minor, currency) }}</td><td>{{ amountLabel(totals.local_received_minor, currency) }}</td>
        <td>{{ amountLabel(totals.provider_refunded_minor, currency) }}</td><td>{{ amountLabel(totals.local_refunded_minor, currency) }}</td></tr></tbody>
    </table></div>
    <details v-if="selected.matched.length"><summary>已匹配交易（{{ selected.matched.length }}）</summary><div class="billing-table-wrap"><table class="billing-table">
      <thead><tr><th>订单号</th><th>类型 / 金额</th><th>渠道流水</th><th>账本凭证</th></tr></thead>
      <tbody><tr v-for="item in selected.matched" :key="item.kind + item.reference_id"><td>{{ item.order_id }}</td><td>{{ item.kind === 'refund' ? '退款' : '付款' }}<small>{{ amountLabel(item.amount_minor, item.currency) }}</small></td>
        <td>{{ item.provider_reference }}</td><td>{{ item.journal_id }}</td></tr></tbody>
    </table></div></details>
    <div v-for="item in selected.differences" :key="item.id">
      <p><b>{{ item.kind === 'refund' ? '退款' : '付款' }}</b> · {{ item.reference_id }}</p>
      <p>{{ item.reasons.map(code => reasons[code] ?? code).join('、') }}</p>
      <details><summary>交易证据</summary><p>渠道记录</p><pre>{{ JSON.stringify(item.provider_rows, null, 2) }}</pre><p>本地记录</p><pre>{{ JSON.stringify(item.local_rows, null, 2) }}</pre></details>
      <p v-if="item.reviewed_at">已核对 · {{ new Date(item.reviewed_at).toLocaleString() }} · {{ item.review_note }}</p>
      <form v-else-if="canManage" class="billing-form" @submit.prevent="withStatus(() => review(item))">
        <label>核对说明<textarea v-model="notes[item.id]" required rows="2" maxlength="500"></textarea></label>
        <button class="btn secondary" :disabled="busy || !notes[item.id]?.trim()">提交核对记录</button>
      </form>
    </div>
  </section>
</template>
