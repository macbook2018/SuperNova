<script setup lang="ts">
import { nextTick, onMounted, ref } from 'vue'
import { apiRequest } from '../lib/api'
import { amountLabel, orderNames, positiveMinor, refundableMinor, refundLabels, stateLabel,
  submitPayment, type OrderKind, type Refund } from '../lib/billing'
import PaymentReconciliation from './PaymentReconciliation.vue'

defineProps<{ canManage: boolean; canReadUsers: boolean }>()
interface OrderRecord {
  id: string; tenant_id: string; tenant_name: string | null
  buyer: { name: string; email: string } | null
  kind: OrderKind; plan_name: string | null; billing_interval: string | null
  provider: string; provider_reference: string | null; state: string
  amount_minor: number; refunded_minor: number; currency: string; currency_exponent: number
  created_at: string; paid_at: string | null
  benefit_status: string; subscription_id: string | null
  refunds: Refund[]
}
const channels: Record<string, string> = { wechat_native: '微信支付', alipay_page: '支付宝', simulator: '测试支付' }
const states = ['pending', 'paid', 'failed', 'partially_refunded', 'refunded']
const view = ref<'orders' | 'reconciliation'>('orders')
const search = ref('')
const provider = ref('')
const state = ref('')
const refundState = ref('')
const benefit = ref('')
const benefitLabels: Record<string, string> = {
  granted: '已发放权益', revoked: '权益已撤销', conflict_pending: '已收款、权益待处理',
  conflict_partial: '权益待处理 · 已部分退款', conflict_refunded: '冲突款已全额退回',
  unconfirmed: '已收款、权益记录待核实',
}
const rows = ref<OrderRecord[]>([])
const total = ref(0)
const page = ref(0)
const size = 30
const filters = ref({ q: '', provider: '', state: '', refund_state: '', benefit: '' })
type RefundAction = 'direct' | 'approve' | 'reject' | 'retry'
const labels = { direct: '发起退款', approve: '同意退款', reject: '拒绝申请', retry: '重试原路退款' }
const draft = ref<{row: OrderRecord; item?: Refund; action: RefundAction} | null>(null)
const amount = ref('')
const note = ref('')
const editor = ref<HTMLFormElement | null>(null)
const working = ref(false)
const message = ref('')
const actionError = ref('')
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
  draft.value = null
  filters.value = { q: search.value.trim(), provider: provider.value, state: state.value, refund_state: refundState.value, benefit: benefit.value }
  void load(0)
}
function openOrder(id: string) {
  view.value = 'orders'
  search.value = id
  provider.value = state.value = benefit.value = refundState.value = ''
  searchOrders()
}
async function edit(row: OrderRecord, action: RefundAction, item?: Refund) {
  draft.value = { row, action, item }
  amount.value = ((item?.amount_minor ?? refundableMinor(row)) / 10 ** row.currency_exponent).toFixed(row.currency_exponent)
  note.value = ''
  actionError.value = ''
  message.value = ''
  await nextTick()
  editor.value?.focus()
}
async function update(row: OrderRecord, action: RefundAction | 'sync', item?: Refund) {
  if (working.value) return
  working.value = true
  actionError.value = ''
  message.value = ''
  try {
    const base = `/admin/billing/orders/${row.id}/refunds`
    let result: Refund
    if (action === 'direct') {
      const minor = positiveMinor(amount.value, row.currency_exponent)
      if (minor > refundableMinor(row)) throw new Error('金额超过订单可退余额。')
      result = await submitPayment<Refund>(row.tenant_id, base, { amount_minor: minor, reason: note.value.trim() })
    } else {
      result = await apiRequest<Refund>(`${base}/${item!.id}`, { method: 'POST',
        body: JSON.stringify({action, note: action === 'sync' ? '' : note.value.trim()}) })
    }
    draft.value = null
    message.value = `${refundLabels[result.state]} · ${amountLabel(result.amount_minor, row.currency, row.currency_exponent)}${result.channel_message ? ' · ' + result.channel_message : ''}`
    await load(page.value)
  } catch (e) {
    actionError.value = e instanceof Error ? e.message : '退款操作失败'
  } finally {
    working.value = false
  }
}
const time = (date: string) => new Date(date).toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false })
onMounted(() => load(0))
</script>

