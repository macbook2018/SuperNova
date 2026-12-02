<script setup lang="ts">
import type { BillingPlan } from '../lib/api'
import { resourceNames } from '../lib/billing'

defineProps<{ plans: BillingPlan[]; loading: boolean; error: string; canBuy?: boolean }>()
defineEmits<{ refresh: []; select: [plan: BillingPlan] }>()

function price(plan: BillingPlan) {
  return (plan.subscription_price_minor / 10 ** plan.currency_exponent)
    .toLocaleString('zh-CN', { maximumFractionDigits: plan.currency_exponent })
}
</script>

<template>
  <section class="panel billing-panel plan-catalog" aria-label="可用套餐">
    <div class="panel-title">
      <div><b>可用套餐</b></div>
      <div class="catalog-actions">
        <button class="btn secondary small" :disabled="loading" @click="$emit('refresh')">刷新套餐</button>
        <slot />
      </div>
    </div>
    <p v-if="error" role="alert">读取套餐目录失败。{{ error }}</p>
    <p v-else-if="loading && !plans.length" role="status">正在读取套餐…</p>
    <template v-else-if="plans.length">
      <div class="plan-grid">
        <article v-for="plan in plans" :key="plan.id" class="plan-card" :class="{ annual: plan.billing_interval === 'year' }">
          <header><h3>{{ plan.name }}</h3><span>{{ plan.billing_interval === 'month' ? '月付' : '年付' }}</span></header>
          <div class="price"><strong>{{ plan.currency === 'CNY' ? '¥' : plan.currency }}{{ price(plan) }}</strong> / {{ plan.billing_interval === 'month' ? '月' : '年' }}</div>
          <small class="version">{{ plan.code }} · v{{ plan.revision }}</small>
          <dl>
            <template v-for="item in plan.entitlements" :key="item.resource_code">
              <dt>{{ resourceNames[item.resource_code] ?? item.resource_code }}</dt>
              <dd>{{ item.included_units.toLocaleString('zh-CN') }}</dd>
            </template>
            <template v-if="plan.billing_interval === 'year' && plan.entitlements.some(item => item.resource_code === 'ai_points')">
              <dt>全年累计点数</dt><dd>{{ ((plan.entitlements.find(item => item.resource_code === 'ai_points')?.included_units ?? 0) * 12).toLocaleString('zh-CN') }}</dd>
            </template>
          </dl>
          <button class="btn primary buy" :disabled="!canBuy || plan.subscription_price_minor < 1" @click="$emit('select', plan)">{{ canBuy ? '选择套餐并支付' : '请管理员购买' }}</button>
        </article>
      </div>
      <p v-if="plans.some(plan => plan.entitlements.some(item => item.resource_code === 'ai_points'))" class="points-note">所有人格共享每月点数。每个输入 Token 扣 1 点，输出扣 4 点。授权后超额每百万点 8 元，余额 10 元起充。</p>
    </template>
    <div v-else class="empty"><b>暂无已发布套餐</b><small>平台发布并生效的套餐会显示在这里。</small></div>
  </section>
</template>

<style scoped>
.plan-catalog { container-type: inline-size; }
.catalog-actions, .plan-card header { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.plan-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 16px; }
.plan-card { min-width: 0; display: flex; flex-direction: column; padding: clamp(15px, 1.7vw, 26px); border: 1px solid #dce3ee; border-radius: 14px; background: #fff; color: #182940; }
.plan-card.annual { background: linear-gradient(145deg, #eff5ff, #fff 70%); border-color: #c6d8f1; }
.plan-card header { justify-content: space-between; }
.plan-card h3 { font-size: 18px; margin: 0; }
.plan-card header span, .version, .points-note { font-size: 12px; color: #546884; }
.price { margin: 18px 0 4px; color: #4e6077; }
.price strong { font-variant-numeric: tabular-nums; font-size: clamp(24px, 2.2vw, 34px); color: #142740; }
.version { overflow-wrap: anywhere; }
.plan-card dl { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 10px 6px; border-top: 1px solid #dce3ee; padding-top: 16px; margin: 16px 0 22px; font-size: 13px; }
.plan-card dd { margin: 0; text-align: right; font-weight: 600; font-variant-numeric: tabular-nums; }
.buy { margin-top: auto; justify-content: center; width: 100%; }
.points-note { margin: 14px 0 0; line-height: 1.6; }
@container (max-width: 960px) { .plan-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
@container (max-width: 400px) { .plan-grid { gap: 8px; } .plan-card { padding: 10px; } .plan-card dl { grid-template-columns: 1fr; gap: 2px; } .plan-card dd { text-align: left; margin-bottom: 6px; } .plan-card .buy { white-space: normal; padding-inline: 4px; } }
</style>
