<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { apiRequest } from '../lib/api'
import { amountLabel, orderNames, stateLabel, type OrderKind } from '../lib/billing'
import PaymentReconciliation from './PaymentReconciliation.vue'

defineProps<{ canManage: boolean; canReadUsers: boolean }>()
interface OrderRecord {
  id: string; tenant_id: string; tenant_name: string | null
  buyer: { name: string; email: string } | null
  kind: OrderKind; plan_name: string | null; billing_interval: string | null
  provider: string; provider_reference: string | null; state: string
  amount_minor: number; refunded_minor: number; currency: string; currency_exponent: number
  created_at: string; paid_at: string | null
}
const channels: Record<string, string> = { wechat_native: '微信支付', alipay_page: '支付宝', simulator: '测试支付' }
const states = ['pending', 'paid', 'failed', 'partially_refunded', 'refunded']
const view = ref<'orders' | 'reconciliation'>('orders')
const search = ref('')
const provider = ref('')
const state = ref('')
const rows = ref<OrderRecord[]>([])
const total = ref(0)
const page = ref(0)
const size = 30
const filters = ref({ q: '', provider: '', state: '' })
const loading = ref(false)
const error = ref('')
let latest = 0
async function load(next: number) {
  const request = ++latest
  const params = new URLSearchParams({ limit: String(size), offset: String(next * size) })
  for (const [k, v] of Object.entries(filters.value)) if (v) params.set(k, v)
  loading.value = true
  error.value = ''
  try {
    const result = await apiRequest<{ items: OrderRecord[]; total: number }>(`/admin/billing/orders?${params}`)
    if (request !== latest) return
    rows.value = result.items
    total.value = result.total
    page.value = next
  } catch (e) {
    if (request !== latest) return
    error.value = e instanceof Error ? e.message : '读取订单失败'
    rows.value = []
    total.value = 0
  } finally {
    if (request === latest) loading.value = false
  }
}
function searchOrders() {
  filters.value = { q: search.value.trim(), provider: provider.value, state: state.value }
  void load(0)
}
const time = (date: string) => new Date(date).toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false })
onMounted(() => load(0))
</script>

<template>
  <div class="billing-tabs" aria-label="订单视图">
    <button :aria-pressed="view === 'orders'" @click="view = 'orders'">全部订单</button>
    <button :aria-pressed="view === 'reconciliation'" @click="view = 'reconciliation'">日终对账</button>
  </div>
  <PaymentReconciliation v-if="view === 'reconciliation'" :can-manage="canManage" />
  <section v-else class="panel billing-panel" aria-label="平台订单列表">
    <div class="panel-title"><b>平台订单</b><button class="btn secondary small" :disabled="loading" @click="load(page)">刷新</button></div>
    <form class="billing-form" @submit.prevent="searchOrders">
      <label>搜索订单<input v-model="search" maxlength="160" placeholder="订单号、渠道流水号或工作空间 ID"></label>
      <label>支付渠道<select v-model="provider"><option value="">全部渠道</option><option v-for="(label, code) in channels" :key="code" :value="code">{{ label }}</option></select></label>
      <label>订单状态<select v-model="state"><option value="">全部状态</option><option v-for="item in states" :key="item" :value="item">{{ stateLabel(item) }}</option></select></label>
      <button class="btn primary">查询</button>
    </form>
    <p v-if="error" role="alert">{{ error }}</p>
    <p v-else-if="loading" role="status">正在读取订单…</p>
    <template v-else-if="rows.length">
      <div class="billing-table-wrap"><table class="billing-table">
        <thead><tr><th>订单 / 套餐</th><th>工作空间</th><th v-if="canReadUsers">下单用户</th><th>支付渠道 / 流水</th><th>金额</th><th>状态</th><th>时间（北京）</th></tr></thead>
        <tbody><tr v-for="row in rows" :key="row.id">
          <td><b>{{ orderNames[row.kind] }}<template v-if="row.plan_name"> · {{ row.plan_name }}{{ row.billing_interval === 'year' ? '（年付）' : row.billing_interval === 'month' ? '（月付）' : '' }}</template></b><small>{{ row.id }}</small></td>
          <td>{{ row.tenant_name }}<small>{{ row.tenant_id }}</small></td>
          <td v-if="canReadUsers">{{ row.buyer?.name ?? '未记录' }}<small>{{ row.buyer?.email }}</small></td>
          <td>{{ channels[row.provider] ?? row.provider }}<small>{{ row.provider_reference }}</small></td>
          <td>{{ amountLabel(row.amount_minor, row.currency, row.currency_exponent) }}<small v-if="row.refunded_minor">已退 {{ amountLabel(row.refunded_minor, row.currency, row.currency_exponent) }}</small></td>
          <td>{{ stateLabel(row.state) }}</td>
          <td>创建 {{ time(row.created_at) }}<small v-if="row.paid_at">付款 {{ time(row.paid_at) }}</small></td>
        </tr></tbody>
      </table></div>
      <div class="billing-actions"><span>共 {{ total }} 笔 · 第 {{ page + 1 }} 页</span>
        <button class="btn secondary small" :disabled="page === 0" @click="load(page - 1)">上一页</button>
        <button class="btn secondary small" :disabled="(page + 1) * size >= total" @click="load(page + 1)">下一页</button>
      </div>
    </template>
    <p v-else>{{ filters.q || filters.provider || filters.state ? '没有符合条件的订单。' : '暂无订单。' }}</p>
  </section>
</template>
