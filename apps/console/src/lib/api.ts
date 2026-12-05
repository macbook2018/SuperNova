import { shallowRef } from 'vue'

export interface User {
  id: string
  email: string
  display_name: string
  created_at: string
}

export interface Tenant {
  id: string
  name: string
  role: string
}

export interface AuthResponse {
  access_token: string
  refresh_token: string
  token_type: string
  expires_in: number
  user: User
  tenant: Tenant
}

export interface AuthSession {
  loginId?: string
  expiresAt?: number
  access_token: string
  refresh_token: string
  user: User
  tenant: Tenant
}

export interface ModelProvider {
  id: string
  name: string
  provider_type: 'openai_compatible' | 'openai' | 'deepseek' | 'qwen' | 'anthropic'
  base_url: string
  enabled: boolean
  has_api_key: boolean
  api_key_hint: string | null
  created_at: string
  updated_at: string
}

export interface KnowledgeBase {
  id: string
  max_upload_bytes?: number
  name: string
  description: string
  embedding_source: 'platform' | 'byok'
  platform_embedding_model_id: string | null
  embedding_provider_id: string | null
  embedding_model_name: string | null
  embedding_dimensions: number
  chunk_size: number
  chunk_overlap: number
  retrieval_top_k: number
  retrieval_score_threshold: number
  enabled: boolean
  documents_count: number
  created_at: string
  updated_at: string
}

export interface PlatformEmbeddingModel {
  id: string
  code: string
  display_name: string
  model_name: string
  dimensions: number
}

export interface KnowledgeDocument {
  id: string
  knowledge_base_id: string
  original_filename: string
  source_type: 'upload' | 'url'
  source_url: string | null
  mime_type: string
  file_size_bytes: number
  sha256: string | null
  status: 'queued' | 'processing' | 'ready' | 'failed' | 'deleting' | 'deleted'
  active_index_version: number
  chunk_count: number
  error_code: string | null
  error_message: string | null
  created_at: string
  updated_at: string
}

export interface ChunkLocation {
  block_index?: number
  page_number?: number
  page_char_start?: number
  page_char_end?: number
  slide_number?: number
  sheet_name?: string
  table_index?: number
  cell_range?: string
  line_start?: number
  line_end?: number
  row_number?: number
  row_start?: number
  row_end?: number
  paragraph_index?: number
  element_index?: number
  start?: number
  end?: number
}

export interface DocumentChunkPage {
  document_id: string
  document_index_version: number
  active_release_id: string | null
  release_revision: number | null
  snapshot: string
  has_more: boolean
  generation: number
  edited_draft_id: string | null
  items: PreviewChunk[]
}

export interface PreviewChunk {
  id: string
  chunk_index: number
  content: string
  heading_path: string[]
  locations: ChunkLocation[]
  content_origin: 'source' | 'manual'
}

export interface DraftState {
  id: string
  snapshot: string
  revision: number
  item_count: number
  candidate_status: string | null
}
export interface DraftPage extends DraftState { items: PreviewChunk[] }
export interface DraftHistoryEntry {
  actor_id: string
  revision: number
  operation: 'edit' | 'merge' | 'split'
  created_at: string
  before: { id: string; content: string }[]
  after: { id: string; content: string }[]
}

export interface KnowledgeUsageSummary {
  active_release_id?: string | null
  document_count: number
  ready_documents: number
  queued_documents: number
  failed_documents: number
  storage_bytes: number
  active_chunks: number
  embedding_tokens: number
  embedding_requests: number
  retrieval_requests: number
}

export interface KnowledgeSearchHit {
  chunk_id: string
  document_id: string
  document_name: string
  source_type: string
  source_url: string | null
  page_number: number | null
  sheet_name: string | null
  slide_number: number | null
  chunk_index: number
  score: number
  vector_rank: number | null
  lexical_rank: number | null
  snippet: string
  metadata: Record<string, unknown>
}

