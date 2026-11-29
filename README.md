# 腾讯云秒杀抢购助手

> 项目名：**腾讯云秒杀抢购助手** · 仓库 `tengxun-miaosha`（GitHub 仓库名只允许 ASCII，故用「腾讯秒杀」的拼音，中文名以此为准）

一套可实际运行、可离线自测的腾讯云秒杀抢购工具。两条链路，覆盖两种真实场景：

| 模式 | 买到的东西 | 适用场景 | 需要什么 |
|---|---|---|---|
| **api** | 官网原价（按你的报价单） | 库存型秒杀：机器放出来就被抢光，早 100ms 就有、晚 100ms 就没了 | SecretId/SecretKey |
| **web** | **活动价**（38 元/年这类） | 折扣只认活动页下单链路，API 拿不到这个价 | 浏览器里抓一份下单请求 |

> **必须先搞清的事实**：腾讯云活动的 38 元/年轻量、9 元/月 CVM 这类价格是**活动页 + 领券 + 限购**绑定的，走 API 的 `RunInstances` / `CreateInstances` 只会按官网原价扣钱。所以：
> - 要**活动价** → 用 `web` 模式（`capture` 抓请求，到点并发重放）；
> - 要**保证拿到机器**（原价也行、或库存放量型） → 用 `api` 模式。
> 先用 `probe` / `discover` 把参数和钱验明白，再上战场。

> **接口分域（踩过的坑，已修正）**：腾讯云 API 必须按服务用**各自的域名**，
> 不存在一个通用域名：
> | 服务 | 域名 | 版本 | 建机接口 |
> |---|---|---|---|
> | CVM | `cvm.tencentcloudapi.com` | `2017-03-12` | `RunInstances` |
> | 轻量 | `lighthouse.tencentcloudapi.com` | `2020-03-24` | `CreateInstances` |
> | 计费/订单 | `billing.tencentcloudapi.com` | `2018-07-09` | `DescribeDealsByCond` / `PayDeals` |
>
> 用 `api.tencentcloudapi.com` 会直接 `InvalidAction`（公共域名不按 service 分发）；
> 轻量的建机接口叫 `CreateInstances`（不是 `RunInstances`），询价叫
> `InquirePriceCreateInstances`（`Inquire` 不是 `Inquiry`）；订单/支付不在 CVM 服务里。
> 以上全部由 `tests/run_live_probe.py` 对真实端点回归。

---

## 1. 安装

```bash
cd tengxun-miaosha
python3 -m pip install -r requirements.txt     # requests + pyyaml（playwright 可选）

# 只有 web 模式的 capture 子命令才需要：
python3 -m pip install playwright
python3 -m playwright install chromium
```

四套测试，都不需要腾讯云账号：

```bash
# A. 离线自测：本地 mock，独立实现验签，覆盖并发/重试/幂等/订单链路/时钟算法
python3 tests/run_selftest.py
# 通过 57 / 57   全部通过 ✅

# B. 端到端：真调 CLI 子命令，验证"模块串起来之后"还对
python3 tests/run_e2e.py
# 通过 14 / 14   全部通过 ✅

# C. 线上协议回归：假密钥打真实端点，证明域名/版本/接口名/签名串全对
python3 tests/run_live_probe.py
# 通过 29 / 29

# D. 长时间稳定性（默认 60 分钟）
python3 tests/run_soak.py --minutes 60 --out /tmp/soak.jsonl
```

三者的分工不能混：`run_selftest` 测**模块契约**（signer 算得对不对、
Volley 该不该重试），`run_e2e` 测**胶水代码**（`cli.py` 里参数拼串、payload
字段、支付链路、退出码）——后者恰恰是单元测试照不到的地方，
占位符密钥、`template`/`template_path` 字段名写错这类 bug 都是它抓出来的。

线上那套的原理：用一对**格式合法但不存在**的密钥去调真实端点，若拿到
`AuthFailure.SecretIdNotFound`（而不是 `InvalidAction` / SSL / HTML），就说明
从 TLS 到签名串的整条链路都被服务端正确解析了。反例段还专门断言
「公共域名」「错版本号」「错接口名」必须返回 `InvalidAction`——这样谁改错了
分域表都会当场红。

## 2. 配置

```bash
cp config.example.yaml config.yaml
vi config.yaml
```

最小可用配置（API 模式）：

