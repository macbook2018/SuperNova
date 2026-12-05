# 客服会话接口 v1

本分支维护会话、消息、租户留存设置和渠道服务凭据的表及迁移。个人微信网关和网页客服共用会话归属、历史与上下文。网页适配器使用下列来源与投递接口。下列路径相对于 SuperNova API 根路径，时间使用带时区的 ISO 8601。

## 启用与身份

工作空间所有者以控制台 Bearer JWT 调用 `PUT /inbox/settings`，例如 `{"enabled":true,"retention_days":30}`。默认关闭，首次启用后才记录新消息。保留天数范围 1 至 365。现有计量记录不用于恢复原文。成员可查询和处理本租户会话，所有者可删除会话和管理设置。所有列表使用 `page`（从 1 开始）和 `page_size`（1 至 100），响应为 `{"items":[],"total":0}`。

个人微信沿用现有 URL、API Key 和人格 ID，网关核验登录微信、专用密钥、人格和租户。分区键为租户、平台、来源账号或站点 UUID、外部会话 ID。群 ID 作为会话，发送者另存。可选的 `message_id` 或 `Idempotency-Key` 用于重放。两者都缺少时每次是新的发言。语音在现有转写完成后的聊天请求中入库。

网页后端验证访客的站点会话后再调用下列接口。服务端持有专用来源令牌，不下发给浏览器。所有者通过 `POST /inbox/sources` 创建或轮换令牌。网页示例为 `{"platform":"web","source_id":"c6bbb989-97e7-4cc5-8388-0b58a4a26021","name":"官网客服"}`，其中 source_id 是该租户站点的稳定 UUID。返回 secret 仅显示一次。服务端从凭据导出租户、平台和来源。请求体不能覆盖这些值。

## 渠道消息与投递

以下示例可在持有来源令牌的适配器中运行。变量 API、SOURCE_TOKEN 和外部会话 visitor-17 均为示例。写入成功返回 id（消息 UUID）、conversation_id 和 delivery。重放同一来源、会话、角色和稳定键返回原消息。相同键换内容返回 409。

```sh
curl -sS "$API/inbox/channel/messages" -H "Authorization: Bearer $SOURCE_TOKEN" \
  -H 'Content-Type: application/json' -d '{
    "external_id":"visitor-17","kind":"private","role":"customer","sender_id":"visitor-17",
    "sender_name":"小林","text":"本次预算是 3800 元","event_id":"msg-101"}'
```

保存上一步的 id 为 INBOUND。模型生成结束时，适配器排队一条回复并保存返回的 id 为 OUTBOUND。生成开始至发送之间发生过转人工时，该回复会被拦截。

```sh
curl -sS "$API/inbox/channel/messages" -H "Authorization: Bearer $SOURCE_TOKEN" \
  -H 'Content-Type: application/json' -d "{
    \"external_id\":\"visitor-17\",\"kind\":\"private\",\"role\":\"assistant\",\"sender_id\":\"bot\",
    \"text\":\"已记下您的预算。\",\"event_id\":\"reply-101\",\"reply_to\":\"$INBOUND\"}"
curl -sS -X POST "$API/inbox/channel/messages/$OUTBOUND/release" \
  -H "Authorization: Bearer $SOURCE_TOKEN"
```

网页最终投递时调用 release，成功返回 text 和消息 ID，浏览器按 ID 去重。请在实际交付边界执行，不要提前领取再异步发信。对已取得渠道回执的消息可调用 `PATCH /inbox/channel/messages/{id}/delivery`，例如 `{"delivery":"accepted"}` 或 `{"delivery":"failed"}`。人工回复用同一写入接口、`role:"human"`、真实接待人员的 sender_id 和渠道消息 ID。received 为已接收，pending 为待发送，released 为已交给适配器，accepted 为渠道已接受，failed 为投递失败，suppressed 为人工接待等原因拦截。个人微信只显示 gateway_returned（网关已返回）。

## 客服工作台

以下查询和操作需要当前租户成员的控制台 JWT。

| 请求 | 用途 |
| --- | --- |
| GET /inbox/conversations?platform=wechat&keyword=预算&kind=private&page=1&page_size=20 | 按渠道查询会话，支持搜索和分页。platform 可选 wechat 或 web，省略时返回全部渠道。可同时传 source_id、updated_from、updated_to、state、unread |
| GET /inbox/sources?platform=web | 获取对应渠道的来源账号或站点，供列表筛选 |
| GET /inbox/conversations/{id}/messages?page=1&page_size=50 | 第 1 页为最近一页，每页内按发言顺序，含角色、发言人、时间、文本及实际投递状态 |
| POST /inbox/conversations/{id}/read | 标记已读 |
| POST /inbox/conversations/{id}/handoff | 转待人工，立即阻止待发 AI 回复 |
| POST /inbox/conversations/{id}/claim | 当前登录成员接手，另一人同时或随后接手得到 409 |
| POST /inbox/conversations/{id}/close | 负责人或所有者结束接待。下次客户主动发言重新打开 |
| DELETE /inbox/conversations/{id} | 所有者删除原文和会话。之后的新发言另起记录 |
| POST /inbox/conversations/bulk-delete | 所有者按渠道批量删除会话及消息，沿用单条删除的重放缓存清理逻辑 |