export function rerankStatusText(status: string) {
  const labels: Record<string, string> = { succeeded: '成功', started: '已发起，结果待确认', timeout: '供应商超时',
    rate_limited: '供应商限流', permission_denied: '供应商拒绝授权', invalid_response: '响应格式异常',
    provider_error: '供应商请求失败', provider_unavailable: '精排配置不可用',
    scope_unapproved: '候选知识库未全部授权', configuration_changed: '授权或知识内容已变更' }
  return labels[status] || status
}

function range(start: number, end = start) {
  return start === end ? String(start) : start + '–' + end
}

export function locationText(loc: ChunkLocation) {
  const parts: string[] = []
  if (loc.page_number != null) parts.push('第 ' + loc.page_number + ' 页')
  if (loc.slide_number != null) parts.push('幻灯片 ' + loc.slide_number)
  if (loc.sheet_name) parts.push('工作表 ' + loc.sheet_name)
  if (loc.table_index != null) parts.push('表格 ' + (loc.table_index + 1))
  if (loc.cell_range) parts.push(loc.cell_range)
  if (loc.line_start != null) parts.push('第 ' + range(loc.line_start, loc.line_end) + ' 行')
  else if (loc.row_number != null) parts.push('第 ' + loc.row_number + ' 行')
  else if (loc.row_start != null) parts.push('第 ' + range(loc.row_start, loc.row_end) + ' 行')
  if (loc.paragraph_index != null) parts.push('段落 ' + (loc.paragraph_index + 1))
  if (loc.element_index != null) parts.push('元素 ' + (loc.element_index + 1))
  if (loc.page_char_start != null && loc.page_char_end != null) {
    parts.push('页内字符 ' + range(loc.page_char_start + 1, loc.page_char_end))
  } else {
    if (loc.block_index != null && (!parts.length || loc.start != null)) {
      parts.push('原文块 ' + (loc.block_index + 1))
    }
    if (loc.start != null && loc.end != null) parts.push('块内字符 ' + range(loc.start + 1, loc.end))
  }
  return parts.join(' · ')
}

export interface ContextPassage {
  kind: 'match' | 'section' | 'neighbor'
  chunk_id: string
  chunk_index: number
  chunk_start: number
  chunk_end: number
  text: string
  content_origin: 'source' | 'manual'
  source_spans?: ChunkLocation[]
  locations?: ChunkLocation[]
  original_locations?: ChunkLocation[]
}

export interface PersonaKnowledgeSearchResult {
  query: string
  query_rewrite?: { mode: 'followup_local_v1'; status: string; history_turns: number; candidate_count: number; extra_model_calls: 0 }
  followup_query?: string
  context_budget_tokens?: number
  context_used_upper_bound?: number
  citations: Array<{
    chunk_id: string
    document_name: string
    knowledge_base_name: string
    snippet: string
    rerank_status?: string
    rerank_score?: number
    retrieval_rank?: number
    query_lanes?: ('original' | 'followup')[]
    original_query_rank?: number
    followup_query_rank?: number
    context_passages?: ContextPassage[]
    document_index_version?: number
    index_release_id?: string
    heading_path?: string[]
    ranking_mode?: 'cross_kb_rrf' | 'cross_kb_interleaved'
    ranking_group?: number
    vector_rank?: number | null
    lexical_rank?: number | null
    lexical_method?: string
  }>
}

export interface LexicalIndexState {
  algorithm: 'pg_trgm' | 'bm25_zh_v1'
  effective_algorithm: 'pg_trgm' | 'bm25_zh_v1'
  status: 'off' | 'empty' | 'building' | 'ready' | 'failed'
  indexed_chunks: number
  total_chunks: number
}

export interface KnowledgeSearchResponse {
  query: string
  knowledge_base_id: string
  hits: KnowledgeSearchHit[]
}

export interface PlatformModel {
  id: string
  code: string
  display_name: string
  provider_type: string
  model_name: string
  currency: string
  input_per_million_minor: string | number
  output_per_million_minor: string | number
  price_revision: number
}

