export const inboxNames = { wechat: '微信记录', web: '网页记录' } as const
export type InboxPlatform = keyof typeof inboxNames

export function inboxLocation(hash: string): { platform: InboxPlatform | null; conversationId: string } | null {
  const [root, channel, id] = hash.split('/')
  if (root !== '#inbox') return null
  const platform = channel === 'wechat' || channel === 'web' ? channel : null
  // Older bookmarks contain just the conversation UUID. Its record determines the channel.
  const candidate = platform ? id : channel
  const conversationId = /^[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}$/i.test(candidate ?? '') ? candidate : ''
  return { platform, conversationId }
}

export function inboxHash(platform: InboxPlatform, id = '') {
  return '#inbox/' + platform + (id ? '/' + id : '')
}
