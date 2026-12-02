# Phase 8 微信渠道验收

2026 年 12 月 2 日，独立开发基线为 `ba0bd4241b6ed0ccd31afee068ce47db91146b2d`。本次交付 WeXTool 直连、租户渠道控制台和企业微信的「微信客服」一对一文字接入。同一登录账号在工作空间内只有一个接入模式。控制台可预留 AstrBot 托管绑定；启用托管微信需要另行接入传输适配器。

## 验收记录

| 场景 | 本地结果 | 在目标版本的 staging 或真机上待验证 |
| --- | --- | --- |
| 新租户首回 | Chromium 注册新租户，经 API 建立测试供应商及 Persona，在控制台创建专用 Key、绑定当前登录 wxid 并启用。模拟客户端经 HTTP 获得所选 Persona 的回复，界面收到 1 条、已生成 1 条。 | 由另一个微信发首条消息，观察终端实际回复及请求时间。 |
| 文本、表情、图片、语音 | 私聊文字、表情标签与图片段、普通图片经过聊天接口。原始 SILK 经真实解码器转为 WAV，模拟转写后继续请求聊天。控制台列出缺少的语音配置项。 | 需要 WeXTool 登录、支持视觉的人格和运行中的转写服务，逐项核对回复。 |
| 身份、权限及群策略 | 两个登录账号与同一联系人生成两个会话摘要。同一群中不同发言人归同一会话，白名单按当条发言人执行。验证跨租户拒绝、成员只读及按群配置。 | 需要两个登录微信、一个共同联系人和两位群成员。原生 @ 规则需要客户端上报对应标记。 |
| 暂停、重连与重放 | 验证直连暂停后的拒绝、重连后的新回复、稳定事件键的串行及并发重放、同键换内容的冲突、渠道用量归属和 shadow 账本。 | CustomModel 0.3.15 的聊天及转写请求缺少稳定事件键。此版本对空回复或被拦截消息会显示失败提示。终端去重和静默跳过需在兼容客户端复验。 |
| 微信客服 | 加密回调、跨租户绑定、游标续读、模型调用、带稳定 msgid 的发信重试、进程中断恢复、异步拒收均经模拟回归。支持客户单聊文字。 | 需要获授权的测试企业、客服账号、回调配置和外部客户微信。记录客户实际收到的条数。 |

## 数据库与跨阶段联调

本分支包含 `0021_channel_accounts → 0022_channel_gateway → 0023_wecom_kf`，父版本为集成基线的 `0020_persona_followup`。PostgreSQL 16 已验证从空库建库和从有租户数据的基线升级到上述单一 head。

[PR #14 的 v1.0 契约](https://github.com/macbook2018/SuperNova/blob/b6238b092d2ac14660376a4a319d922e1dfc2422/docs/contracts/bot-runtime-v1.md)定义了由服务端绑定的实例、人格和渠道配置。[Phase 7 候选 #50 的 v1.1 契约](https://github.com/macbook2018/SuperNova/blob/c09e7aa6756a8d08e09c3bec5244ececb21ec880/docs/contracts/bot-runtime-v1.md)另要求 `source_account_id`。WeXTool 直连使用独立的渠道专用 Key，沿用统一人格网关。待 Phase 7 合入后，同步实际集成 SHA，保留双方已发布的迁移，通过前向 merge revision 收敛分支，并分别验证空库、Phase 7 和 Phase 8 数据库升级。共用 staging 按 7 → 8 → 5D 顺序部署，由总控记录部署 SHA、真机请求和验收结果。

## 复核入口

- `apps/api/tests/test_channel_accounts.py` 和 `test_channel_gateway.py` 覆盖账号管理、权限、群规则和请求重放。
- `apps/api/tests/test_channel_media.py`、`test_channel_postgres.py` 和 `test_wecom_kf.py` 覆盖媒体、真实数据库并发、shadow 计量和客服收发。
- 配置、错误返回及计量口径见 [WeXTool 契约](contracts/third-party-chat-completions-v1.md)、[微信客服契约](contracts/wecom-kf-v1.md)和 [Phase 5D 渠道用量交接](contracts/channel-usage-phase-5d.md)。
