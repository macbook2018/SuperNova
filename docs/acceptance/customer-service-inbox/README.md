# 客服会话验收 · 2026-12-04

工作分支 `feat/customer-service-inbox` 基于 `feat/phase-6-knowledge-base-rag` 的 `e7add5e511c4817ab515ccfb95f45f2c9e9efaf9`。以下数据来自隔离的本地测试租户。Staging 由总控发布。

## 两条单消息请求与坐席回看

通过正式的 `/v1/chat/completions` 入口发送 WeXTool 格式的两个独立请求。每个请求只有一条 user 消息，使用同一把绑定密钥、同一登录微信和人格。在第一次响应后终止 API 进程，再启动新进程连接原 PostgreSQL 16.2 数据库。模型为本地 CPU 运行的 Qwen2.5-0.5B-Instruct Q4_K_M，记录模型 HTTP 入口实际收到的 messages。

| 操作 | 核对结果 |
| --- | --- |
| 客户发送「本次预算是 3800 元」 | 模型回复「好的，陈女士。预算是3800元。」 |
| 重启 API 后发送「我刚才说的预算是多少？」 | 模型输入依次为 system、客户预算、上一轮 AI 答复、本轮问题。实际回复「您刚才说的预算是3800元。」 |
| 重试第二条稳定消息 ID | 返回相同响应。前两轮合计 2 次模型调用、2 条用量记录、4 条可见消息 |
| Chrome 刷新控制台并打开原会话 | 4 条消息可回看。个人微信回复显示「网关已返回」 |
| 换联系人 | 模型仅收到 system 与本轮问题，回复「尚未提供」 |
| 保持联系人、更换登录微信 | 模型仅收到 system 与本轮问题，回复「尚未提供」 |
| 另一租户使用相同登录 wxid、相同联系人及人格 slug | 模型仅收到 system 与本轮问题，回复「对不起，我无法提供预算信息。」 |
| 删除原会话再问预算 | 模型仅收到 system 与本轮问题，回复「尚未提供」 |

该验收通过 HTTP 构造个人微信请求。微信客户端与真实用户间的末端投递仍以客户端可提供的回执为准。

[查看逐轮问答截图](conversation.png) · [查看待人工工作台截图](handoff.png)

## 企业微信、网页与并发

- 网页后端持来源令牌写入客户消息，使用同租户网关密钥生成 AI 回复，最终投递时 release。测试覆盖相同事件重放、跨来源凭据拒绝、人工转接、已结束后重新打开、过期回复拦截和擦除后的旧事件重投。
- 两个 PostgreSQL 连接同时为不同成员接手同一会话，一个成功，另一个得到 409。Chrome 验证负责人显示、接手操作、未读消除和刷新定位。
- 企微测试使用官方接口响应替身，覆盖生成中接手、生成后发送前接手、查询到官方人工接待状态、origin=5 人工文字、发送重投和异步失败回执。此轮未使用真实企业微信账号与客户互发消息。
- RAG 回归中，第二个单条请求「那运费呢？」进入模型前，检索已拿到上一轮的「专业版能退货吗？」。上下文读取不产生模型调用。另测客户端重复附历史、保留期缩短后再延长、8 轮上限、Token 裁剪、同文两发和群成员署名。

## AstrBot 验证

| 环境 | 结果 |
| --- | --- |
| 模拟上游 | 通过列表与详情授权测试。其它租户不发起远端请求。cid 或 UMO 不匹配时返回 404。覆盖序列化 JSON 和结构化文字消息 |
| 真实隔离实例 | 从上游 v4.29.4 标签 `61335414433db721b3f7ecc93f90deafe0a59d78` 启动原版 AstrBot 进程，使用 SQLite 持久会话和 data scope API Key。通过 SuperNova 的实例授权映射发起实际 HTTP GET，列表返回 1 个测试会话，详情返回 2 条原文。替换 UMO 后返回 404 |
| 现有部署 | 验收使用独立实例，未访问客户实例。默认轻量运行时继续使用原有零留存模式 |

## 迁移与回归

| 检查 | 结果 |
| --- | --- |
| Alembic | 唯一 head 为 `0032_customer_inbox`。空库直接升级成功。先迁到 `0031_trial_token_budget` 并写入租户的数据库也升级成功 |
| 带历史数据的旧库副本 | 升级前后均为 3 个租户、9 条渠道收件记录、9 条用量记录、9 条计量预留。升级后历史消息为 0，旧收件记录无对话原文关联 |
| API | Python 3.12 和 PostgreSQL 16.2，完整 pytest 492 项通过。Ruff 通过 |
| 控制台 | Vue 类型检查和 Vite 生产构建通过。15 项 Chrome 交互测试全部通过，包含会话回看与可选历史来源故障时的主页面回归 |

可在项目根目录设置测试 PostgreSQL 的 SUPERNOVA_DATABASE_URL，运行以下命令复验。

```sh
pytest -c apps/api/pyproject.toml apps/api/tests
ruff check --config apps/api/pyproject.toml apps/api/app apps/api/tests apps/api/migrations
alembic -c apps/api/alembic.ini heads
alembic -c apps/api/alembic.ini upgrade head
npm run build --prefix apps/console
CHROME_BIN="$(command -v google-chrome)" npm run test:runtime --prefix apps/console
```

[客服会话接口契约](../../contracts/customer-service-conversations-v1.md)
