# Phase 7 阿里云双租户 API 与控制台验收

2026 年 12 月 2 日，阿里云 staging。使用服务器现有模型配置，两个独立租户通过 API 和控制台分别启动 AstrBot，均收到绑定人格的真实平台模型回复和各自的知识库引用。主机 API 验收退出码为 `3`，专用 BYOK 凭据缺失。

| 版本与证据 | 记录 |
| --- | --- |
| 实际部署 | `7c041599974f8a29cb2ae89090bea81728b06262`。主机成功版本标记、正在运行的 API、Console、Runtime Manager 镜像和测试实例的 AstrBot 镜像均已核对。 |
| 应用变更 | [Phase 7 PR #50](https://github.com/macbook2018/SuperNova/pull/50)。[集成 CI](https://github.com/macbook2018/SuperNova/actions/runs/46821831605) 的 306 项后端测试及构建通过。该运行的自动部署步骤返回 126。随后管理员按同一运行发布的三个镜像摘要完成部署。 |
| 验收脚本 | [提交 `e64f644d`](https://github.com/macbook2018/SuperNova/blob/e64f644d2efc9c18010f94fbb1d4d81e9217da12/deploy/scripts/accept-phase7.py)。SHA256 `b71ece708ed508b5a69b33fc26dfc89898b929d9a3415dd335fbad8b9d8aa3df`。修复系统 Python 3.6.8 调用子进程的参数后，仅重跑验收。[兼容修复 CI](https://github.com/macbook2018/SuperNova/actions/runs/46828593340) |
| 现场回执 | 主机目录 `/opt/supernova-staging/backups/phase7-api-retry-jOMQoxfY/` 下的 `acceptance.jsonl` 与 `acceptance.exit`。 |

| 测试租户 | 模型来源 | 脱敏请求 ID | 人格与已发布引用 | 相同请求重放后的用量记录数 |
| --- | --- | --- | --- | --- |
| A | 平台 | `3c021295…` | 通过 | 1 |
| B | 平台 | `9313d0ff…` | 通过 | 1 |

两次请求分别记录了 `api_requests`、`platform_input_tokens`、`platform_model_requests` 和 `platform_output_tokens` 四类影子计量事件。按租户、实例、人格和请求 ID 核对归属，同键重放返回相同回复与引用，未产生实际扣款。

两个实例的资源限制和隔离检查通过，跨租户读取状态和发起对话均被拒绝。Runtime Manager 重启后恢复管理，实例停止、启动、重启和凭据轮换通过。删除实例后，容器、实例目录和专用网络清理完成，仍在有效期内的旧凭据被拒绝。

## 已部署控制台的浏览器实测

两个不同的既有 QA 账号分别登录 `bot.siyubot.com`，在「机器人实例」创建实例，绑定各自的 `Phase 7 QA` 人格并启动。两次均观察到运行状态和心跳，随后在测试对话中询问同一个封签问题，题干未包含答案。

| QA 租户 | 用量页时间（北京时间） | 人格标记核对 | 与本租户文档原文核对 | 页面引用 | 平台模型调用 |
| --- | --- | --- | --- | --- | --- |
| A | 15:28:34 | 匹配 | 编号一致 | `Phase 7 QA · phase7-qa.txt` | `deepseek-flash`，成功，332 Token |
| B | 16:08:55 | 匹配 | 编号一致 | `Phase 7 QA · phase7-qa.txt` | `deepseek-flash`，成功，350 Token |

逐一打开对应租户的人格配置和引用文档切片，分别核对了人格标记与封签编号。两个租户使用同名测试文档，原文中的编号不同。两条回复均只含本租户的标记和编号。用量页时间和 Token 数对应上表的两次浏览器调用，前文脱敏请求 ID 和同键重放结果对应较早的 API 测试。

主机随后按两个浏览器测试实例的完整 UUID 查询 `bot_instances` 和 `usage_records`。两条用量记录的 Token 总数均与各自控制台一致。

| QA 租户 | 浏览器请求 ID（前八位） | 用量记录数 | Token 总数 | 查询时的实例状态 |
| --- | --- | --- | --- | --- |
| A | `4f38dbe4…` | 1 | 332 | 实例记录已删除，历史用量仍可查 |
| B | `84852de4…` | 1 | 350 | 实例记录仍在，控制台已确认停止 |

完成上述查询后，操作人确认删除 B 的临时实例。控制台接受了该实例的删除命令。重新加载页面并核对仍为 B 的 QA 账号后，「我的实例」显示为空；「用量记录」仍显示 16:08:55 的平台模型调用，共 350 Token。至此，A 的删除由主机查询确认，B 的删除由其租户控制台复核。

浏览器验收记录的是当时线上页面行为。API 验收时主机已核实 `7c041599` 的镜像摘要，浏览器页面本身不展示运行镜像 SHA。

## 交接给 Phase 8

渠道适配器可沿用此部署提交的运行时契约 v1.1.0。用 `platforms[]` 取得绑定信息，`channel_account_id` 标识渠道绑定，`source_account_id` 标识当前登录来源账号。渠道事件携带该实例下有效的绑定，按相同事件 ID 与相同内容重试应只接收一次。微信实机首回属于 Phase 8 的联调项。[运行时契约](https://github.com/macbook2018/SuperNova/blob/7c041599974f8a29cb2ae89090bea81728b06262/docs/contracts/bot-runtime-v1.md) · [Phase 8 PR #52](https://github.com/macbook2018/SuperNova/pull/52)
