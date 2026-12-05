<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref } from 'vue'
import { apiRequest, type BillingEntitlements, type BillingPlan, type Tenant } from '../lib/api'
import { amountLabel, currencyDigits, orderNames, positiveMinor, refundableMinor, refundLabels, resourceNames, stateLabel, submitPayment,
  type OrderKind, type PaymentOrder, type PaymentPolicy, type Statement } from '../lib/billing'

const props = defineProps<{ tenant: Tenant; initialPlan?: BillingPlan | null; plans: BillingPlan[]; entitlements: BillingEntitlements | null }>()
const emit = defineEmits<{ changed: []; selected: [] }>()
const owner = computed(() => ['owner', 'admin'].includes(props.tenant.role))
const kind = ref<OrderKind>('topup')
const planId = ref('')
const topup = ref('')
const busy = ref(false)
const error = ref('')
const notice = ref('')
const statement = ref<Statement | null>(null)
const policy = ref<PaymentPolicy | null>(null)
const digits = computed(() => policy.value?.currency_exponent ?? currencyDigits(policy.value?.currency ?? 'CNY'))
const entryNames: Record<string, string> = {
  payment: '收款', refund: '退款', overage: '超额扣费', wallet: '余额', subscription: '订阅',
}
const enabled = ref(false)
const budget = ref('')
const resources = ref<string[]>([])
const offset = ref(0)
const limit = 20
const alipayLink = ref('')
const channel = ref<'wechat_native' | 'alipay_page'>('wechat_native')
const checkout = ref<{order_id: string; amount_minor: number; qr_image: string} | null>(null)
let timer: ReturnType<typeof setTimeout> | undefined
let disposed = false

function stopCheckout() {
  if (timer) clearTimeout(timer)
  checkout.value = null
  alipayLink.value = ''
}

async function watchPayment(id: string) {
  if (disposed || checkout.value?.order_id !== id) return
  try {
    const order = await apiRequest<PaymentOrder>(`/billing/orders/${id}`)
    if (disposed || checkout.value?.order_id !== id) return
    if (order.state !== 'pending') {
      stopCheckout()
      notice.value = `订单状态 · ${stateLabel(order.state)}`
      await load(0)
      emit('changed')
      return
    }
  } catch { /* The order stays resumable after a network interruption. */ }
  if (!disposed && checkout.value?.order_id === id) {
    timer = setTimeout(() => watchPayment(id), 4000)
  }
}

async function openCheckout(id: string) {
  stopCheckout()
  const qr = await apiRequest<NonNullable<typeof checkout.value>>(
    `/billing/orders/${id}/wechat-native`, { method: 'POST' },
  )
  if (disposed) return
  checkout.value = qr
  timer = setTimeout(() => watchPayment(id), 4000)
}

onUnmounted(() => { disposed = true; stopCheckout() })
const selectedOrderId = ref('')
const action = ref<'refund' | 'invoice' | null>(null)
const refund = ref('')
const refundReason = ref('')
const actionForm = ref<HTMLFormElement | null>(null)
const invoiceTitle = ref('')
const taxId = ref('')
const confirmCancel = ref(false)
const current = computed(() => props.entitlements?.subscription)
const last = computed(() => policy.value?.last_subscription_term)
const choices = computed<OrderKind[]>(() => {
  if (!last.value || (last.value.status === 'trialing' && current.value?.plan_code === 'admin-trial-day')) return ['topup', 'purchase']
  return ['wechat_paid', 'alipay_paid', 'sandbox', 'granted'].includes(last.value.status) ? ['topup', 'renew', 'upgrade', 'downgrade'] : ['topup']
})
const eligiblePlans = computed(() => {
  const previous = props.plans.find(plan => plan.id === last.value?.plan_id)
  return props.plans.filter(plan => {
    if (plan.currency !== policy.value?.currency || plan.subscription_price_minor < 1) return false
    if (kind.value === 'renew') return plan.id === last.value?.plan_id
    if (kind.value === 'purchase' || !previous) return true
    const monthlyPrice = (item: BillingPlan) => item.subscription_price_minor /
      (10 ** item.currency_exponent * (item.billing_interval === 'year' ? 12 : 1))
    return kind.value === 'upgrade' ? monthlyPrice(plan) > monthlyPrice(previous) : monthlyPrice(plan) < monthlyPrice(previous)
  })
})
const selectedOrder = computed(() => statement.value?.orders.find(row => row.id === selectedOrderId.value))
const eligibleResources = computed(() => {
  const current = props.plans.find(plan => plan.id === props.entitlements?.subscription?.plan_id)
  const codes = (current?.entitlements ?? props.entitlements?.resources ?? [])
    .filter(row => row.overage_behavior === 'prepaid' && Object.prototype.hasOwnProperty.call(resourceNames, row.resource_code)).map(row => row.resource_code) ?? []
  return [...new Set([...codes, ...(policy.value?.overage_resource_codes ?? [])])]
})
const nextAvailable = computed(() => statement.value &&
  Math.max(statement.value.orders.length, statement.value.ledger.length) === limit)

