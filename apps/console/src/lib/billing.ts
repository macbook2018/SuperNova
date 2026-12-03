import { apiRequest } from './api'

export type OrderKind = 'purchase' | 'renew' | 'upgrade' | 'downgrade' | 'topup'
export const orderNames: Record<OrderKind, string> = {
  purchase: '购买套餐', renew: '续费', upgrade: '升级', downgrade: '降级', topup: '余额充值',
}

export const resourceNames: Record<string, string> = {
  trial_tokens: '试用 Token', ai_points: '每月 AI 点数', persona_slots: '助手数量上限',
  api_requests: 'API 请求', platform_model_requests: '平台模型请求',
  platform_input_tokens: '平台输入 Token', platform_output_tokens: '平台输出 Token',
}

export function stateLabel(state: string) {
  const labels: Record<string, string> = {
    pending: '待确认', failed: '失败', paid: '已付款', partially_refunded: '部分退款',
    refunded: '已退款', requested: '已申请', reconciled: '已对平', matched: '已对平',
    completed: '已对平', needs_review: '待核对', refund_review: '退款后待复核',
  }
  return labels[state] ?? state
}

export function currencyDigits(currency: string) {
  return new Intl.NumberFormat('zh-CN', { style: 'currency', currency }).resolvedOptions().maximumFractionDigits ?? 2
}

export function amountLabel(minor: number, currency: string, digits = currencyDigits(currency)) {
  return currency + ' ' + (minor / 10 ** digits).toFixed(digits)
}

export function positiveMinor(text: string, digits: number) {
  const [whole, fraction = ''] = text.trim().split('.')
  if (!/^\d+(\.\d+)?$/.test(text.trim()) || fraction.length > digits) {
    throw new Error(`请输入正数，最多保留 ${digits} 位小数。`)
  }
  const minor = Number(whole + fraction.padEnd(digits, '0'))
  if (!Number.isSafeInteger(minor) || minor < 1) throw new Error('金额必须大于零且在允许范围内。')
  return minor
}

// Retain the request key through a lost response or reload in the same tab.
export async function submitPayment<T>(tenantId: string, path: string, payload: unknown) {
  const storageKey = JSON.stringify(['billing-payment', tenantId, path, payload])
  const key = sessionStorage.getItem(storageKey) ?? crypto.randomUUID()
  sessionStorage.setItem(storageKey, key)
  const result = await apiRequest<T>(path, {
    method: 'POST', headers: { 'Idempotency-Key': key }, body: JSON.stringify(payload),
  })
  sessionStorage.removeItem(storageKey)
  return result
}

export interface PaymentOrder {
  provider?: string
  id: string
  kind: OrderKind
  state: string
  plan_id: string | null
  currency: string
  currency_exponent: number
  amount_minor: number
  refunded_minor: number
  paid_at: string | null
  payment_tx_id: string | null
  subscription_id: string | null
  benefit_status: string | null
  starts_at: string | null
  period_end: string | null
  price_revision: number | null
  provider_reference: string | null
}
export interface Refund {
  id: string
  origin: 'customer' | 'platform'
  state: string
  amount_minor: number
  provider_reference: string | null
  refund_tx_id: string | null
  reason: string | null
  review_note: string | null
  channel_message: string | null
  created_at: string
  reviewed_at: string | null
}

export const refundLabels: Record<string, string> = {
  requested: '待审核', rejected: '已拒绝', pending: '退款处理中', failed: '退款失败', refunded: '已退款',
}

export function refundableMinor(order: {amount_minor: number; refunded_minor: number; refunds: Refund[]}) {
  const reserved = order.refunds.reduce((sum, refund) =>
    sum + (['requested', 'pending'].includes(refund.state) ? refund.amount_minor : 0), 0)
  return Math.max(0, order.amount_minor - order.refunded_minor - reserved)
}
export interface Invoice {
  id: string
  title: string
  current_net_minor: number
  amount_minor: number
  status: string
}
export interface Statement {
  orders: Array<PaymentOrder & {refunds: Refund[]; invoice: Invoice | null}>
  ledger: Array<{
    id: string; kind: string; reference_id: string | null; currency: string; currency_exponent: number; created_at: string
    details: Record<string, unknown>
    postings: Array<{account_kind: string; amount_minor: number}>
  }>
}
export interface PaymentPolicy {
  currency_exponent?: number
  alipay_page_enabled: boolean
  wechat_native_enabled: boolean
  simulator_enabled: boolean
  last_subscription_term: { id: string; plan_id: string; status: string; current_period_end: string; cancel_at_period_end: boolean } | null
  currency: string
  balance_minor: number
  pending_refunds_minor: number
  overage_enabled: boolean
  overage_budget_minor: number
  overage_resource_codes: string[]
  overage_effective_at: string | null
  overage_collection_available: boolean
}