export interface BillingPlan {
  id: string
  code: string
  revision: number
  name: string
  billing_interval: 'month' | 'year' | 'day'
  effective_from: string
  effective_until: string | null
  currency_exponent: number
  currency: string
  subscription_price_minor: number
  status: string
  entitlements: Array<{
    id: string
    resource_code: string
    unit: string
    included_units: number
    hard_limit_units: number | null
    overage_rate_minor_per_unit: string | number
    overage_behavior: string
  }>
  created_at: string
}

export interface BillingSubscription {
  id: string
  tenant_id: string
  plan_id: string
  plan_code: string
  plan_name: string
  status: string
  current_period_start: string
  current_period_end: string
  cancel_at_period_end: boolean
  created_at: string
}

export interface BillingEntitlements {
  legacy_unmetered: boolean
  subscription: BillingSubscription | null
  resources: Array<{
    resource_code: string
    unit: string
    included_units: number
    hard_limit_units: number | null
    used_units: number
    reserved_units: number
    remaining_units: number
    overage_behavior: string
  }>
}

export interface BillingShadowUsageSummary {
  period_start: string
  period_end: string
  currency: string
  minor_unit_exponent: number
  estimated_amount_minor: string | number
  shadow_rated_items: number
  platform_input_tokens: number
  platform_output_tokens: number
  byok_input_tokens: number
  byok_output_tokens: number
  unrated_events: number
  unknown_reservations: number
}

export interface BillingLedgerTransaction {
  id: string
  kind: string
  mode: string
  currency: string
  reference_id: string | null
  created_at: string
  postings: Array<{
    account_kind: string
    amount_minor: number
  }>
}

export interface Persona {
  id: string
  name: string
  slug: string
  description: string
  system_prompt: string
  model_source: 'platform' | 'byok'
  provider_id: string | null
  provider_name: string | null
  platform_model_id: string | null
  platform_model_name: string | null
  model_name: string
  temperature: number
  top_p: number
  max_tokens: number
  knowledge_query_mode: 'latest_only' | 'followup_local_v1'
  knowledge_query_history_tokens: number
  knowledge_query_timeout_ms: number
  knowledge_context_mode: 'matched_only' | 'section_window'
  knowledge_context_tokens: number
  model_context_window: number
  enabled: boolean
  knowledge_base_ids: string[]
  created_at: string
  updated_at: string
}

export interface ApiKey {
  id: string
  name: string
  key_prefix: string
  status: string
  created_at: string
  last_used_at: string | null
  expires_at: string | null
  revoked_at: string | null
}

export interface ApiKeyCreated {
  api_key: ApiKey
  secret: string
  warning: string
}

const configuredBase = import.meta.env.VITE_API_BASE_URL as string | undefined
export const API_BASE_URL = (configuredBase || 'http://localhost:8001').replace(/\/+$/, '')
export const SESSION_STORAGE_KEY = 'supernova.auth.session.v1'
export const sessionCheckTimeout = 15_000
export const sessionExpiredMessage = '登录已失效，请重新登录'

function readStoredSession(): AuthSession | null {
  try {
    const session = JSON.parse(localStorage.getItem(SESSION_STORAGE_KEY) || 'null') as AuthSession | null
    return session?.access_token && session.user?.id && session.tenant?.id ? session : null
  } catch {
    return null
  }
}

export const authSession = shallowRef(readStoredSession())
export const refreshingSession = shallowRef<AuthSession | null>(null)
export const sessionCheckFailed = shallowRef(false)

export function sameLogin(a: AuthSession | null, b: AuthSession | null): boolean {
  return !!a && !!b && a.user.id === b.user.id && a.tenant.id === b.tenant.id && a.loginId === b.loginId
}

function sameTokens(a: AuthSession | null, b: AuthSession | null): boolean {
  return !!a && !!b && sameLogin(a, b) && a.access_token === b.access_token && a.refresh_token === b.refresh_token
}

