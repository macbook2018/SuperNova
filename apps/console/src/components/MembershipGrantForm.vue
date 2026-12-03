<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { apiRequest, type BillingPlan, type BillingSubscription } from '../lib/api'
import { submitPayment } from '../lib/billing'

const props = defineProps<{ user: { id: string; display_name: string; email: string } }>()
const emit = defineEmits<{ close: []; granted: [subscription: BillingSubscription] }>()
interface Workspace { id: string; name: string; term_ends_at: string | null }
const workspaces = ref<Workspace[]>([])
const plans = ref<BillingPlan[]>([])
const tenantId = ref('')
const planId = ref('')
const duration = ref<'plan' | 'custom'>('plan')
const expiry = ref('')
const reason = ref('')
const loading = ref(true)
const saving = ref(false)
const error = ref('')
const dialog = ref<HTMLDialogElement | null>(null)
const path = `/admin/billing/users/${encodeURIComponent(props.user.id)}/membership`
const selectedWorkspace = computed(() => workspaces.value.find(item => item.id === tenantId.value))
const trial = computed(() => plans.value.find(item => item.id === planId.value)?.billing_interval === 'day')
const dateFormat = new Intl.DateTimeFormat('zh-CN', {
  timeZone: 'Asia/Shanghai', dateStyle: 'medium', timeStyle: 'short', hour12: false,
})

onMounted(async () => {
  dialog.value?.showModal()
  try {
    const [targets, catalog] = await Promise.all([
      apiRequest<Workspace[]>(path), apiRequest<BillingPlan[]>('/admin/billing/plans'),
    ])
    workspaces.value = targets
    plans.value = catalog
    if (targets.length === 1) tenantId.value = targets[0].id
    if (catalog.length === 1) planId.value = catalog[0].id
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : '读取工作空间和套餐失败'
  } finally {
    loading.value = false
  }
})

async function grant() {
  if (saving.value || !selectedWorkspace.value || !planId.value) return
  error.value = ''
  saving.value = true
  try {
    const start = selectedWorkspace.value.term_ends_at
    const end = !trial.value && duration.value === 'custom' ? new Date(expiry.value + '+08:00') : null
    if (end && (!Number.isFinite(end.getTime()) || end.getTime() <= Math.max(Date.now(), start ? Date.parse(start) : 0))) {
      throw new Error('到期时间必须晚于本次会员生效时间')
    }
    const subscription = await submitPayment<BillingSubscription>(tenantId.value, path, {
      tenant_id: tenantId.value, plan_id: planId.value,
      expires_at: end?.toISOString() ?? null, reason: reason.value.trim(),
    })
    emit('granted', subscription)
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : '开通会员失败'
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <dialog ref="dialog" class="grant-dialog" aria-labelledby="grant-title"
          @cancel.prevent="!saving && emit('close')">
    <h2 id="grant-title">开通会员</h2>
    <p>{{ user.display_name }} · {{ user.email }}</p>
    <p v-if="loading" role="status">正在读取工作空间和套餐…</p>
    <form v-else @submit.prevent="grant">
      <label for="grant-workspace">工作空间</label>
      <select id="grant-workspace" v-model="tenantId" required>
        <option value="" disabled>请选择工作空间</option>
        <option v-for="item in workspaces" :key="item.id" :value="item.id">{{ item.name }}</option>
      </select>
      <small v-if="!workspaces.length && !error">该用户没有可开通会员的工作空间。</small>
      <small v-else>套餐权益对所选工作空间的成员生效。</small>
      <label for="grant-plan">会员套餐</label>
      <select id="grant-plan" v-model="planId" required>
        <option value="" disabled>请选择套餐</option>
        <option v-for="plan in plans" :key="plan.id" :value="plan.id">{{ plan.name }} v{{ plan.revision }} · {{ plan.billing_interval === 'day' ? `24 小时 / ${plan.entitlements.find(item => item.resource_code === 'trial_tokens')?.included_units.toLocaleString('en-US')} Token / 1 个助手` : plan.billing_interval === 'year' ? '年付' : '月付' }}</option>
      </select>
      <small v-if="!plans.length && !error">暂无已发布且生效的套餐。</small>
      <label v-if="!trial" for="grant-duration">有效期</label>
      <select v-if="!trial" id="grant-duration" v-model="duration"><option value="plan">一个套餐周期</option><option value="custom">自定义到期时间</option></select>
      <small v-if="trial">{{ selectedWorkspace?.term_ends_at ? '该工作空间已有有效套餐。' : '确认后立即生效，24 小时后自动到期。' }}</small>
      <small v-else-if="selectedWorkspace">{{ selectedWorkspace.term_ends_at ? '新周期从 ' + dateFormat.format(new Date(selectedWorkspace.term_ends_at)) + '（北京时间）开始。' : '确认后立即生效。' }}</small>
      <label v-if="!trial && duration === 'custom'">到期时间（北京）<input v-model="expiry" type="datetime-local" required></label>
      <label>开通备注（选填）<input v-model="reason" maxlength="300"></label>
      <p v-if="error" role="alert">{{ error }}</p>
      <footer>
        <button type="button" class="btn secondary" :disabled="saving" @click="emit('close')">取消</button>
        <button class="btn primary" :disabled="saving || !tenantId || !planId || Boolean(trial && selectedWorkspace?.term_ends_at)">{{ saving ? '正在开通…' : '确认开通' }}</button>
      </footer>
    </form>
    <button v-if="loading" type="button" class="btn secondary" @click="emit('close')">取消</button>
  </dialog>
</template>

<style scoped>
.grant-dialog { width: min(420px, calc(100vw - 32px)); max-height: 88vh; box-sizing: border-box; padding: 24px; margin: auto; border: 0; border-radius: 14px; color: #28354b; box-shadow: 0 16px 60px #18294333; }
.grant-dialog::backdrop { background: #1c2c4566; }
h2 { margin: 0; font-size: 20px; }
p, small { color: #5b6b80; }
form, label { display: grid; gap: 6px; }
label { margin-top: 9px; font-size: 13px; }
select, input { width: 100%; box-sizing: border-box; padding: 8px; border: 1px solid #cbd3df; border-radius: 6px; font: inherit; background: white; }
footer { display: flex; justify-content: flex-end; gap: 8px; margin-top: 14px; }
[role="alert"] { color: #9d2631; }
</style>
