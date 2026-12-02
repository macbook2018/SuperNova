export type ChannelMode = 'wextool' | 'astrbot' | 'official'
export type ChannelPlatform = 'wechat' | 'wecom_kf'

export interface ChannelGroupRule {
  enabled: boolean
  require_at: boolean
  keywords: string[]
  allowlist: string[]
  prevent_self_reply: boolean
}

export interface ChannelAccount {
  id: string
  source_account_id: string
  account_wxid: string
  name: string
  platform: ChannelPlatform
  mode: ChannelMode
  persona_id: string
  persona_slug: string
  api_key_id: string | null
  enabled: boolean
  status: 'stopped' | 'waiting' | 'connected' | 'error' | 'unavailable'
  last_error_code: string | null
  last_error_at: string | null
  last_activity_at: string | null
  received_count: number
  sent_count: number
  failed_count: number
  private_enabled: boolean
  group_rules: Record<string, ChannelGroupRule>
  prevent_self_reply: boolean
  audio_missing: string[]
  can_manage: boolean
}

export const modeNames: Record<ChannelMode, string> = {
  wextool: 'WeXTool 直连',
  astrbot: 'AstrBot 托管',
  official: '微信客服',
}