export function syncStoredSession() {
  const stored = readStoredSession()
  if (!sameTokens(stored, authSession.value)) authSession.value = stored
  return authSession.value
}

export function accessExpiresAt(session: AuthSession): number | undefined {
  // Older sessions only store the JWT. Its expiry schedules a server check.
  try {
    const payload = session.access_token.split('.')[1].replace(/-/g, '+').replace(/_/g, '/')
    const { exp } = JSON.parse(atob(payload))
    if (Number.isFinite(exp)) return exp * 1000
  } catch { /* Opaque tokens use the lifetime returned at login. */ }
  return session.expiresAt
}

export function storeSession(response: AuthResponse, previous?: AuthSession): AuthSession {
  const session: AuthSession = {
    loginId: previous ? previous.loginId : crypto.randomUUID(),
    expiresAt: Number.isFinite(response.expires_in) ? Date.now() + response.expires_in * 1000 : undefined,
    access_token: response.access_token,
    refresh_token: response.refresh_token,
    user: response.user,
    tenant: response.tenant,
  }
  localStorage.setItem(SESSION_STORAGE_KEY, JSON.stringify(session))
  if (!previous) sessionCheckFailed.value = false
  authSession.value = session
  return session
}

export function clearStoredSession() {
  localStorage.removeItem(SESSION_STORAGE_KEY)
  sessionCheckFailed.value = false
  authSession.value = null
}

function errorMessage(payload: unknown, fallback: string): string {
  if (payload && typeof payload === 'object') {
    const value = payload as Record<string, unknown>
    const detail = value.detail
    if (detail && typeof detail === 'object' && 'message' in detail) {
      return String((detail as Record<string, unknown>).message)
    }
    if (Array.isArray(detail)) {
      const fieldNames: Record<string, string> = {
        name: '助手名称',
        slug: '调用标识',
        description: '助手简介',
        system_prompt: '系统提示词',
        provider_id: '模型供应商',
        model_name: '模型名称',
        temperature: 'Temperature',
        top_p: 'Top P',
        max_tokens: '最大输出 Token',
        knowledge_base_ids: '关联知识库',
      }
      const issues = detail.map((item) => {
        if (!item || typeof item !== 'object') return ''
        const issue = item as Record<string, unknown>
        const location = Array.isArray(issue.loc) ? issue.loc : []
        const field = String(location[location.length - 1] ?? '')
        const label = fieldNames[field] ?? field
        const message = typeof issue.msg === 'string' ? issue.msg : '参数格式不正确'
        if (message.includes('String should match pattern')) {
          return `${label}只能使用小写英文字母、数字和连字符`
        }
        if (message === 'Field required') return `${label}为必填项`
        if (message.includes('Input should be less than or equal to')) {
          return `${label}超过允许的最大值`
        }
        if (message.includes('Input should be greater than or equal to')) {
          return `${label}低于允许的最小值`
        }
        return `${label}：${message}`
      }).filter(Boolean)
      if (issues.length) return `请求参数不符合要求：${issues.join('；')}`
    }
    if (typeof detail === 'string') return detail
    if (value.error && typeof value.error === 'object') {
      const error = value.error as Record<string, unknown>
      const message = 'message' in error ? String(error.message) : fallback
      const requestId = typeof error.request_id === 'string' ? error.request_id : null
      return requestId ? `${message}（请求编号：${requestId}）` : message
    }
  }
  return fallback
}

export class ApiError extends Error {
  constructor(message: string, readonly code?: string) {
    super(message)
  }
}

async function parseResponse<T>(response: Response): Promise<T> {
  if (response.status === 204) return undefined as T
  const payload = await response.json().catch(() => null)
  if (!response.ok) {
    const code = payload?.detail?.code ?? payload?.error?.code
    throw new ApiError(errorMessage(payload, `请求失败（HTTP ${response.status}）`),
      typeof code === 'string' ? code : undefined)
  }
  return payload as T
}

