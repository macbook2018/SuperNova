<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'
import App from './App.vue'
import {
  SESSION_STORAGE_KEY, accessExpiresAt, apiRequest, authSession, clearStoredSession, jsonBody,
  refreshingSession, sameLogin, sessionCheckFailed, sessionCheckTimeout, sessionExpiredMessage, storeSession, syncStoredSession,
  type AuthResponse, type AuthSession, type Tenant, type User,
} from './lib/api'

type Identity = { user: User; tenant: Tenant }
const identity = shallowRef<Identity | null>(null)
const verifying = shallowRef<{ session: AuthSession } | null>(null)
const suspended = ref(false)
const locked = computed(() => suspended.value || !!verifying.value || sameLogin(refreshingSession.value, authSession.value))
const authMode = ref<'login' | 'register'>('login')
const authBusy = ref(false)
const authError = ref('')
const authForm = ref({ email: '', password: '', display_name: '', workspace_name: '' })
let expiryTimer: number | undefined

function scheduleExpiry() {
  window.clearTimeout(expiryTimer)
  const expires = authSession.value && accessExpiresAt(authSession.value)
  if (expires && !document.hidden && !sessionCheckFailed.value) {
    expiryTimer = window.setTimeout(verifyIdentity, Math.max(0, expires - Date.now()))
  }
}

async function verifyIdentity() {
  const session = syncStoredSession()
  if (!session) return
  if (!navigator.onLine) return onOffline()
  if (sameLogin(session, verifying.value?.session ?? null)) return
  const attempt = { session }
  verifying.value = attempt
  sessionCheckFailed.value = false
  try {
    const result = await apiRequest<Identity>('/auth/me', { signal: AbortSignal.timeout(sessionCheckTimeout) })
    if (verifying.value !== attempt || !sameLogin(session, syncStoredSession())) return
    if (result?.user?.id !== session.user.id || result?.tenant?.id !== session.tenant.id) {
      clearStoredSession()
      return
    }
    identity.value = result
  } catch {
    if (verifying.value === attempt && sameLogin(session, authSession.value)) sessionCheckFailed.value = true
  } finally {
    if (verifying.value === attempt) {
      verifying.value = null
      scheduleExpiry()
    }
  }
}

function resetRoute() {
  if (location.hash) history.replaceState(null, '', location.pathname + location.search)
}

watch(authSession, (session, previous) => {
  if (sameLogin(session, previous)) {
    scheduleExpiry()
    return
  }
  identity.value = null
  verifying.value = null
  window.clearTimeout(expiryTimer)
  if (previous || !session) resetRoute()
  if (session) {
    void verifyIdentity()
  } else {
    authMode.value = 'login'
    authError.value = sessionExpiredMessage
    authForm.value.password = ''
  }
}, { flush: 'sync' })

watch(sessionCheckFailed, failed => {
  if (failed) identity.value = null
}, { flush: 'sync' })

function onStorage(event: StorageEvent) {
  if (!event.key || event.key === SESSION_STORAGE_KEY) syncStoredSession()
}
function onOffline() {
  window.clearTimeout(expiryTimer)
  verifying.value = null
  if (authSession.value) sessionCheckFailed.value = true
}
function onPageHide() {
  suspended.value = true
  window.clearTimeout(expiryTimer)
}
function onReturn() {
  if (document.hidden) {
    onPageHide()
    return
  }
  suspended.value = false
  void verifyIdentity()
}
function onPageShow(event: PageTransitionEvent) {
  if (event.persisted) onReturn()
}
onMounted(() => {
  window.addEventListener('offline', onOffline)
  window.addEventListener('online', onReturn)
  window.addEventListener('storage', onStorage)
  window.addEventListener('pagehide', onPageHide)
  window.addEventListener('pageshow', onPageShow)
  document.addEventListener('visibilitychange', onReturn)
  if (syncStoredSession()) void verifyIdentity()
  else resetRoute()
})
onBeforeUnmount(() => {
  window.clearTimeout(expiryTimer)
  window.removeEventListener('offline', onOffline)
  window.removeEventListener('online', onReturn)
  window.removeEventListener('storage', onStorage)
  window.removeEventListener('pagehide', onPageHide)
  window.removeEventListener('pageshow', onPageShow)
  document.removeEventListener('visibilitychange', onReturn)
})

