# 商户交易账单和发布验收

## 日终对账

在「订单管理 → 日终对账」选择渠道、商户和账单日。正式渠道使用北京时间，测试商户沿用 UTC。选择历史商户时，系统会先检查本渠道凭据是否属于该商户。每次执行保留独立报告、账单摘要及当时的匹配证据，旧报告和复核说明可以继续查看。

微信支付使用直连商户的 API v3 `GET /v3/bill/tradebill` 申请 ALL 账单，按签名下载链接获取文件并校验摘要。收款核对订单金额，退款核对申请退款金额。微信退款行按渠道受理日出账，行内保留账单所载退款状态。支付宝使用 `alipay.data.dataservice.bill.downloadurl.query` 申请 trade 业务账单，验证签名后通过 HTTPS 下载，读取业务明细 CSV。两者均按分比较订单、原交易、退款及账本分录。

账单未出、商户未配置、授权被拒、连接失败或账单校验失败都会留下状态。可在渠道出账或恢复后重新执行。「仅渠道有记录」也可能来自共用商户号的其他业务。可按差异类型筛选，再通过「查看本地订单」核实。复核说明只记录处理意见。需要退款时进入订单，按现有审核流程执行。

## 查单和权益冲突

支付宝主动查单使用 `alipay.trade.query`，按原始响应字节验签，再校验本地订单归属、商户订单号、交易流水、币种与金额。查单与回调均经租户、订单锁及原有幂等记账入口。商户查单权限和账单下载权限分别验收。

订单管理的「已收款、权益待处理」筛选包含待处理和部分退款的冲突款。已发放的订单显示权益周期；全部退回的冲突款可单独查找。退款始终绑定选中的原订单。正式商户的历史账单验收只读，在私有交接中记录汇总结果；公开 PR 仅使用脱敏样例。

## PR 验证与 Staging 观察

| 检查 | 受控用例 | 预期结果 |
| --- | --- | --- |
| 正式账单适配器 | 签名下载、GBK ZIP、微信 CSV、收款、跨日部分退款、重跑、单边流水、一分偏差、重复、未出账、权限和校验错误 | 两种渠道按商户和账单日核对。相同文件的匹配结果一致，账本与权益数量稳定 |
| 查单和回调 | 隔离密钥签名、迟到及重复通知、PostgreSQL 并发、等待、超时、错签、错商户和错金额 | 成功订单产生一笔收款和一份权益，失败响应保留可核实状态 |
| 跨渠道冲突 | 微信与支付宝分别支付同一周期，再对冲突款分两次原路退款 | 两笔收款均有凭证，仅正常订单关联有效权益；历史冲突可筛选 |
| 公网接口校验 | 本地受信任 HTTPS 服务首次中断后恢复、持续中断、缺路由、错方法、无效 OpenAPI、不受信任证书 | 首次中断重试通过；持续中断重试耗尽；接口定义和证书错误直接失败 |

下一次正常 Staging 发布时，先看工作流摘要中的部署 SHA、主机部署、公网接口验证三项。主机步骤日志应出现 `Deployment successful: <SHA>`。「Verify deployed billing routes」逐次输出 `public_check attempt=`，成功时输出四条 `public_route` 和最终的 `result=verified`。单次连接超时 5 秒、总超时 15 秒，临时错误最多尝试 3 次。遇到 `route_missing`、`method_mismatch`、`invalid_openapi` 或 `retries_exhausted`，公网检查失败。它只读取 `/openapi.json`，不创建订单或实际退款。

| HTTP 方法 | 路径 |
| --- | --- |
| GET | `/billing/plans` |
| POST | `/billing/orders` |
| POST | `/billing/orders/{order_id}/refunds` |
| GET | `/admin/billing/payment-reconciliations` |

参考文档：[微信交易账单字段](https://pay.wechatpay.cn/doc/v3/merchant/4013071246) · [微信账单下载](https://pay.wechatpay.cn/doc/v3/merchant/4012791868) · [支付宝账单下载地址](https://developer.alibaba.com/docs/doc.htm?articleId=1054&docType=4&treeId=180) · [支付宝交易查询](https://aipay.alipay.com/docs/subscribe/api-list/other-basic-interfaces/alipay-trade-query.html)
