# WeXTool / SuperNova API 对接契约 v1

依据：用户提供的《自定义模型 API 对接说明.md》（2026-11-22）。

租户在渠道控制台选择个人微信、WeXTool 直连、当前登录微信的原生 wxid、专用 API Key 和已启用的人格，启动渠道。WeXTool 填写以 `/v1` 结尾的网关 Base URL、同一把 SuperNova API Key 和人格的 `slug`。使用绑定密钥请求 `GET /v1/models`，返回列表只包含此账号能够使用的绑定人格。未绑定密钥的通用客户端可以继续列出其工作空间可用的人格。

## 1. Chat Completions

绑定账号的专用密钥成功调用 `GET /v1/models` 时，响应头 `X-SuperNova-Channel-Account-ID` 为服务端核验过的渠道 UUID。即使两个账号配置了相同人格，也可以据此核对密钥对应的账号。通用密钥响应省略此头。现有客户端继续按原格式读取 `data`。

### Endpoint

`POST /v1/chat/completions`

请求头：

```http
Authorization: Bearer <SuperNova API Key>
Content-Type: application/json
Accept: application/json
```

WeXTool 当前固定发送 `stream: false`。网关保留原有 OpenAI 兼容流式能力，但该客户端不使用 SSE。

### 1.1 字段定义

| 字段 | 类型 | 含义 | 接收规则 |
|---|---|---|---|
| `model` | string | SuperNova 人格 slug，例如 `dafeiyu` | 必填 |
| `user` | string | 当前会话 ID；私聊通常为联系人 wxid，群聊为群 ID | WeXTool 始终发送；为兼容旧 OpenAI 客户端，网关仅在出现微信身份字段时强制要求 |
| `account_wxid` | string | 当前登录微信账号 wxid | 通用请求可选，已绑定渠道的聊天请求必须提供与该密钥绑定值相同的 wxid |
| `messages` | array | 当前消息数组；WeXTool 当前只发送一条 | 必填 |
| `messages[].role` | string | 消息角色 | 当前 WeXTool 固定为 `user` |
| `messages[].content` | string 或 array | 文字、语音转写文字或多模态内容 | 必填 |
| `stream` | boolean | 是否流式返回 | WeXTool 固定为 `false` |
| `sender_profile` | object | 当前消息实际发言人资料 | 资料读取、核验成功时发送 |
| `sender_profile.wxid` | string | 实际发言人 wxid | profile 存在时必填 |
| `sender_profile.nickname` | string | 微信昵称 | 可为空字符串；最多 256 个 UTF-16 单元 |
| `sender_profile.remark` | string | 当前登录微信为此人设置的备注 | 无备注时为 `""`；最多 256 个 UTF-16 单元 |
| `sender_profile.labels` | array<string> | 微信联系人标签名称 | 无标签时为 `[]`；最多 64 项，每项最多 128 个 UTF-16 单元 |
| `speaker` | string | 部分群语音转写请求中的发言人原生标识 | 可选 |
| `mentioned_self` | boolean | 客户端从本条群消息的原生元数据确认当前账号被 @ | 适配器扩展，可选；CustomModel 0.3.15 不发送 |

网关对昵称、备注、标签去除控制字符；标签按名称去重。未知字段会返回 422。

### 1.2 身份字段语义

三个身份字段不可混用：

- `account_wxid`：当前登录微信账号。
- `user`：当前会话 ID。
- `sender_profile.wxid`：当前消息实际发言人。

群聊示例中，`user` 保持群 ID（包括 `@chatroom`），不同群成员发言时只改变 `sender_profile.wxid` 和可选的 `speaker`。网关不要求 `user == sender_profile.wxid`。

`account_wxid`、`user`、`speaker` 和 `sender_profile.wxid` 参与请求幂等指纹，但不会作为自定义字段转发给模型供应商。昵称、备注和标签会作为不可信的发言人背景加入 Persona 系统上下文。

### 1.3 纯文字私聊示例

```json
{
  "model": "dafeiyu",
  "user": "wxid_sender",
  "account_wxid": "wxid_logged_in",
  "messages": [
    {
      "role": "user",
      "content": "你好"
    }
  ],
  "stream": false,
  "sender_profile": {
    "wxid": "wxid_sender",
    "nickname": "张三",
    "remark": "张总",
    "labels": ["意向客户", "已成交"]
  }
}
```