```yaml
mode: api
cred:
  secret_id: "AKIDxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"   # 建议用子账号，只授 CVM 全读写
  secret_key: "xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
target:
  product: cvm
  region: ap-guangzhou
  instance_type: S5.MEDIUM4
  image_id: img-xxxxxxxx
  period_months: 12
timing:
  start_at: "2026-12-01T10:00:00"     # 活动开抢时间，按本机时区
  lead_ms: 80                          # 提前 80ms 放闸（网络 RTT 的一半左右）
  window_sec: 30
shot:
  threads: 8
```

密钥也可以走环境变量，避免写进文件：`TENCENTCLOUD_SECRET_ID` / `TENCENTCLOUD_SECRET_KEY` /
`TENCENTCLOUD_TOKEN`（临时密钥）/ `TCLOUD_COOKIE`（web 模式）/ `TCLOUD_WEBHOOK`（通知）。

## 3. 四步开抢

```bash
# ① 对表：本机 vs 腾讯云的时间差（差 300ms 就够你排到队尾）
python3 -m tcloud_seckill calibrate
#   输出形如：offset=-0.3ms  rtt=34.6ms  ±17.3ms  via=ntp
#   via=ntp（毫秒级）优先；via=http 是兜底（±79ms），说明 123/UDP 被挡了

# ② 验参：可用区 / 镜像 / 余额 / 实付价，全部只读，不会下单
python3 -m tcloud_seckill probe -c config.yaml
python3 -m tcloud_seckill discover -c config.yaml          # 不知道规格/镜像 ID 时用它列出来

# ③ 开抢（API 模式）
python3 -m tcloud_seckill api -c config.yaml

# ③' 开抢（活动价，web 模式）
python3 -m tcloud_seckill capture --url "https://buy.cloud.tencent.com/act/pro/xxxx"
python3 -m tcloud_seckill web-check -c config.yaml         # 单发一次验证模板
python3 -m tcloud_seckill web -c config.yaml
```

`api` 模式成功后会打印 `InstanceIds`，并默认**自动支付**（`shot.auto_pay: true`）——
预付费订单不付款会在超时后释放，抢到没付等于没抢。

## 4. web 模式：拿到活动价的正路

活动页的下单是 `POST https://buy.cloud.tencent.com/cgi-bin/deal`（参数随活动变化），
它带 uin/skey、活动 ID、商品 ID、优惠券、风控 nonce，**没法靠猜构造**。做法是录一次、重放 N 次：

**方式 A：脚本抓**（需要 playwright）

```bash
python3 -m tcloud_seckill capture --url "https://buy.cloud.tencent.com/act/pro/xxxx"
```
浏览器会打开 → 你扫码登录 → 选好配置 → 点到「提交订单」前一步 →
脚本自动把最后一条 `/deal` 请求（URL/Header/Cookie/Body）存成 `template.json`。

**方式 B：手工抓**（最稳，推荐）

1. 浏览器打开活动页，F12 → Network，选好配置点「立即购买」；
2. 在 `deal` 请求上右键 → **Copy as cURL (bash)**；
3. 粘进来：
```bash
pbpaste | python3 -m tcloud_seckill import-curl -o template.json \
        --success-key "code" --success-value 0
```
4. 检查生成的 `template.json`：把会过期的字段换成占位符
   `{{TS}}`（毫秒时间戳）、`{{NONCE}}`、`{{UUID}}`、`{{RAND}}`；
   把 `success_json_key` 改成真实响应里表示「下单成功」的字段（支持 `data>dealSuccess` 这种点路径）。

`template.json` 示例（已内置在 `tests/template.mock.json`，可直接对照）：

```json
{
  "url": "https://buy.cloud.tencent.com/cgi-bin/deal?from=act&t={{TS}}",
  "method": "POST",
  "headers": {
    "Content-Type": "application/x-www-form-urlencoded",
    "Cookie": "uin=o0000000000; skey=@xxxxxxxx",
    "Referer": "https://buy.cloud.tencent.com/act/pro/xxxx"
  },
  "body": "goodsId=1234&count=1&nonce={{NONCE}}&ts={{TS}}",
  "success_json_key": "code",
  "success_json_value": 0,
  "fail_keywords": ["已售罄", "soldOut", "库存不足"]
}
```

