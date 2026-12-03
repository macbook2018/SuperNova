<script setup lang="ts">
import { ref } from 'vue'
import { apiRequest, jsonBody, type BillingPlan } from '../lib/api'
import { positiveMinor } from '../lib/billing'

const emit = defineEmits<{ published: [plan: BillingPlan] }>()
const resources = [
  { code: 'persona_slots', label: '助手数量上限', unit: '个' },
  { code: 'ai_points', label: '每月 AI 点数', unit: '点' },
] as const

function emptyForm() {
  return {
    name: '', code: '', revision: '1', interval: 'month' as BillingPlan['billing_interval'],
    price: '', quotas: resources.map(resource => ({ ...resource, amount: '' })),
  }
}

const form = ref(emptyForm())
const busy = ref(false)
const error = ref('')
const notice = ref('')
const zeroPrice = /^0+(?:\.0{1,2})?$/

function wholeNumber(text: string, label: string, minimum = 0, maximum = Number.MAX_SAFE_INTEGER) {
  const value = Number(text)
  if (!/^\d+$/.test(text) || !Number.isSafeInteger(value) || value < minimum || value > maximum) {
    throw new Error(`${label}须为 ${minimum} 至 ${maximum} 之间的整数。`)
  }
  return value
}

async function publish() {
  if (busy.value) return
  error.value = ''
  notice.value = ''
  busy.value = true
  try {
    const { name, code, revision, interval, price, quotas } = form.value
    if (!name.trim()) throw new Error('请填写套餐名称。')
    if (code.length < 2 || code.length > 48 || !/^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(code)) {
      throw new Error('套餐编码须为 2 至 48 位小写字母或数字，可用单个连字符分隔。')
    }
    const version = wholeNumber(revision, '版本号', 1, 2147483647)
    if (!price.trim()) throw new Error('请填写每期价格，免费套餐请填写 0。')
    const amount = zeroPrice.test(price.trim()) ? 0 : positiveMinor(price, 2)
    const entitlements = quotas.map(resource => {
      const units = wholeNumber(resource.amount, resource.label)
      return {
        resource_code: resource.code, unit: resource.unit, included_units: units,
        hard_limit_units: resource.code === 'ai_points' ? null : units,
        overage_rate_minor_per_unit: resource.code === 'ai_points' ? '0.0008' : '0',
        overage_behavior: resource.code === 'ai_points' ? 'prepaid' : 'block',
      }
    })
    const published = await apiRequest<BillingPlan>('/admin/billing/plans', jsonBody({
      name: name.trim(), code, revision: version, billing_interval: interval, currency: 'CNY',
      subscription_price_minor: amount, status: 'active', entitlements,
    }))
    notice.value = `已发布「${published.name}」版本 ${published.revision}。`
    form.value = emptyForm()
    emit('published', published)
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : '套餐发布失败，请重试。'
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <section class="panel billing-panel" aria-labelledby="publish-plan-title">
    <div class="panel-title"><div>
      <b id="publish-plan-title">发布套餐版本</b>
      <small>发布后立即生效。同一套餐编码的多个版本可以同时在售。</small>
    </div></div>
    <form class="billing-form publisher-form" @submit.prevent="publish">
      <fieldset :disabled="busy" class="publisher-fields">
        <legend>套餐信息</legend>
        <div class="publisher-grid">
          <label>套餐名称<input v-model.trim="form.name" name="name" maxlength="100" required></label>
          <label>套餐编码<input v-model.trim="form.code" name="code" maxlength="48" autocapitalize="none" spellcheck="false" required></label>
          <label>版本号<input v-model.trim="form.revision" name="revision" inputmode="numeric" required></label>
          <label>计费周期<select v-model="form.interval" name="billing_interval"><option value="month">按月</option><option value="year">按年</option></select></label>
          <label>每期价格（人民币元）<input v-model.trim="form.price" name="price" inputmode="decimal" required></label>
        </div>
        <p v-if="zeroPrice.test(form.price)" class="publisher-hint" role="status">免费套餐需由平台管理员分配，租户无法通过付费订单开通。</p>
      </fieldset>
      <fieldset :disabled="busy" class="publisher-fields">
        <legend>每期资源额度</legend>
        <p class="publisher-hint">所有助手共享每月点数。年付分 12 个订阅月发放，每月刷新。平台模型每个输入 Token 扣 1 点，输出扣 4 点；授权后超额每百万点 8 元。</p>
        <div class="publisher-grid">
          <label v-for="resource in form.quotas" :key="resource.code">{{ resource.label }}
            <input v-model.trim="resource.amount" :name="resource.code" inputmode="numeric" required>
          </label>
        </div>
      </fieldset>
      <p v-if="error" class="billing-feedback" role="alert">{{ error }}</p>
      <p v-if="notice" class="billing-feedback" role="status">{{ notice }}</p>
      <button type="submit" class="btn primary" :disabled="busy">{{ busy ? '正在发布…' : '发布套餐' }}</button>
    </form>
  </section>
</template>

<style scoped>
.publisher-form { display: grid; gap: 16px; margin-bottom: 0; }
.publisher-fields { min-width: 0; margin: 0; padding: 0; border: 0; }
.publisher-fields legend { margin-bottom: 8px; padding: 0; font-size: 13px; font-weight: 600; }
.publisher-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 170px), 1fr)); gap: 12px; }
.publisher-grid label, .publisher-grid input, .publisher-grid select { min-width: 0; width: 100%; }
.publisher-hint { margin: 0 0 10px; font-size: 12px; line-height: 1.6; color: #617087; }
.publisher-grid + .publisher-hint { margin: 8px 0 0; }
.publisher-form .billing-feedback { margin: 0; }
.publisher-form button { justify-self: start; }
</style>