### 1.4 群语音转写后的模型请求示例

```json
{
  "model": "dafeiyu",
  "user": "123456789@chatroom",
  "account_wxid": "wxid_logged_in",
  "messages": [
    {
      "role": "user",
      "content": "今天下午三点开会"
    }
  ],
  "stream": false,
  "speaker": "wxid_group_member",
  "sender_profile": {
    "wxid": "wxid_group_member",
    "nickname": "李四",
    "remark": "",
    "labels": []
  }
}
```

### 1.5 身份字段缺失

- 通用客户端可以省略 `account_wxid` 和 `sender_profile`。绑定渠道的聊天请求缺少前者时返回 `channel_account_identity_missing`；开启防自回复时缺少实际发言人会触发 `channel_sender_unavailable`。
- 不允许把 `sender_profile.wxid` 填入 `account_wxid`。
- 不允许把上一条消息的账号或联系人资料沿用到下一条消息。
- 当请求包含 `account_wxid`、`sender_profile` 或 `speaker` 时，网关要求同时提供 `user`。
- 不提供微信身份字段的既有 OpenAI 兼容调用保持可用。

### 1.6 图片和表情

`messages[].content` 支持字符串，也支持由以下内容段组成的数组：

```json
[
  {
    "type": "text",
    "text": "[旺柴]"
  },
  {
    "type": "image_url",
    "image_url": {
      "url": "data:image/png;base64,<表情图片Base64>"
    }
  }
]
```

图片规则：

- 支持 `image/jpeg`、`image/png`、`image/gif`、`image/webp`。
- 必须使用 Base64 Data URL。
- 每条消息最多一个图片媒体段。
- 单个图片文件最大 20 MiB。
- 不支持上传本机文件路径、文件名或微信下载凭证。
- 不支持 `detail` 等额外图片字段。
- 内置表情可以将文本段和表情图片段一起放入 content 数组。

图片内容会按 OpenAI 兼容格式转发给人格所配置的模型供应商。供应商模型必须支持视觉输入；不支持视觉的模型可能返回上游请求错误。RAG 检索只使用 content 中的文字段，不会把 Base64 图片内容当作文本检索。

### 1.7 模型成功响应

网关返回 OpenAI 兼容的 `chat.completion` JSON，并补充 `supernova.citations`。WeXTool 当前读取：

`choices[0].message.content`

当前请求固定非流式；响应中的 id、model、usage 等可提供。实际回复仍要求存在非空文本。

启用人格知识精排后，普通响应和流式末段的 `supernova.citations` 可包含 `rerank_status`。成功时，`retrieval_rank` 表示精排候选中的原始名次，`rerank_score` 为供应商返回的相关性得分。`score` 继续表示原检索分数。

人格采用 `section_window` 时，每条引用的 `context_passages` 列出实际送入回答模型的文字，顺序与原文一致。`kind` 的取值为 `match`（命中）、`section`（同一小节）和 `neighbor`（相邻片段）。`chunk_id`、`chunk_index` 和从零开始、左闭右开的 `chunk_start` / `chunk_end` 可定位所用文字。`source_spans` 在有结构化原文映射时提供页码、行号等已知位置。人工编辑内容用 `content_origin: "manual"` 标明，并携带已有来源记录。根引用保留命中片段信息和 `document_index_version`，使用已发布的版本化索引时另含 `index_release_id`。普通响应与 SSE 末段使用同一引用格式。

### 1.8 同一会话中的简短追问

启用人格的「结合本次对话补查」后，客户端可把同一登录账号、同一会话的最近消息按时间顺序放入 `messages`。例如，先发送 `{"role":"user","content":"专业版能退货吗？"}`，再把这条与当前的 `{"role":"user","content":"那运费呢？"}` 放在同一请求里。普通回复和流式末段都会提供 `supernova.query_rewrite`，其中 `status` 表明补查结果，`history_turns` 为使用的历史客户问题数，`candidate_count` 为本地补查候选数，`extra_model_calls` 为 0。采用补查时，引用可带 `query_lanes`、`original_query_rank` 和 `followup_query_rank`。

仅发送当前一句时，按原问检索。群聊客户端应将历史客户消息的 `name` 设为发言人原生标识，与本轮的 `sender_profile.wxid` 一致。发言人不明、客户切换或历史预算耗尽时也会回到原问。已完成的普通请求携带相同 `Idempotency-Key` 和请求体重放时，复用此前的响应和用量。

