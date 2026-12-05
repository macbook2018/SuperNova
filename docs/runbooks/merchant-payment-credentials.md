# 支付宝与微信支付商户参数

SuperNova 由平台统一收取套餐费和充值款。PC 控制台选用支付宝电脑网站支付（普通公钥、RSA2）和普通直连商户的微信 Native 支付（APIv3、微信支付公钥验签）。生产收款方与支付权限在正式渠道联调时核实。已指定回调域名 `https://api.siyubot.com`，完整回调路径在接入订单路由时发布。

## 本地检查

在部署的 API 环境中，用运行 API 的账户挂载该商户当前有效的密钥文件。文件读权限仅授予需要它的账户。下列变量名供本地检查命令读取。标为文件的变量只填只读挂载路径。标识符、密钥和证书文件均留在部署环境；不要写入仓库、PR、命令行参数或聊天。密钥文件使用 PEM，APIv3 密钥文件使用纯文本。

| 检查项 | 环境变量 | 取值来源 |
| --- | --- | --- |
| 支付宝环境 | `SUPERNOVA_ALIPAY_ENVIRONMENT` | `sandbox` 或 `production`，整套参数必须来自同一环境 |
| 应用、卖家身份 | `SUPERNOVA_ALIPAY_APP_ID`、`SUPERNOVA_ALIPAY_SELLER_ID` | 应用详情中的 APPID、实际收款商户的 PID |
| 应用私钥、公钥 | `SUPERNOVA_ALIPAY_PRIVATE_KEY_FILE`、`SUPERNOVA_ALIPAY_APP_PUBLIC_KEY_FILE` | 服务端新私钥及已上传到该支付宝应用的对应公钥。本地检查会比对两者 |
| 支付宝公钥 | `SUPERNOVA_ALIPAY_PUBLIC_KEY_FILE` | 支付宝开放平台为该应用显示的**支付宝公钥**，用于验签 |
| 微信收款主体 | `SUPERNOVA_WECHAT_MCH_ID`、`SUPERNOVA_WECHAT_APP_ID` | 普通直连商户号、已完成绑定的认证应用 AppID |
| 微信商户证书、私钥 | `SUPERNOVA_WECHAT_MERCHANT_CERT_FILE`、`SUPERNOVA_WECHAT_MERCHANT_PRIVATE_KEY_FILE` | 商户 API 证书及对应私钥。程序读取证书的序列号并检查有效期 |
| 微信支付公钥 | `SUPERNOVA_WECHAT_PAY_PUBLIC_KEY_ID`、`SUPERNOVA_WECHAT_PAY_PUBLIC_KEY_FILE` | 商户后台所列微信支付公钥 ID、该 ID 对应的公钥文件 |
| 微信回调解密密钥 | `SUPERNOVA_WECHAT_API_V3_KEY_FILE` | 商户后台「APIv3 密钥」，32 字节。旧站使用 APIv2 时须按密钥类型分别管理 |

```sh
python -m app.billing.merchant_preflight alipay
python -m app.billing.merchant_preflight wechat-direct
```

返回码 0 表示本地参数通过检查。工具在本进程读取文件、解析密钥，不打印密钥、不发送网络请求、不更新订单。商户权限、支付宝后台实际登记的公钥、微信商户号与 AppID 的绑定、回调可达性均需在后续渠道联调中验证。

## 联调顺序

1. 怀疑凭据泄露时，支付宝使用新 RSA2 密钥对，在开放平台登记新的应用公钥，并同步切换使用该应用的服务端私钥。微信分别管理 V2 和 V3 密钥，轮换受影响的那一项并更新使用该项的旧站。复核相应时段的订单、退款与商户操作记录。
2. 支付宝沙箱使用独立沙箱应用、沙箱收款方和沙箱签名材料。正式应用对应正式网关。微信先用本地生成的证书和测试报文覆盖签名、验签、报文解密和订单校验。
3. 确认收款商户、回调公网 HTTPS 域名和测试租户。在支付驱动、资金账本、查单和账单导入完成集成后，由总控安排联调。微信 Native 与支付宝正式交易都涉及真实资金，使用负责人单独授权的单笔金额、退款金额和时间窗口。正式渠道按各自账单营业日核对。
4. 当前客户下单入口仍连接 Phase 5D 模拟器。上述命令和离线协议测试均不会开启真实收款。联调结果分别记录模拟、官方沙箱和授权实单的渠道订单号及对账证据。

[支付宝电脑网站支付接入](https://developer.alibaba.com/docs/doc.htm?articleId=105899&docType=1&treeId=270) · [微信 Native 接入准备](https://pay.wechatpay.cn/doc/v3/merchant/4015614538) · [微信开发必要参数](https://pay.wechatpay.cn/doc/v3/merchant/4013070756) · [配置 APIv3 密钥](https://pay.wechatpay.cn/doc/v3/merchant/4012072195)

## SuperNova 微信 Native 扫码收款

默认关闭正式收款。准备启用时，将以下文件放在阿里云部署机的独立目录，只有管理员和 API 容器运行用户（UID 10001）应能读取。Compose 仅向 API 只读挂载此目录。不要将密钥写入 Git、页面或聊天。

| 宿主目录内文件 | 内容 |
| --- | --- |
| apiclient_cert.pem | 商户 API 证书 |
| apiclient_key.pem | 与证书对应的商户私钥 |
| wechatpay_public.pem | 微信支付平台公钥 |
| apiv3.key | 32 字节 APIv3 密钥 |

在部署目录的环境文件中设置下列参数。通知域名使用当前可公网访问且证书有效的 API 域名。

```dotenv
SUPERNOVA_WECHAT_PAY_CERT_DIR=/opt/supernova-staging/wechat-pay
SUPERNOVA_WECHAT_MCH_ID=<商户号>
SUPERNOVA_WECHAT_APP_ID=<已绑定的AppID>
SUPERNOVA_WECHAT_PAY_PUBLIC_KEY_ID=<PUB_KEY_ID_开头的微信支付公钥ID>
SUPERNOVA_WECHAT_NATIVE_NOTIFY_URL=https://<API域名>/billing/payments/wechat-native/notify
SUPERNOVA_WECHAT_NATIVE_ENABLED=false
```

沿用部署时的 Compose 项目名、环境文件与 compose.staging.yaml，先运行一次 API 容器命令 `python -m app.billing.merchant_preflight wechat-direct`。本地检查成功、确认 Native 产品已开通和通知 URL 路由正确后，将开关设为 true 并重建 API。收款验收使用指定租户和明确授权的金额。单独核对微信商户流水、订单号以及同租户正式钱包的入账记录。

订单在数据库提交后才生成微信二维码。用户关闭弹窗后可从待付款订单继续扫码。微信签名通知自动结算，页面查询本地到账状态；如通知延迟，用「查单」向微信核实。测试资金和历史测试授权与正式余额分别记录。首版正式渠道包含收款和查单；自动原路退款及微信日账单下载另行接入。
