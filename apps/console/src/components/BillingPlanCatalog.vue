<script setup lang="ts">
import type { BillingPlan } from '../lib/api'
import { amountLabel, resourceNames } from '../lib/billing'

defineProps<{ plans: BillingPlan[]; loading: boolean; error: string }>()
defineEmits<{ refresh: [] }>()
</script>

<template>
  <section class="panel billing-panel" aria-label="可用套餐">
    <div class="panel-title">
      <div><b>可用套餐</b><small>每个订阅周期的价格和资源额度。</small></div>
      <div class="catalog-actions">
        <button class="btn secondary small" :disabled="loading" @click="$emit('refresh')">刷新套餐</button>
        <slot />
      </div>
    </div>
    <p v-if="error" role="alert">读取套餐目录失败。{{ error }}</p>
    <p v-else-if="loading && !plans.length" role="status">正在读取套餐…</p>
    <div v-else-if="plans.length" class="kb-grid">
      <article v-for="plan in plans" :key="plan.id" class="kb-card">
        <h3>{{ plan.name }}</h3>
        <p>{{ plan.code }} · v{{ plan.revision }}</p>
        <strong>{{ amountLabel(plan.subscription_price_minor, plan.currency, plan.currency_exponent) }} / {{ plan.billing_interval === 'month' ? '月' : '年' }}</strong>
        <dl>
          <template v-for="item in plan.entitlements" :key="item.resource_code">
            <dt>{{ resourceNames[item.resource_code] ?? item.resource_code }}</dt>
            <dd>{{ item.included_units.toLocaleString('zh-CN') }}</dd>
          </template>
          <template v-if="plan.billing_interval === 'year' && plan.entitlements.some(item => item.resource_code === 'ai_points')">
            <dt>全年累计点数</dt>
            <dd>{{ ((plan.entitlements.find(item => item.resource_code === 'ai_points')?.included_units ?? 0) * 12).toLocaleString('zh-CN') }}</dd>
          </template>
        </dl>
        <small v-if="plan.entitlements.some(item => item.resource_code === 'ai_points')">按订阅月刷新，所有人格共享。输入 1 点/Token，输出 4 点/Token。超额每百万点 8 元，余额 10 元起充。</small>
      </article>
    </div>
    <div v-else class="empty"><b>暂无已发布套餐</b><small>平台发布并生效的套餐会显示在这里。</small></div>
  </section>
</template>

<style scoped>
.catalog-actions { display: flex; flex-wrap: wrap; gap: 8px; }
.kb-card dl { grid-template-columns: minmax(0, 1fr) auto; }
.kb-card dd { text-align: right; font-variant-numeric: tabular-nums; }
</style>