批量删除请求示例为 `{"platform":"web","conversation_ids":["11111111-1111-4111-8111-111111111111","22222222-2222-4222-8222-222222222222"]}`。每次提交 1 至 100 个 ID，重复 ID 只计一次。服务端先核对全部 ID 均属于当前租户和指定渠道，再在一个事务内删除。任一 ID 无法匹配时整批返回 404。成功响应为 `{"deleted_count":2}`。

渠道端也可用来源令牌调用 `POST /inbox/channel/conversations/{id}/handoff`。外部站点的访问者不能自行指定其他会话。记录未启用时，适配器写入返回 409，个人微信仍正常调用。越租户、越来源查询返回 404。抢单和最终发送使用数据库会话行锁串行化。过期、已删除、未发出或失败的回复不能成为后续模型的上下文。

## 网页服务端直接使用 SuperNova 人格

网页适配器可在客户消息入库后调用下面的接口。站点令牌限定来源，额外的通用 SuperNova API Key 必须属于同租户。网关读取所属会话历史、调用人格知识库和模型、计量并排队回复。响应只含消息回执。重复请求复用同一轮计量和回执，在最终面向访客的请求中 release 后才取到文字。

```sh
curl -sS "$API/inbox/channel/messages/$INBOUND/generate" -H "Authorization: Bearer $SOURCE_TOKEN" \
  -H "X-SuperNova-API-Key: $GATEWAY_KEY" -H 'Content-Type: application/json' \
  -d '{"model":"customer-support"}'
curl -sS "$API/inbox/channel/conversations/$CONVERSATION/messages?external_id=visitor-17" \
  -H "Authorization: Bearer $SOURCE_TOKEN"
```

访客历史接口核对来源和 external_id，并且只返回已收到或已实际交给渠道的消息。成员查看工作台历史可以看到被拦截和失败的投递。接手接口以 JWT 里的成员身份为负责人，响应示例为 `{"state":"human","assignee_id":"成员 UUID"}`，竞争失败返回 409 和 `claim_conflict`。调用 read 时可传 `?through_seq=12`，只把已经显示到的序号标为已读。

## 历史、计量与投递约定

- 已启用记录的已核验渠道以数据库内仍可见的问答为准。网关保留本次请求的指令和当前问题，按原角色加载最近最多 8 轮。在调用知识库前计算窗口，知识片段加入后再按模型窗口与回答预留量核算一次。人工回复用 assistant 角色，未发送、被拦截和失败的答复不进入历史。通用 OpenAI 客户端继续自行携带 messages。
- 相同消息处理中可返回 409 和 `idempotency_in_progress`。完成后重试复用原响应。已删除或过期的个人微信原回复重试返回 410。网页的来源消息擦除后仅保留去重摘要。同一事件的重投不会恢复原文，新的事件 ID 仍可正常发言。人工接手后实际已生成的模型用量仍按供应商用量结算。网页使用客户入站所在接待阶段作为发信条件，即使结束后重新打开会话，旧阶段排队的回复也会失效。
- 工作台只读既有记录。过期内容立即从列表、详情和上下文排除，后台每小时清理，缩短保留期与删除会话会清理相关原文及对应计量重放缓存。用量、金额及流水保留。

## AstrBot 只读来源

已授权且保存历史的 v4.29.4 实例可用服务端 data scope 凭据查询。控制台只接收已核验的会话条目及其详情。远端列表为 GET /api/v1/conversations。详情为 GET /api/v1/conversations/{cid}?user_id={UMO}。本地轻量运行时默认零留存。直连渠道使用上述本地消息表。

历史实例由服务端登记。每个地址对应一个租户专用的持久化实例和具有 data scope 的令牌，在 SUPERNOVA_PLATFORM_CREDENTIALS_JSON 中保存令牌引用。SUPERNOVA_INBOX_ASTRBOT_SOURCES_JSON 示例见下。控制台不提交远端地址或密钥。服务端核对当前租户、实例记录及登记，再从列表核验 cid 和 UMO 的组合，校验详情返回值。接口为 GET /inbox/astrbot/instances、GET /inbox/astrbot/{instance_id}/conversations 及 GET /inbox/astrbot/{instance_id}/history?cid=…&user_id=…。仅显示有授权的来源。

```json
{"11111111-1111-4111-8111-111111111111":{"tenant_id":"22222222-2222-4222-8222-222222222222","url":"https://archive.example.test","credential_ref":"astrbot-archive-data"}}
```