async function load(page = offset.value) {
  const [bill, details] = await Promise.all([
    apiRequest<Statement>(`/billing/statement?offset=${page}&limit=${limit}`),
    apiRequest<PaymentPolicy>('/billing/policy'),
  ])
  statement.value = bill
  policy.value = details
  if (!choices.value.includes(kind.value)) { kind.value = 'topup'; planId.value = '' }
  enabled.value = details.overage_enabled
  resources.value = [...details.overage_resource_codes]
  budget.value = (details.overage_budget_minor / 10 ** digits.value).toFixed(digits.value)
  if (!details.wechat_native_enabled && details.alipay_page_enabled) channel.value = 'alipay_page'
  offset.value = page
}

async function perform(callback: () => Promise<void>) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  notice.value = ''
  try {
    await callback()
  } catch (e) {
    error.value = e instanceof Error ? e.message : '操作失败，请重试。'
  } finally {
    busy.value = false
  }
}
function refresh(page = offset.value) {
  return perform(async () => { await load(page); emit('changed') })
}

async function showPayment(order: PaymentOrder) {
  if (order.provider === 'wechat_native') await openCheckout(order.id)
  if (order.provider === 'alipay_page') {
    stopCheckout()
    const result = await apiRequest<{checkout_url: string}>(`/billing/orders/${order.id}/alipay-page`, { method: 'POST' })
    if (disposed) return
    const target = new URL(result.checkout_url)
    if (target.origin !== 'https://openapi.alipay.com' || target.pathname !== '/gateway.do') throw new Error('支付宝收银台地址无效')
    alipayLink.value = target.href
    checkout.value = { order_id: order.id, amount_minor: order.amount_minor, qr_image: '' }
    timer = setTimeout(() => watchPayment(order.id), 4000)
  }
}

async function createOrder() {
  if (!policy.value) return
  const payload = kind.value === 'topup'
    ? { kind: kind.value, amount_minor: positiveMinor(topup.value, digits.value) }
    : { kind: kind.value, plan_id: planId.value }
  const body = policy.value.simulator_enabled ? payload : { ...payload, channel: channel.value }
  stopCheckout()
  const order = await submitPayment<PaymentOrder>(props.tenant.id, '/billing/orders', body)
  notice.value = `订单已创建 · ${order.id}`
  topup.value = ''
  await load(0)
  await showPayment(order)
}
async function queryOrder(id: string) {
  const order = await apiRequest<PaymentOrder & {query_status?: string}>(`/billing/orders/${id}/query`, { method: 'POST' })
  const labels: Record<string,string> = {waiting:'等待付款', not_found:'渠道尚无这笔交易，请稍后重试',
    closed:'支付宝交易已关闭', closed_review:'支付宝交易已关闭且有付款记录，请核对账单'}
  notice.value = `查单结果 · ${labels[order.query_status ?? ''] ?? (order.state === 'pending' ? '等待付款' : stateLabel(order.state))}`
  await load()
  emit('changed')
}
async function startAction(id: string, type: 'refund' | 'invoice') {
  selectedOrderId.value = id
  action.value = type
  const order = selectedOrder.value
  refund.value = order ? (refundableMinor(order) / 10 ** order.currency_exponent).toFixed(order.currency_exponent) : ''
  refundReason.value = ''
  error.value = ''
  notice.value = ''
  invoiceTitle.value = ''
  taxId.value = ''
  await nextTick()
  actionForm.value?.querySelector('input')?.focus()
}
async function submitAction() {
  const order = selectedOrder.value
  if (!order) return
  if (action.value === 'refund') {
    const minor = positiveMinor(refund.value, order.currency_exponent)
    if (minor > refundableMinor(order)) throw new Error('金额超过订单可退余额。')
    await submitPayment(props.tenant.id, `/billing/orders/${order.id}/refunds`, {
      amount_minor: minor, reason: refundReason.value.trim(),
    })
    notice.value = '退款申请已提交，等待管理员审核。'
  } else if (action.value === 'invoice') {
    await apiRequest('/billing/invoices', { method: 'POST', body: JSON.stringify({
      order_id: order.id, title: invoiceTitle.value.trim(), tax_id: taxId.value.trim() || null,
    }) })
    notice.value = '开票申请已提交。'
  }
  action.value = null
  await load()
  emit('changed')
}

