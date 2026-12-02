# Phase 5D 测试订单与对账

基线为集成分支 `feat/phase-6-knowledge-base-rag` 的 `ba0bd4241b6ed0ccd31afee068ce47db91146b2d`。本次在独立 PostgreSQL 16 数据库上完成 HTTP 验收，支付渠道为服务端签名模拟器，模型上游返回固定测试用量。正式渠道测试商户、真实微信调用、阿里云跨阶段联调和小额实单分别验收。

## 一笔已完成的订单

2026-12-02 UTC，订单 `7953c8d5-aeea-4e21-bc35-2f60aa71dafa` 购买 99.00 元月套餐。测试商户先记录到账，应用通过主动查单确认；晚到的同一回调再次验签，只保留一份权益。下表金额以人民币元显示，JSON 凭证中的金额以分保存。

| 节点 | 证据 | 结果 |
| --- | --- | --- |
| 付款 | 商户流水 `sim-pay-7953c8d5aeea4e21bc352f60aa71dafa`，账本 `15dfde00-48a2-4f31-a8ae-20e3a9d3886e` | 收款 99.00，认领一个订阅周期 |
| 人格请求 | 预留 `4dc61a89-0ecd-4664-8ce9-7cee717134fd`，用量 `14f2a888-c68d-4e96-a922-bd94ad3732cc` | 同一幂等键重放，上游调用 1 次。BYOK 共 11 Token，平台模型费 0.00 |
| 发票申请 | `8e9918dd-af46-495d-9967-019ac7ab52c6` | 保留申请时的金额及退款后的可开票金额，供财务核对 |
| 部分退款 | 退款 `385af8a2-b4cf-4ed8-93eb-e6e4ac99b75c`，冲正 `8a02ad39-970e-40c5-bec2-f0bbe29967f4` | 退 33.00，当期权益继续可用 |
| 退清余额 | 退款 `9c55ebd2-412c-4231-90d0-e9750f565bd1`，冲正 `afdada30-edec-4510-a363-8baa59a70b3c` | 退 66.00，撤销该笔订单的权益。每笔冲正关联原付款分录 |
| 日终对账 | `32396813-b647-4312-b57c-90388400483a` | 渠道与本地各 3 笔，收款、退款各 99.00，净收 0.00，差异 0 笔。三笔交易各自借贷平衡 |

测试租户的充值钱包期末余额为 0。套餐价款直接记入订阅科目。完整样本包含套餐版本、订阅 ID、用量事件、退款渠道流水、各组分录和双方汇总。[PostgreSQL 测试凭证 JSON](acceptance/phase-5d-simulator-receipt.json)

## 业务规则

- 创建订单时保存已发布套餐的版本、币种、最小单位精度和价格。销售时间采用含时区的开始时间和排他结束时间。钱包与同币种套餐共用最小货币单位。
- 首购确认后开通。续费、升级和降级按所选套餐的整期价格购买下一周期，接在最后一个已付周期之后。取消作用于期末。部分退款保留该期权益，退清后撤销该订单对应周期。用户主动下单续费。
- 充值进入租户同币种测试钱包。退款申请预留可退金额，核对已付、已退、待退款与用量预留，再由验签或查单完成冲正。前端只提交指令。
- 超额结算要求模拟商户、部署侧开关与生效时间、测试订阅、租户对具体资源的授权和周期上限全部满足。沿用 Phase 5C 的请求幂等、SSE 重放保护与 unknown 核对。历史 shadow 用量继续展示为试算，知识库沿用原有用量归属。
- UTC 日终报告按支付或退款各自的渠道交易日出具，分别核对币种、金额、方向和原交易。重跑生成新报告，保留旧差异、复核人和说明。租户账单只展示本租户的明细，财务读写沿用平台权限。

## 复验

在独立测试库配置 `SUPERNOVA_DATABASE_URL`，安装 `apps/api[dev]`。PostgreSQL 需可安装 vector 和 pg_trgm 扩展。以下命令在仓库根目录运行，凭证用例向 stdout 写出带新 UUID 的 `PHASE5D_RECEIPT`。

```sh
python -m alembic -c apps/api/alembic.ini heads
python -m alembic -c apps/api/alembic.ini upgrade head
python -m pytest -c apps/api/pyproject.toml -s apps/api/tests/test_phase5d_flow.py
python -m pytest -c apps/api/pyproject.toml apps/api/tests
npm run build --prefix apps/console
```

实测空库和已应用 `0020_persona_followup` 的库分别升级到 `0023_payment_finance`，Alembic 返回一个 head。升级前放入一笔历史 JPY shadow 交易；升级后仍为原交易的 -73、+73 两条分录，JPY 套餐精度为 0，原售价 2100。升级没有为该租户创建支付订单。

Phase 7 集成提交 `7c041599974f8a29cb2ae89090bea81728b06262` 已同步。合并迁移 `0024_merge_finance_runtime` 的两个父版本分别为 `0023_payment_finance` 和 `0021_merge_bot_runtime`。PostgreSQL 空库、上述两个单头版本均已实际向前升级，当前只有一个 head。Phase 8 合入后再复验。

## 暂停、恢复及总控交接

1. 暂停新增超额时关闭 `SUPERNOVA_BILLING_SANDBOX_OVERAGE_ENABLED`，使配置在所有 API 副本生效。要暂停整个测试商户，同时关闭 `SUPERNOVA_PAYMENT_SIMULATOR_ENABLED`。保留数据库、支付通知、预留、发票申请及对账历史。
2. 用租户账单、未决预留、已有渠道流水和最近一份对账报告核对切换边界。记录待查订单、待退金额和 unknown 用量，等待可信结果。恢复时使用相同测试商户标识和部署密钥，查单或重送原签名事件，按原交易日重跑对账。
3. 如需恢复测试超额，设定新的含时区生效时间 `SUPERNOVA_BILLING_SANDBOX_OVERAGE_EFFECTIVE_AT`，再打开超额开关。复核租户预算与授权资源，验证新请求、旧请求重放及待核对预留。历史 shadow 分录不转应收。操作回退优先关开关，保留账本。
4. Phase 8 合入集成分支后记录新 SHA、同步本分支、检查单一 head，并在空库及上一阶段版本副本上复跑迁移和订单全流程。共用 staging 由总控按 **7 → 8 → 5D** 串行部署。
5. 正式渠道选用支付宝电脑网站支付和微信 Native。服务器使用部署密钥，渠道参数按商户模式确认。支付宝使用独立沙箱应用联调；正式渠道小额收款、退款及出账后的对账需另行确认商户、价格、生效时间和租户范围。详见[商户参数和离线检查](runbooks/merchant-payment-credentials.md)。
