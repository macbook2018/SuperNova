<script setup lang="ts">
import { ref } from 'vue'
import { apiRequest } from '../lib/api'

const props = defineProps<{ botId: string; personaName: string }>()
type ChatReply = {
  request_id: string
  reply: string
  citations: { chunk_id: string; document_name: string; knowledge_base_name: string }[]
}

const message = ref('')
const sending = ref(false)
const error = ref('')
const reply = ref<ChatReply | null>(null)
const submittedMessage = ref('')
let pending: { text: string; key: string } | undefined

async function send() {
  const text = message.value.trim()
  if (!text || sending.value) return
  if (!pending || pending.text !== text) pending = { text, key: crypto.randomUUID() }
  sending.value = true
  error.value = ''
  reply.value = null
  try {
    const response = await apiRequest<ChatReply>(`/bot-instances/${props.botId}/chat`, {
      method: 'POST',
      headers: { 'Idempotency-Key': pending.key, 'X-Request-ID': pending.key },
      body: JSON.stringify({ message: text }),
    })
    if (!response.reply || response.request_id !== pending.key) throw new Error('实例回复与本次请求不匹配')
    reply.value = response
    submittedMessage.value = text
    message.value = ''
    pending = undefined
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : '发送消息失败'
  } finally {
    sending.value = false
  }
}
</script>

<template>
  <section>
    <h3>测试对话</h3>
    <form @submit.prevent="send">
      <label>测试消息<textarea v-model="message" rows="2" required maxlength="16000" :disabled="sending"></textarea></label>
      <button class="btn primary small" :disabled="sending || !message.trim()">{{ sending ? '等待实例回复…' : '发送消息' }}</button>
    </form>
    <p v-if="error" role="alert">{{ error }}</p>
    <div v-if="reply" class="reply" aria-live="polite">
      <small>已发送</small><p>{{ submittedMessage }}</p>
      <b>{{ personaName }} 的回复</b><p>{{ reply.reply }}</p>
      <template v-if="reply.citations.length">
        <small>引用来源</small>
        <ul><li v-for="item in reply.citations" :key="item.chunk_id">{{ item.knowledge_base_name }} · {{ item.document_name }}</li></ul>
      </template>
    </div>
  </section>
</template>

<style scoped>
h3 { font-size: 14px; }
form, label { display: grid; gap: 8px; }
label, small { font-size: 12px; color: #596b83; }
textarea { width: 100%; resize: vertical; padding: 8px; border: 1px solid #d2dae7; border-radius: 8px; }
button { justify-self: start; }
[role=alert] { color: #a03330; }
.reply { margin-top: 12px; background: #f5f8fc; border-radius: 8px; padding: 12px; font-size: 13px; }
.reply p { white-space: pre-wrap; overflow-wrap: anywhere; }
</style>