function send(path: string, init: RequestInit, token?: string): Promise<Response> {
  const headers = new Headers(init.headers)
  if (init.body && !(init.body instanceof FormData) && !headers.has('Content-Type')) headers.set('Content-Type', 'application/json')
  if (token) headers.set('Authorization', `Bearer ${token}`)
  return fetch(`${API_BASE_URL}${path}`, { ...init, headers })
}

function expireIfCurrent(session: AuthSession): never {
  if (sameTokens(session, syncStoredSession())) clearStoredSession()
  throw new ApiError(sessionExpiredMessage, 'unauthorized')
}

async function rotate(session: AuthSession): Promise<AuthSession> {
  const current = syncStoredSession()
  if (!current || !sameLogin(session, current)) throw new ApiError(sessionExpiredMessage)
  if (!sameTokens(session, current)) return current
  if (!session.refresh_token) return expireIfCurrent(session)
  const response = await send('/auth/refresh', {
    ...jsonBody({ refresh_token: session.refresh_token }), signal: AbortSignal.timeout(sessionCheckTimeout),
  })
  if (response.status === 401) return expireIfCurrent(session)
  const refreshed = await parseResponse<AuthResponse>(response)
  // Ignore a late refresh after sign-out, a new login or a rotation in another tab.
  const latest = syncStoredSession()
  if (!latest || !sameLogin(session, latest)) throw new ApiError(sessionExpiredMessage)
  if (!sameTokens(session, latest)) return latest
  if (!refreshed?.access_token || !refreshed.refresh_token ||
      refreshed.user?.id !== latest.user.id || refreshed.tenant?.id !== latest.tenant.id) {
    return expireIfCurrent(latest)
  }
  return storeSession(refreshed, latest)
}

let refreshPromise: Promise<AuthSession> | undefined
function refreshSession(session: AuthSession): Promise<AuthSession> {
  if (refreshPromise && sameLogin(session, refreshingSession.value)) return refreshPromise
  refreshingSession.value = session
  // The server rotates one-time refresh tokens. Serialize their use across tabs.
  const task = navigator.locks
    ? navigator.locks.request(SESSION_STORAGE_KEY, () => rotate(session))
    : rotate(session)
  const pending = task.catch(error => {
    if (sameTokens(session, syncStoredSession())) sessionCheckFailed.value = true
    throw error
  }).finally(() => {
    if (refreshPromise === pending) {
      refreshingSession.value = null
      refreshPromise = undefined
    }
  })
  refreshPromise = pending
  return pending
}

function requireSession(): AuthSession {
  const session = syncStoredSession()
  if (!session) throw new ApiError(sessionExpiredMessage, 'unauthorized')
  return session
}

function checkResponseOwner(session: AuthSession) {
  if (!sameLogin(session, syncStoredSession())) throw new ApiError(sessionExpiredMessage, 'unauthorized')
}

async function authenticatedResponse(path: string, init: RequestInit, original: AuthSession): Promise<Response> {
  const expiry = accessExpiresAt(original)
  if (!expiry || expiry > Date.now()) {
    const response = await send(path, init, original.access_token)
    if (response.status !== 401) return response
  }
  const renewed = await refreshSession(original)
  const response = await send(path, init, renewed.access_token)
  if (response.status === 401) return expireIfCurrent(renewed)
  return response
}

export async function apiRequest<T>(path: string, init: RequestInit = {}): Promise<T> {
  if (path === '/auth/login' || path === '/auth/register' || path === '/auth/logout') {
    return parseResponse<T>(await send(path, init))
  }
  const session = requireSession()
  const result = await parseResponse<T>(await authenticatedResponse(path, init, session))
  checkResponseOwner(session)
  return result
}

export function jsonBody(value: unknown): RequestInit {
  return { method: 'POST', body: JSON.stringify(value) }
}