**Cookie 会过期**（skey 通常几小时）。开抢前 10 分钟务必 `web-check` 单发一次，
返回「已售罄」= 模板是通的（只是没库存），返回登录页/`code!=0` = cookie 死了，重新抓。

## 5. 为什么会抢到 / 会抢不到

脚本做对的事：

- **对表**：用 `Date` 响应头做 NTP-lite 校准（多采样取中位数 + 只用低 RTT 样本），
  最后 30ms 忙等，避免 `sleep()` 的 1~15ms 抖动。
- **齐射**：`threading.Barrier` 让 N 个线程在同一微秒起跑（不是线程池排队，排队会引入几十毫秒）。
- **预热**：开火前 10s 发一次询价请求，TLS/DNS/连接池全建好，0ms 那一枪只剩一次 RTT。
- **幂等重试**：`ClientToken` 固定，重复提交不会重复扣费；`ResourceInsufficient` 继续打，
  `AuthFailure/NotEnoughBalance` 立刻停（省得把账号打进风控）。
- **可用区轮换**：库存常常只在部分可用区释放，worker 按 index 轮着投。
- **退避抖动**：连打会被 `RequestLimitExceeded` 限流，反而更慢，所以失败后 30~150ms 抖动重试。

它做不到的事：绕过腾讯云的风控/验证码/限购；也变不出已经售罄的库存。

## 6. 校准原理（为什么这条链路能对到 ±2ms）

时钟偏差 300ms 就够你排到队尾。这里提供两种校准源，**优先 NTP，HTTP 兜底**。

### 首选：NTP（实测偏移 ±2ms）

`ntp.tencent.com`（106.55.184.199）的 **123/UDP 是通的**——它不在腾讯云
安全组里，是公网时间服务器，所以能直连。NTP 时间戳带 32 位小数秒
（2⁻³² 秒 ≈ 233 皮秒分辨率），用标准四时间戳公式：

```
offset = ((t1 - t0) + (t2 - t3)) / 2      # server - local
delay  = (t3 - t0) - (t2 - t1)            # 往返净耗时，越小越准
```

实测三连（每轮 10 发，取 delay 最小的 1/3 求中位）：

| 服务器 | offset | min delay |
|---|---|---|
| `ntp.tencent.com` | **+0.12 / −0.13 / +1.41 ms** | 32~34 ms |
| `ntp.aliyun.com` | +7.9 ms | 50 ms |
| `time.cloudflare.com` | −29.6 ms | 248 ms |

误差上界是 `±delay/2 ≈ ±17ms`，但实际重复性在 **±2ms** 内。这就是为什么
它比 HTTP 路径好一个数量级。

### 兜底：HTTP `Date` 头（协议上限 ±79ms）

NTP 被墙或被限速时退回这条路。有一个必须知道的坑：

**`Date` 只精确到整秒**（RFC 7231 IMF-fixdate，`Sun, 06 Nov 1994 08:49:37 GMT`）。
如果把它当成精确时刻、用 `Date - (t0 + rtt/2)` 估算，会因为截断是
**向下取整**而系统性偏早 0~1000ms。本项目早期实现就掉进去了：本机被估成
"慢 555ms"，真值其实是 **+10ms**，误差 565ms——秒杀直接报废。

正确做法是把截断当成**硬约束**而非噪声。设 θ = 服务器时间 − 本机时间，
`Date = S` 意味着响应生成时刻 t_srv ∈ [S, S+1)：

```
发送时  t0 + θ <= t_srv  =>  θ < S + 1 - t0      (上界)
接收时  t_srv <= t1 + θ  =>  θ >= S - t1         (下界)
```

每样本给出区间 `[S - t1, S + 1 - t0)`，多笔求交即可收缩。

**但这条路有理论下限，别指望它更准**：单条样本宽度恒为「1 秒 + RTT」，
而采样相位必须留在 `[rtt/2, 1-rtt/2]` 内（贴边界会被 RTT 吃成跨秒，
实测贴到 0.01/0.99 时宽度反而炸到 1009ms）。所以求交最多压到
**2×RTT ≈ 60~70ms**，实测 129ms（相位 0.05/0.95）/ 158ms（0.03/0.90）。

| 方法 | offset | 不确定度 |
|---|---|---|
| 旧「中点取中位数」 | −555 ms ❌ | — |
| HTTP 区间求交 | −9 ms ✅ | ±79 ms |
| **NTP 四时间戳** | **−0.3 ms ✅** | **±2 ms** |

