# 客服会话接口 v1

本分支维护会话、消息、租户留存设置和渠道服务凭据的表及迁移。网页客服和企业微信复用同一套写入、历史和接待状态。下列路径相对于 SuperNova API 根路径，时间使用带时区的 ISO 8601。

## 启用与身份

工作空间所有者以控制台 Bearer JWT 调用 `PUT /inbox/settings`，例如 `{"enabled":true,"retention_days":30}`。默认关闭，首次启用后才记录新消息；保留天数范围 1 至 365。现有计量记录不用于恢复原文。成员可查询和处理本租户会话，所有者可删除会话和管理设置。所有列表使用 `page`（从 1 开始）和 `page_size`（1 至 100），响应为 `{"items":[],"total":0}`。

个人微信沿用现有 URL、API Key 和人格 ID，网关核验登录微信、专用密钥、人格和租户。分区键为租户、平台、来源账号或站点 UUID、外部会话 ID。群 ID 作为会话，发送者另存。可选的 `message_id` 或 `Idempotency-Key` 用于重放；两者都缺少时每次是新的发言。语音在现有转写完成后的聊天请求中入库。

网页后端验证访问者的站点会话，企微后端验证渠道回调后，再调用下列接口。服务端持有专用来源令牌，不下发给浏览器。所有者通过 `POST /inbox/sources` 创建或轮换令牌。网页示例为 `{"platform":"web","source_id":"c6bbb989-97e7-4cc5-8388-0b58a4a26021","name":"官网客服"}`，其中 source_id 是该租户站点的稳定 UUID。企微使用 `platform:"wecom_kf"` 和已有渠道的 source_account_id。返回 secret 仅显示一次。服务端从凭据导出租户、平台和来源；请求体不能覆盖这些值。内置企微 worker 直接复用相同服务。

## 渠道消息与投递

以下示例可在持有来源令牌的适配器中运行。变量 API、SOURCE_TOKEN 和外部会话 visitor-17 均为示例。写入成功返回 id（消息 UUID）、conversation_id 和 delivery。重放同一来源、会话、角色和稳定键返回原消息；相同键换内容返回 409。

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

网页最终投递时调用 release，成功返回 text 和消息 ID，浏览器按 ID 去重。请在实际交付边界执行，不要提前领取再异步发信。内置企微在同一会话锁内检查接待状态并调用 send_msg。对已取得渠道回执的消息可调用 `PATCH /inbox/channel/messages/{id}/delivery`，例如 `{"delivery":"accepted"}` 或 `{"delivery":"failed"}`。人工回复用同一写入接口、`role:"human"`、真实接待人员的 sender_id 和渠道消息 ID。received 为已接收，pending 为待发送，released 为已交给适配器，accepted 为渠道已接受，failed 为投递失败，suppressed 为人工接待等原因拦截。个人微信只显示 gateway_returned（网关已返回）。

## 客服工作台

以下查询和操作需要当前租户成员的控制台 JWT。

| 请求 | 用途 |
| --- | --- |
| GET /inbox/conversations?keyword=预算&kind=private&page=1&page_size=20 | 按会话标识、发言人或正文搜索；可同时传 source_id、updated_from、updated_to、state、unread |
| GET /inbox/conversations/{id}/messages?page=1&page_size=50 | 第 1 页为最近一页，每页内按发言顺序，含角色、发言人、时间、文本及实际投递状态 |
| POST /inbox/conversations/{id}/read | 标记已读 |
| POST /inbox/conversations/{id}/handoff | 转待人工，立即阻止待发 AI 回复 |
| POST /inbox/conversations/{id}/claim | 当前登录成员接手，另一人同时或随后接手得到 409 |
| POST /inbox/conversations/{id}/close | 负责人或所有者结束接待；下次客户主动发言重新打开 |
| DELETE /inbox/conversations/{id} | 所有者删除原文和会话；之后的新发言另起记录 |

渠道端也可用来源令牌调用 `POST /inbox/channel/conversations/{id}/handoff`。外部站点的访问者不能自行指定其他会话。记录未启用时，适配器写入返回 409，个人微信仍正常调用。越租户、越来源查询返回 404。抢单和最终发送使用数据库会话行锁串行化。过期、已删除、未发出或失败的回复不能成为后续模型的上下文。

## AstrBot 只读来源

已授权且保存历史的 v4.29.4 实例可用服务端 data scope 凭据查询。控制台只接收已核验的会话条目及其详情。远端列表为 GET /api/v1/conversations；详情为 GET /api/v1/conversations/{cid}?user_id={UMO}。本地轻量运行时默认零留存。直连渠道使用上述本地消息表。
