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

首个独立提交为 `10dab804bab938fd5fc913678dd467cafcae7f3a`。Phase 7 经 #50 合入后的集成提交为 `7c041599974f8a29cb2ae89090bea81728b06262`。同步时保留两条迁移链，增加 `0024_merge_phase7_channels`，其父版本分别为 `0021_merge_bot_runtime` 和 `0023_wecom_kf`。[PR #14 的 v1.0 契约](https://github.com/macbook2018/SuperNova/blob/b6238b092d2ac14660376a4a319d922e1dfc2422/docs/contracts/bot-runtime-v1.md) · [实际合入的 v1.1 契约](https://github.com/macbook2018/SuperNova/blob/7c041599974f8a29cb2ae89090bea81728b06262/docs/contracts/bot-runtime-v1.md)

| 起点 | PostgreSQL 16.2 升级检查 |
| --- | --- |
| 空库 | 所有迁移执行成功，`alembic_version` 只有合并后的 head。 |
| Phase 7 数据库 | 含机器人实例、租户、用户、成员及人格。升级后比较原记录，逐列一致。 |
| Phase 8 数据库 | 含专用 Key 和已有收发统计的微信渠道。升级后账号、密钥及计数逐列一致。 |

三条路径再次执行 `upgrade head` 均成功。同步后的后端全量 332 项通过；Ruff、Console 类型检查和生产构建、两条 Chromium 控制台流程及两份 Compose 配置校验均通过。

在单一迁移 head 上，实际启动本地 AstrBot v4.29.4、FastAPI 和 PostgreSQL。一个新租户的同一 Persona 收到运行时和 WeXTool 直连两路 HTTP 调用，每路重放一次。固定回复的本地 BYOK 模型共收到两次调用。数据库记录两笔各 11 token 的用量，分别归属实例和渠道账号；微信渠道计数为收 1、生成 1、失败 0。运行时系统事件重放返回 `duplicate: true`；使用直连账号上报运行时渠道事件返回 `403 runtime_channel_unbound`。运行时请求 ID 为 `10e72c88-d45a-4949-b50b-8945a5ac91a4`，直连请求 ID 为 `cfec37ef-cbc4-482b-ab1f-fcee1dfd3d9a`。本次使用本机 AstrBot 子进程和协议客户端，微信终端送达仍待总控排期。

## 共享 staging

总控按 7 → 8 → 5D 顺序部署。首次 Phase 7 阿里云发布在部署命令返回 126 后结束，修复工作由 #53 跟进。Phase 8 真机验收需登记实际部署 SHA、微信端收件数及服务端请求 ID。[Phase 7 部署日志](https://github.com/macbook2018/SuperNova/actions/runs/46821831605/job/143260011703) · [部署修复 #53](https://github.com/macbook2018/SuperNova/pull/53)

## 复核入口

- `apps/api/tests/test_channel_accounts.py` 和 `test_channel_gateway.py` 覆盖账号管理、权限、群规则和请求重放。
- `apps/api/tests/test_channel_media.py`、`test_channel_postgres.py` 和 `test_wecom_kf.py` 覆盖媒体、真实数据库并发、shadow 计量和客服收发。
- 配置、错误返回及计量口径见 [WeXTool 契约](contracts/third-party-chat-completions-v1.md)、[微信客服契约](contracts/wecom-kf-v1.md)和 [Phase 5D 渠道用量交接](contracts/channel-usage-phase-5d.md)。