export interface UsageTotals {
  requests: number
  successful_requests: number
  failed_requests: number
  prompt_tokens: number
  completion_tokens: number
  total_tokens: number
  unmetered_requests: number
}

export interface UsageSummary {
  month_start: string
  current_month: UsageTotals
  all_time: UsageTotals
}

export interface UsageRecord {
  id: string
  request_id: string
  persona_slug: string
  provider_type: string
  model_name: string
  model_source: 'platform' | 'byok'
  platform_model_id: string | null
  status: string
  prompt_tokens: number | null
  completion_tokens: number | null
  total_tokens: number | null
  latency_ms: number
  error_code: string | null
  created_at: string
}


export async function downloadApiFile(path: string, filename: string): Promise<void> {
  const session = requireSession()
  const response = await authenticatedResponse(path, { method: 'GET' }, session)
  if (!response.ok) {
    let message = `下载失败（HTTP ${response.status}）`
    try {
      const payload = await response.json() as { detail?: { message?: string } }
      message = payload.detail?.message || message
    } catch {
      // Keep the HTTP fallback message.
    }
    throw new Error(message)
  }
  const blob = await response.blob()
  checkResponseOwner(session)
  const objectUrl = window.URL.createObjectURL(blob)
  const anchor = document.createElement('a')
  anchor.href = objectUrl
  anchor.download = filename
  document.body.appendChild(anchor)
  anchor.click()
  anchor.remove()
  window.URL.revokeObjectURL(objectUrl)
}


export interface ChatSource {
  id: string
  source_account_id: string
  platform: string
  name: string
  export_tool: string | null
  target_sender_ref: string | null
  target_sender_name: string | null
  identity_confirmed_at: string | null
  status: string
  created_at: string
  updated_at: string
}
export interface ChatImportJob {
  id: string
  source_account_id: string
  status: string
  progress: number
  total_files: number
  processed_files: number
  parsed_text_messages: number
  ignored_non_text_messages: number
  unique_senders: number
  error_count: number
  error_summary: string | null
  attempts: number
  created_at: string
  updated_at: string
}
export interface ChatImportAccepted {
  job: ChatImportJob
  accepted_files: number
  skipped_duplicate_files: number
}
export interface ChatImportSenderPreview {
  sender_ref: string
  sender_name: string
  message_count: number
}
export interface ChatImportPreview {
  source_account_id: string
  identity_confirmed: boolean
  target_sender_ref: string | null
  senders: ChatImportSenderPreview[]
}

export interface ChatAnalysisJob {
  id: string
  import_job_id: string
  source_account_id: string
  model_source: 'platform' | 'byok'
  model_name: string
  status: 'queued' | 'running' | 'retry_wait' | 'succeeded' | 'failed' | 'cancelled'
  attempts: number
  owner_message_count: number
  faq_candidate_count: number
  input_tokens: number
  output_tokens: number
  request_count: number
  last_error: string | null
  completed_at: string | null
  created_at: string
  updated_at: string
}

export interface PersonaDraft {
  id: string
  source_account_id: string
  analysis_job_id: string
  status: 'pending_review' | 'approved' | 'rejected' | 'applied'
  summary: string
  profile_json: Record<string, unknown>
  system_prompt_suggestion: string
  evidence_message_count: number
  applied_persona_id: string | null
  approved_at: string | null
  applied_at: string | null
  created_at: string
  updated_at: string
}

export interface FaqCandidate {
  id: string
  source_account_id: string
  analysis_job_id: string
  status: 'pending_review' | 'approved' | 'rejected' | 'published'
  title: string
  category: string
  canonical_question: string
  question_variants: string[]
  answer: string
  confidence: number
  occurrence_count: number
  effective_date: string | null
  published_document_id: string | null
  approved_at: string | null
  published_at: string | null
  created_at: string
  updated_at: string
}

export interface ChatAnalysisBundle {
  analysis_job: ChatAnalysisJob | null
  persona_draft: PersonaDraft | null
  faq_candidates: FaqCandidate[]
}