<template>
  <div class="billing-tabs" aria-label="订单视图">
    <button :aria-pressed="view === 'orders'" @click="view = 'orders'">全部订单</button>
    <button :aria-pressed="view === 'reconciliation'" @click="view = 'reconciliation'">日终对账</button>
  </div>
  <PaymentReconciliation v-if="view === 'reconciliation'" :can-manage="canManage" @open-order="openOrder" />
  <section v-else class="panel billing-panel" aria-label="平台订单列表">
    <div class="panel-title"><b>订单管理</b><button class="btn secondary small" :disabled="loading || working" @click="load(page)">刷新</button></div>
    <form class="billing-form" @submit.prevent="searchOrders">
      <label>搜索订单<input v-model="search" maxlength="160" placeholder="订单号、渠道流水号或工作空间 ID"></label>
      <label>支付渠道<select v-model="provider"><option value="">全部渠道</option><option v-for="(label, code) in channels" :key="code" :value="code">{{ label }}</option></select></label>
      <label>订单状态<select v-model="state"><option value="">全部状态</option><option v-for="item in states" :key="item" :value="item">{{ stateLabel(item) }}</option></select></label>
      <label>会员权益<select v-model="benefit"><option value="">全部权益状态</option><option value="pending">已收款、权益待处理</option><option value="conflict_partial">冲突款已部分退款</option><option value="conflict_refunded">冲突款已全额退回</option><option value="granted">已发放权益</option><option value="revoked">权益已撤销</option></select></label>
      <label>退款状态<select v-model="refundState"><option value="">全部退款状态</option><option v-for="(label, code) in refundLabels" :key="code" :value="code">{{ label }}</option></select></label>
      <button class="btn primary">查询</button>
    </form>
    <form v-if="canManage && draft" ref="editor" tabindex="-1" class="billing-form refund-editor" aria-label="处理退款" @submit.prevent="update(draft.row, draft.action, draft.item)">
      <div><b>{{ labels[draft.action] }} · {{ channels[draft.row.provider] }}</b><small>订单 {{ draft.row.id }}</small></div>
      <label v-if="draft.action === 'direct'">退款金额<input v-model="amount" required inputmode="decimal"></label>
      <b v-else>{{ amountLabel(draft.item!.amount_minor, draft.row.currency, draft.row.currency_exponent) }}</b>
      <label v-if="draft.action !== 'retry'">{{ draft.action === 'reject' ? '拒绝原因' : '处理说明（选填）' }}<input v-model="note" maxlength="300" :required="draft.action === 'reject'"></label>
      <button class="btn primary" :disabled="working">{{ draft.action === 'reject' ? '确认拒绝' : '确认原路退款' }}</button>
      <button type="button" class="btn secondary" :disabled="working" @click="draft = null">取消</button>
    </form>
    <p v-if="actionError" role="alert">{{ actionError }}</p><p v-if="message" role="status">{{ message }}</p>
    <p v-if="error" role="alert">{{ error }}</p>
    <p v-else-if="loading" role="status">正在读取订单…</p>
    <template v-else-if="rows.length">
      <div class="billing-table-wrap"><table class="billing-table">
        <thead><tr><th>订单 / 套餐</th><th>工作空间</th><th v-if="canReadUsers">下单用户</th><th>支付渠道 / 流水</th><th>金额</th><th>状态</th><th>退款</th><th>时间（北京）</th></tr></thead>
        <tbody><tr v-for="row in rows" :key="row.id">
          <td><b>{{ orderNames[row.kind] }}<template v-if="row.plan_name"> · {{ row.plan_name }}{{ row.billing_interval === 'year' ? '（年付）' : row.billing_interval === 'month' ? '（月付）' : '' }}</template></b><small>{{ row.id }}</small></td>
          <td>{{ row.tenant_name }}<small>{{ row.tenant_id }}</small></td>
          <td v-if="canReadUsers">{{ row.buyer?.name ?? '未记录' }}<small>{{ row.buyer?.email }}</small></td>
          <td>{{ channels[row.provider] ?? row.provider }}<small>{{ row.provider_reference }}</small></td>
          <td>{{ amountLabel(row.amount_minor, row.currency, row.currency_exponent) }}<small v-if="row.refunded_minor">已退 {{ amountLabel(row.refunded_minor, row.currency, row.currency_exponent) }}</small></td>
          <td>{{ stateLabel(row.state) }}<small v-if="benefitLabels[row.benefit_status]"><b>{{ benefitLabels[row.benefit_status] }}</b></small><small v-if="row.subscription_id">权益周期 {{ row.subscription_id }}</small></td>
          <td>
            <div v-for="item in row.refunds" :key="item.id" class="refund-record">
              <b>{{ refundLabels[item.state] }} · {{ amountLabel(item.amount_minor, row.currency, row.currency_exponent) }}</b>
              <small>{{ item.origin === 'platform' ? '管理员发起' : '客户申请' }}<template v-if="item.created_at"> · {{ time(item.created_at) }}</template></small>
              <small v-if="item.reason">退款原因 · {{ item.reason }}</small>
              <small v-if="item.review_note && item.origin !== 'platform'">处理说明 · {{ item.review_note }}</small>
              <small v-if="item.channel_message">{{ item.channel_message }}</small>
              <div v-if="canManage" class="billing-actions">
                <template v-if="item.state === 'requested'"><button class="btn secondary small" :disabled="working" @click="edit(row, 'approve', item)">同意退款</button><button class="btn secondary small" :disabled="working" @click="edit(row, 'reject', item)">拒绝申请</button></template>
                <template v-if="item.state === 'pending'"><button class="btn secondary small" :disabled="working" @click="update(row, 'sync', item)">查询退款</button><button v-if="row.provider !== 'simulator'" class="btn secondary small" :disabled="working" @click="edit(row, 'retry', item)">重试原路退款</button></template>
              </div>
            </div>
            <button v-if="canManage && ['paid','partially_refunded'].includes(row.state) && refundableMinor(row)" class="btn secondary small" :disabled="working" @click="edit(row, 'direct')">发起退款</button>
            <span v-else-if="!row.refunds.length">—</span>
          </td>
          <td>创建 {{ time(row.created_at) }}<small v-if="row.paid_at">付款 {{ time(row.paid_at) }}</small></td>
        </tr></tbody>
      </table></div>
      <div class="billing-actions"><span>共 {{ total }} 笔 · 第 {{ page + 1 }} 页</span>
        <button class="btn secondary small" :disabled="page === 0" @click="load(page - 1)">上一页</button>
        <button class="btn secondary small" :disabled="(page + 1) * size >= total" @click="load(page + 1)">下一页</button>
      </div>
    </template>
    <p v-else>{{ filters.q || filters.provider || filters.state || filters.refund_state || filters.benefit ? '没有符合条件的订单。' : '暂无订单。' }}</p>
  </section>
</template>

<style scoped>
.refund-editor { margin: 1rem 0; padding: 1rem; background: #f4f7fc; border-radius: 8px; }
.refund-editor small, .refund-record small { display: block; }
.refund-record { min-width: 12rem; margin-bottom: .5rem; }
</style>