交叉验证：三轮里 NTP 结果**全部落在** HTTP 可行域内，两边互相印证。

### 选点细节（都是踩出来的）

- **对着 API 端点校准，而不是 `www`**：秒杀对齐的是 `cvm/lighthouse` 网关。
  预热后 API 端点 RTT 仅 **~30ms**，`www.tencent.com` 有 **~200ms**。
- **`lighthouse.tencentcloudapi.com` 的 Date 头不可信**：同样 15 样本，
  它的可行域宽度是 **604ms**，而 `cvm`/`billing` 只有 ~60ms。
  代码按主机算宽度、超 150ms 自动剔除，所以抢轻量也照样能用。

跑 `calibrate` 会打印：

```
offset=-0.3ms  rtt=34.6ms  jitter=1.5ms  ±17.3ms  via=ntp
```

看两个字段：`via` 告诉你这次走的哪条路（`ntp` 才可信到毫秒级），
`±` 是误差上界。**`±` 突然变大就该重新校准**——这比盯 offset 本身有用。

## 7. 目录

```
tengxun-miaosha/
├── tcloud_seckill/
│   ├── signer.py     TC3-HMAC-SHA256 签名（自实现，不依赖腾讯云 SDK）
│   ├── api.py        API v3 客户端 + 并发发炮引擎 Volley + 错误码分类
│   ├── clock.py      时钟校准（区间约束法）+ 精确 sleep
│   ├── webmode.py    cURL 解析 / 模板占位符 / 并发重放 / Playwright 抓包
│   ├── config.py     YAML 配置（+ 环境变量兜底）
│   ├── notify.py     企业微信/钉钉/飞书/Bark 通知
│   └── cli.py        命令行：calibrate / discover / probe / api / capture / web / web-check
└── tests/
    ├── mock_server.py   本地 mock：独立实现验签 + 模拟售罄→放行
    ├── run_selftest.py  57 项离线自测（mock，独立验签）
    ├── run_e2e.py       14 项端到端（真调 CLI 子命令）
    ├── run_live_probe.py 29 项线上协议回归（假密钥，真实端点）
    └── run_soak.py      长时间稳定性测试（P1~P5 五阶段）
```

## 8. 常见错误码

| 返回码 | 含义 | 脚本行为 |
|---|---|---|
| `ResourceInsufficient.SpecifiedProductSoldOut` | 库存不足 | 继续打（这就是秒杀） |
| `RequestLimitExceeded` | 触发限流 | 退避后继续，降低 `threads` 或加大 `min_interval_ms` |
| `NetworkError`（本地产生） | 连接被拒/超时/TLS 抖动 | **可重试**——网络闪断不该让你放弃 |
| `FailedOperation.NotEnoughBalance` | 余额不足 | 停止；先充值（`probe` 会提前告诉你） |
| `AuthFailure.SignatureFailure` | 签名错 | 停止；检查 SecretKey / 本机时间偏差 > 5 分钟 |
| `InvalidParameterValue` | 参数不对 | 停止；用 `discover` + `probe` 核对规格/镜像/可用区 |
| `InvalidAction` / `InvalidVersion` | 接口名/版本号写错 | 停止；**重试一万次也是同样结果**，只会白烧配额 |
| `LimitExceeded` | 超过购买数量限制 | 停止；活动通常限 1 台 |

判断逻辑是**黑名单**：不在上面"停止"里的错误码一律重试。这条规则是有代价
换来的——早先用白名单时，`NetworkError` 被误判成不可重试，网络一抖整个
Volley 就静默收兵；反过来若只按"未知码都重试"又会把 `InvalidAction` 打成死循环。
所以黑名单要同时覆盖「鉴权/参数/接口名/余额」四类。

## 9. 合规与账号安全

- 用**子账号 + 最小权限**（CVM 全读写即可），别拿主账号 AK 到处跑；
- 脚本只做「用你自己的账号，在你自己的额度内，把下单请求发得更快更准」，不绕过任何风控、
  不伪造他人身份、不刷别人账号；
- 高频并发可能触发腾讯云风控导致账号被临时限制下单，`threads` 建议 4~8，别上 100；
- 抢到不付款订单会释放，别拿它当占位工具。