## 2. 语音转写

### 2.1 WeXTool 到 SuperNova 的公开接口

`POST /v1/audio/transcriptions` 使用与聊天接口相同的 SuperNova API Key：

```http
Authorization: Bearer <SuperNova API Key>
Content-Type: multipart/form-data
```

multipart 字段：

| 字段 | 类型 | 规则 |
|---|---|---|
| `file` | 二进制文件 | 必传，原始 SILK；上传文件名以 `.silk` 结尾，MIME 必须为 `audio/silk` |
| `model` | string | 可选；如提供，必须与平台配置的转写模型 ID 一致 |

转写接口不上传 `user`、`account_wxid`、`sender_profile` 或 `speaker`。这些身份信息只在后续聊天请求中使用。

成功响应：

```json
{
  "text": "今天下午三点开会"
}
```

`text` 必须为非空字符串，最多 131072 个字符。客户端再将该文字作为 `messages[0].content` 调用 `/v1/chat/completions`；群语音请求可在后续聊天请求中附带 `speaker` 和 `sender_profile`。

### 2.2 SuperNova 到平台语音服务的代理配置

该接口由 SuperNova 统一代理。WeXTool 只使用 SuperNova API Key；上游语音服务地址、模型和 API Key 均由平台控制，不向租户客户端暴露，也不使用租户人格绑定的聊天模型 ID。SuperNova 在内存中将原始 SILK V3 解码为单声道、16-bit PCM WAV，再向上游发送 `message.wav`（MIME `audio/wav`）。WeChat 的 `0x02` 腾讯前缀和标准 `#!SILK_V3` 文件头均受支持；不会创建临时音频文件。

平台服务端配置：

- `SUPERNOVA_AUDIO_TRANSCRIPTION_BASE_URL`：上游语音服务 API 根地址。
- `SUPERNOVA_AUDIO_TRANSCRIPTION_MODEL`：平台选定的 SILK 转写模型。
- `SUPERNOVA_AUDIO_TRANSCRIPTION_CREDENTIAL_REF`：平台凭据引用，实际密钥存放在 `SUPERNOVA_PLATFORM_CREDENTIALS_JSON` 对应键下。
- `SUPERNOVA_AUDIO_TRANSCRIPTION_MAX_FILE_BYTES`：原始 SILK 上传大小上限，默认 25 MiB。
- `SUPERNOVA_AUDIO_TRANSCRIPTION_TIMEOUT_SECONDS`：上游超时，默认 120 秒。
- `SUPERNOVA_AUDIO_TRANSCRIPTION_SAMPLE_RATE`：解码 WAV 采样率，默认 24000 Hz；支持 8000、12000、16000、24000、48000 Hz。
- `SUPERNOVA_AUDIO_TRANSCRIPTION_MAX_DECODED_BYTES`：解码 PCM 大小上限，默认 64 MiB，用于限制内存占用。

前三项必须同时配置。上游语音服务必须接受 WAV 文件。SuperNova 会验证上传 MIME 和文件大小、校验 SILK V3 文件头、限制解码后 PCM 大小、固定上游文件名及 MIME，并校验返回的 `text`。原始 SILK 和转换后的 WAV 仅在请求内存中处理，不持久化；不会记录或输出音频内容及上游 API Key。

### 2.3 用量计量

语音转写使用平台语音服务，按一次平台模型请求计入套餐的 `platform_model_requests` 和 `api_requests`；不虚构聊天输入/输出 Token 数。实际转写调用会写入用量记录，类型为 `audio_transcription`。幂等键相同且文件内容一致时，返回已保存的转写结果，不重复调用上游。


## 3. 会话隔离与上下文

工作空间所有者预先绑定登录账号和同租户专用密钥。服务端生成 `source_account_id`，收到请求后核验密钥、租户、当前接入模式、已启用状态、登录 wxid 和绑定人格。普通密钥报送本租户已绑定的 wxid 会收到 `channel_key_mismatch`。专用密钥报送其他 wxid 会收到 `channel_account_mismatch`。