async function submitAuth() {
  authBusy.value = true
  authError.value = ''
  const { email, password, display_name, workspace_name } = authForm.value
  try {
    const response = authMode.value === 'login'
      ? await apiRequest<AuthResponse>('/auth/login', jsonBody({ email, password }))
      : await apiRequest<AuthResponse>('/auth/register', jsonBody({ email, password, display_name, workspace_name: workspace_name || undefined }))
    authForm.value.password = ''
    storeSession(response)
  } catch (error) {
    authError.value = error instanceof Error ? error.message : '请求失败，请稍后重试'
  } finally {
    authBusy.value = false
  }
}

function logout() {
  const session = authSession.value
  clearStoredSession()
  authError.value = ''
  if (session?.refresh_token) {
    void apiRequest('/auth/logout', jsonBody({ refresh_token: session.refresh_token })).catch(() => {})
  }
}
</script>

<template>
<App v-if="identity && !sessionCheckFailed" v-show="!locked" :user="identity.user" :tenant="identity.tenant" @logout="logout" />
<section v-if="authSession && (!identity || locked || sessionCheckFailed)" class="auth-shell">
  <div class="auth-card">
    <p v-if="!sessionCheckFailed" role="status">正在验证登录状态…</p>
    <template v-else>
      <p role="alert">暂时无法验证登录状态，请重试。</p>
      <button class="btn primary" @click="verifyIdentity">重新验证</button>
      <button class="btn secondary" @click="logout">返回登录页</button>
    </template>
  </div>
</section>
<section v-else-if="!authSession" class="auth-shell">
 <div class="auth-card">
  <div class="auth-brand"><img src="/logo-rounded.svg" alt="SuperNova"><div><b>SuperNova</b><small>智能体服务平台</small></div></div>
  <div class="auth-intro"><span>WELCOME TO SUPERNOVA</span><h1>{{authMode==='login'?'欢迎回来':'创建你的工作空间'}}</h1><p>{{authMode==='login'?'登录后管理你的助手、模型供应商和知识库。':'注册后即可创建 AI 助手并设置模型。'}}</p></div>
  <div class="auth-tabs"><button :class="{active:authMode==='login'}" @click="authMode='login';authError=''">登录</button><button :class="{active:authMode==='register'}" @click="authMode='register';authError=''">注册账户</button></div>
  <form class="auth-form" @submit.prevent="submitAuth">
   <label><span>邮箱地址</span><input v-model="authForm.email" type="email" autocomplete="email" placeholder="name@example.com" required></label>
   <label><span>登录密码</span><input v-model="authForm.password" type="password" :autocomplete="authMode==='login'?'current-password':'new-password'" minlength="12" maxlength="128" placeholder="至少 12 位字符" required></label>
   <label v-if="authMode==='register'"><span>账户名称</span><input v-model="authForm.display_name" autocomplete="name" maxlength="80" placeholder="你的名称" required></label>
   <label v-if="authMode==='register'"><span>工作空间名称（选填）</span><input v-model="authForm.workspace_name" maxlength="100" placeholder="默认使用账户名称创建"></label>
   <p v-if="authError" class="auth-error">{{authError}}</p>
   <button class="btn primary auth-submit" type="submit" :disabled="authBusy">{{authBusy?'请稍候…':authMode==='login'?'登录 SuperNova':'创建账户'}}</button>
  </form>
  <p class="auth-footnote">账户数据按工作空间隔离。请勿在不可信设备上保存登录状态。</p>
 </div>
</section>
</template>