async function savePolicy() {
  if (!policy.value) return
  if (enabled.value && !resources.value.length) throw new Error('请选择允许超额计费的资源。')
  const payload = {
    overage_enabled: enabled.value,
    overage_budget_minor: enabled.value ? positiveMinor(budget.value, digits.value) : 0,
    overage_resource_codes: enabled.value ? resources.value : [],
  }
  await apiRequest('/billing/policy', { method: 'PUT', body: JSON.stringify(payload) })
  notice.value = '超额授权已更新。'
  await load()
}
async function cancelSubscription() {
  await apiRequest('/billing/subscription/cancel', { method: 'POST' })
  confirmCancel.value = false
  notice.value = '已设置在最后一个已付周期结束时取消订阅。'
  await load()
  emit('changed')
}
onMounted(() => perform(async () => {
  await load()
  const plan = props.initialPlan
  if (!plan) return
  emit('selected')
  for (const type of choices.value.filter(type => type !== 'topup')) {
    kind.value = type
    if (eligiblePlans.value.some(candidate => candidate.id === plan.id)) {
      planId.value = plan.id
      return
    }
  }
  kind.value = 'topup'
  throw new Error('当前订阅无法直接购买此套餐，请查看已有订阅的有效期。')
}))
</script>

<template>
  <p v-if="error && !action" class="billing-feedback" role="alert">{{ error }}</p>
  <p v-if="notice" class="billing-feedback" role="status">{{ notice }}</p>
  <section class="panel billing-panel">
    <div class="panel-title"><div><b>账户余额与订阅</b></div><button class="btn secondary small" :disabled="busy" @click="refresh()">刷新</button></div>
    <div class="usage-mini-grid">
      <div><small>{{ policy?.simulator_enabled ? '测试余额' : '账户余额' }}</small><b>{{ policy ? amountLabel(policy.balance_minor, policy.currency, digits) : '—' }}</b></div>
      <div><small>退款处理中</small><b>{{ policy ? amountLabel(policy.pending_refunds_minor, policy.currency, digits) : '—' }}</b></div>
      <div><small>当前套餐</small><b>{{ current?.plan_name ?? '未订阅' }}</b></div>
      <div v-if="last"><small>{{ last.cancel_at_period_end ? '计划取消日期' : '已付至' }}</small><b>{{ new Date(last.current_period_end).toLocaleDateString() }}</b></div>
    </div>
    <p v-if="policy && !policy.simulator_enabled && !policy.wechat_native_enabled && !policy.alipay_page_enabled">当前工作空间尚无可用收款渠道。</p>
    <div v-if="owner && policy?.simulator_enabled && last?.status === 'sandbox' && !last.cancel_at_period_end" class="billing-actions">
      <button v-if="!confirmCancel" class="btn secondary small" :disabled="busy" @click="confirmCancel = true">到期取消订阅</button>
      <template v-else><span>最后一个已付周期结束后停止订阅？</span><button class="btn secondary small" :disabled="busy" @click="confirmCancel = false">保留订阅</button><button class="btn primary small" :disabled="busy" @click="perform(cancelSubscription)">确认到期取消</button></template>
    </div>
  </section>
  <section v-if="owner && (policy?.simulator_enabled || policy?.wechat_native_enabled || policy?.alipay_page_enabled)" class="panel billing-panel">
    <div class="panel-title"><div><b>{{ !policy?.simulator_enabled ? '确认支付' : '创建测试订单' }}</b><small>{{ !policy?.simulator_enabled ? '核对套餐和收款方式后付款。' : '测试资金由支付模拟器确认。' }}</small></div></div>
    <p v-if="['renew', 'upgrade', 'downgrade'].includes(kind)">此订单预付下一完整周期，当前已付权益持续到期。</p>
    <form class="billing-form" @submit.prevent="perform(createOrder)">
      <label>交易类型<select v-model="kind" @change="planId = ''"><option v-for="type in choices" :key="type" :value="type">{{ orderNames[type] }}</option></select></label>
      <label v-if="kind === 'topup'">充值金额（{{ policy?.currency ?? '—' }}）<input
        :value="topup" @input="topup = ($event.target as HTMLInputElement).value"
        required type="number" :min="policy?.currency === 'CNY' ? 10 : undefined" :step="10 ** -digits" :placeholder="policy?.currency === 'CNY' ? '10 元起充' : ''"></label>
      <label v-else>套餐版本<select v-model="planId" required><option value="" disabled>请选择套餐</option><option v-for="plan in eligiblePlans" :key="plan.id" :value="plan.id">{{plan.name}} v{{plan.revision}} · {{amountLabel(plan.subscription_price_minor, plan.currency, plan.currency_exponent)}} / {{plan.billing_interval === 'month' ? '月' : '年'}}</option></select></label>
      <label v-if="!policy?.simulator_enabled">支付方式<select v-model="channel" :disabled="busy" @change="stopCheckout">
        <option v-if="policy?.wechat_native_enabled" value="wechat_native">微信支付</option>
        <option :disabled="!policy?.alipay_page_enabled" value="alipay_page">{{ policy?.alipay_page_enabled ? '支付宝' : '支付宝（暂未开放）' }}</option>
      </select></label>
      <button class="btn primary" :disabled="busy || !policy || !entitlements || (kind !== 'topup' && !planId)">{{ policy?.simulator_enabled ? '创建订单' : channel === 'alipay_page' ? '支付宝支付' : '微信扫码支付' }}</button>
    </form>
  </section>
  <section v-if="checkout" class="panel billing-panel" :aria-label="alipayLink ? '支付宝收银台' : '微信支付二维码'">
    <div class="panel-title"><b>{{ alipayLink ? '支付宝支付' : '微信扫码支付' }} {{ amountLabel(checkout.amount_minor, 'CNY', 2) }}</b>
      <button class="btn secondary small" @click="stopCheckout">关闭</button>
    </div>
    <a v-if="alipayLink" class="btn primary" :href="alipayLink" target="_blank" rel="noopener noreferrer">打开支付宝收银台</a>
    <img v-else :src="checkout.qr_image" width="196" height="196" alt="微信支付订单二维码">
    <p>等待支付平台确认付款 · {{ checkout.order_id }}</p>
  </section>
  <section class="panel billing-panel">
    <div class="panel-title"><div><b>订单与发票</b><small>展开订单号可查看原交易和退款凭证。</small></div></div>
    <div v-if="statement?.orders.length" class="billing-table-wrap"><table class="billing-table">
      <thead><tr><th>订单</th><th>订单金额</th><th>状态</th><th>操作</th></tr></thead>
      <tbody><tr v-for="row in statement.orders" :key="row.id">
        <td>{{ orderNames[row.kind] }}
          <details><summary>{{ row.id }}</summary><dl>
            <template v-if="row.provider_reference"><dt>渠道流水号</dt><dd>{{ row.provider_reference }}</dd></template>
            <template v-if="row.starts_at"><dt>权益生效时间</dt><dd>{{ new Date(row.starts_at).toLocaleString() }}</dd></template>
            <template v-if="row.paid_at"><dt>付款时间</dt><dd>{{ new Date(row.paid_at).toLocaleString() }}</dd></template>
            <template v-if="row.payment_tx_id"><dt>原交易</dt><dd>{{ row.payment_tx_id }}</dd></template>
            <template v-if="row.period_end"><dt>权益到期时间</dt><dd>{{ new Date(row.period_end).toLocaleString() }}</dd></template>
            <template v-if="row.price_revision"><dt>价格版本</dt><dd>v{{ row.price_revision }}</dd></template>
            <template v-if="row.subscription_id"><dt>订阅</dt><dd>{{ row.subscription_id }}</dd></template>
            <template v-for="item in row.refunds" :key="item.id">
              <dt>{{ item.origin === 'platform' ? '管理员发起退款' : '退款申请' }}</dt>
              <dd>{{ item.id }} · {{ refundLabels[item.state] }} · {{ amountLabel(item.amount_minor, row.currency, row.currency_exponent) }}
                <small v-if="item.reason">退款原因 · {{ item.reason }}</small>
                <small v-if="item.review_note && item.origin !== 'platform'">处理说明 · {{ item.review_note }}</small>
                <small v-if="item.provider_reference">渠道流水 {{ item.provider_reference }}</small>
                <small v-if="item.refund_tx_id">冲正交易 {{ item.refund_tx_id }}</small>
              </dd>
            </template>
            <template v-if="row.invoice"><dt>发票</dt><dd>{{ row.invoice.title }} · {{ stateLabel(row.invoice.status) }}<small>{{ row.invoice.id }}</small><small>申请时 {{ amountLabel(row.invoice.amount_minor, row.currency, row.currency_exponent) }} · 当前净额 {{ amountLabel(row.invoice.current_net_minor, row.currency, row.currency_exponent) }}</small></dd></template>
          </dl></details>
        </td>
        <td>{{ amountLabel(row.amount_minor, row.currency, row.currency_exponent) }}<small v-if="row.refunded_minor">已退 {{ amountLabel(row.refunded_minor, row.currency, row.currency_exponent) }}</small></td>
        <td>{{ stateLabel(row.state) }}<small v-for="item in row.refunds" :key="item.id">退款 · {{ refundLabels[item.state] }} · {{ amountLabel(item.amount_minor, row.currency, row.currency_exponent) }}<span v-if="item.state === 'rejected'"> · {{ item.review_note }}</span></small><small v-if="row.benefit_status === 'conflict' && row.state !== 'refunded'">已付款，权益周期冲突，可申请退款。</small></td>
        <td><div v-if="owner" class="billing-actions">
          <button v-if="row.provider === 'wechat_native' && row.state === 'pending' && policy?.wechat_native_enabled" class="btn secondary small" :disabled="busy" @click="perform(() => openCheckout(row.id))">继续微信支付</button>
          <button v-if="row.provider === 'alipay_page' && row.state === 'pending' && policy?.alipay_page_enabled" class="btn secondary small" :disabled="busy" @click="perform(() => showPayment(row))">继续支付宝支付</button>
          <button v-if="row.provider === 'alipay_page' && !['pending','failed'].includes(row.state)" class="btn secondary small" :disabled="busy" @click="refresh()">刷新状态</button>
          <button v-else class="btn secondary small" :disabled="busy || !(policy?.simulator_enabled || policy?.wechat_native_enabled || policy?.alipay_page_enabled)" @click="perform(() => queryOrder(row.id))">查询支付结果</button>
          <template v-if="['paid','partially_refunded'].includes(row.state)">
            <button v-if="refundableMinor(row) > 0" class="btn secondary small" :disabled="busy" @click="startAction(row.id, 'refund')">申请退款</button>
            <button v-if="!row.invoice" class="btn secondary small" :disabled="busy" @click="startAction(row.id, 'invoice')">申请开票</button>
          </template></div><span v-else>—</span></td>
      </tr></tbody>
    </table></div>
    <p v-else-if="statement">暂无订单。</p>
    <form v-if="action && selectedOrder" ref="actionForm" class="billing-form" @submit.prevent="perform(submitAction)">
      <p v-if="error" role="alert">{{ error }}</p>
      <label v-if="action === 'refund'">退款金额 · {{ selectedOrder.currency }}<input v-model="refund" inputmode="decimal" required :placeholder="'最多 ' + amountLabel(refundableMinor(selectedOrder), selectedOrder.currency, selectedOrder.currency_exponent)"></label>
      <label v-if="action === 'refund'">退款原因（选填）<input v-model="refundReason" maxlength="300"></label>
      <template v-else><label>发票抬头<input v-model="invoiceTitle" maxlength="160" required></label><label>税号（选填）<input v-model="taxId" maxlength="64"></label></template>
      <button class="btn primary" :disabled="busy">{{ action === 'refund' ? '提交退款' : '提交开票' }} · {{ selectedOrder.id.slice(0, 8) }}</button>
      <button type="button" class="btn secondary" @click="action = null">取消</button>
    </form>
  </section>
  <section class="panel billing-panel">
    <div class="panel-title"><div><b>{{ policy?.simulator_enabled ? '测试账本分录' : '账本分录' }}</b></div></div>
    <div v-if="statement?.ledger.length" class="billing-table-wrap"><table class="billing-table"><thead><tr><th>时间</th><th>交易 / 关联记录</th><th>科目与金额</th></tr></thead>
      <tbody><tr v-for="item in statement.ledger" :key="item.id"><td>{{ new Date(item.created_at).toLocaleString() }}</td><td>{{ entryNames[item.kind] ?? item.kind }}<small>{{ item.id }}</small><small v-if="item.reference_id">关联 {{ item.reference_id }}</small><details v-if="item.details && Object.keys(item.details).length"><summary>凭证明细</summary><pre>{{ JSON.stringify(item.details, null, 2) }}</pre></details></td>
      <td><small v-for="(entry, index) in item.postings" :key="index">{{ entryNames[entry.account_kind] ?? entry.account_kind }} · {{ amountLabel(entry.amount_minor, item.currency, item.currency_exponent) }}</small></td></tr></tbody>
    </table></div>
    <p v-else-if="statement">暂无交易分录。</p>
    <div v-if="offset || nextAvailable" class="billing-actions"><button class="btn secondary small" :disabled="busy || !offset" @click="refresh(offset - limit)">上一页</button><span>订单与账本 · 第 {{ 1 + offset / limit }} 页</span><button class="btn secondary small" :disabled="busy || !nextAvailable" @click="refresh(offset + limit)">下一页</button></div>
  </section>
  <section v-if="policy" class="panel billing-panel">
    <div class="panel-title"><div><b>超额消费授权</b><small>{{ policy.overage_collection_available ? '仅从账户余额支付已授权资源的超额用量。' : '当前环境已暂停超额扣费。' }}</small></div></div>
    <p>{{ policy.overage_enabled ? '已授权' : '未授权' }} · 周期上限 {{ amountLabel(policy.overage_budget_minor, policy.currency, digits) }}<span v-if="policy.overage_effective_at"> · 生效于 {{ new Date(policy.overage_effective_at).toLocaleString() }}</span></p>
    <form v-if="owner" class="billing-form" @submit.prevent="perform(savePolicy)">
      <label class="billing-check"><input v-model="enabled" type="checkbox" :disabled="!policy.overage_collection_available && !policy.overage_enabled">允许超额扣费</label>
      <template v-if="enabled"><label>本周期消费上限（{{ policy.currency }}）<input v-model="budget" required inputmode="decimal"></label>
        <label v-for="resource in eligibleResources" :key="resource" class="billing-check"><input v-model="resources" type="checkbox" :value="resource">{{ resourceNames[resource] ?? resource }}</label>
        <span v-if="!eligibleResources.length">当前套餐没有可授权的超额资源。</span></template>
      <button class="btn secondary" :disabled="busy">保存授权</button>
    </form>
  </section>
</template>