网关以 `tenant_id + platform + source_account_id + user` 的有序 JSON 数组，加会话命名空间后计算 SHA-256，将其作为会话标识写入渠道收件记录及 chat 用量。`user` 在私聊表示联系人，在群聊表示群。群成员交替发言归属同一群会话；白名单按本条 `sender_profile.wxid` 匹配。同一联系人或群从另一个登录微信上报时产生不同会话标识。ASR 请求只凭专用密钥归属渠道，其用量记录的会话字段为空。

跨轮上下文来自客户端为本会话提交的 `messages`。收件记录只保存标识摘要、请求指纹、状态、错误码和时间。成功重放使用现有 shadow 计量预留中的原始响应；没有将这些响应追加为聊天历史的读取路径。

### 3.1 私聊和群聊规则

私聊可独立启停。群聊仅为已配置且启用的精确 `@chatroom` 会话生成回复。每群独立配置防自回复、成员白名单、关键词和 @。开启多项条件时需要全部满足；多个关键词命中任一即可。关键词仅检查本轮用户消息的文字段。防自回复依赖 `sender_profile.wxid`，在实际发送者缺失时保守跳过。收到“@客服”的文字不能证明原生 @，缺少 `mentioned_self` 的适配器会得到 `channel_mention_unavailable`。

### 3.2 投递去重与客户端能力

- 兼容客户端可以将稳定的原始消息 ID 放在 `Idempotency-Key` 请求头中。同一来源的聊天和 ASR 各自拥有独立的事件键；不同来源可以复用同一外部消息 ID。服务端在 RAG、模型和用量记录前登记聊天投递。相同键和内容只处理一次。常规 HTTP 重试能取回原来的成功响应；同一键换请求内容返回 409。
- 支持“空响应即跳过发送”的适配器可以显式发送 `X-SuperNova-No-Reply: 1`。已完成的重复聊天投递或未满足规则的消息返回 HTTP 204 和 `X-SuperNova-Channel-Result`。进行中的重复投递返回 409；长时间结果未明的投递返回 `idempotency_outcome_unknown`，避免重复触发外部服务。已完成的转写重试继续返回相同文字，供后续聊天使用。
- CustomModel 0.3.15 的聊天和转写请求均未附带稳定的消息 ID。两条相同文字可能是两次真实发言，服务端按两次请求处理。该版本需要 `choices[0].message.content` 为非空文字，过滤失败或 204 都可能在微信显示“模型暂时无法回复，请稍后重试。”使用该版时，静默规则应在客户端发起请求前执行。按原始消息去重并确认微信端只发送一次，还需要发送侧识别原始事件。
- 控制台“收到”统计已核验的直连聊天事件，“回复”统计返回了非空回复文本的独立事件。客户端没有微信送达回执。无原始事件 ID 的数据仅能证明 API 请求级结果。SILK 请求和聊天分别产生一笔对应阶段的 shadow 用量。

## 4. 当前不上传的字段

按照源文档，WeXTool 当前不上传：

- `self_wxid`（沿用 `account_wxid`，不新增别名）
- `avatar_url` 或头像文件
- 单独消息 ID、消息时间、消息类型
- 群名称、群成员完整列表
- `tenant_id`、`session_id`、`user_id`
- 原始微信 XML、媒体下载密钥、数据库解密密钥、本机绝对路径
- 完整历史聊天记录
- `temperature`、`max_tokens`、`top_p` 等生成参数

## 5. 对接验收

- 私聊文字：`user` 是对方会话标识，`account_wxid` 是当前登录微信账号。
- 群聊：不同成员发言时 `user` 保持群 ID，`sender_profile.wxid` 随实际发言人变化。
- 群 ID 含 `@chatroom` 时能够正常接收。
- 通用请求可省略 `sender_profile`；绑定账号启用防自回复时，缺少实际发送者可在控制台查看原因。
- 缺少 `account_wxid` 时不会沿用上一条消息的账号。
- 微信标签按名称接收，允许空数组，去重并清理控制字符。
- 图片/GIF：接受 content 数组和 Base64 Data URL，单条消息最多一个图片段，文件不超过 20 MiB。
- 多模态消息中的文字段可用于 RAG 检索。
- 不把 wxid、account_wxid、speaker、头像地址作为模型供应商自定义字段发送。
- 语音转写：验证 SILK multipart 上传、实际 WAV 解码、`text` 响应和后续人格回复，分别记录模拟和真机结果。
- 登录账号变化：同一联系人在不同登录微信下必须映射到不同 source_account_id。
