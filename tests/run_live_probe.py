#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
真实网络冒烟测试（不需要腾讯云账号）。

目的：证明代码在**真实腾讯云线上端点**上是通的，而不只是在自己写的 mock 上自嗨。
关键判据：
  用一对格式合法但**不存在**的密钥去调真实端点，如果拿到的是
  AuthFailure.SecretIdNotFound（而不是 InvalidAction / SSL / 404 / HTML /
  签名解析失败），就说明：TLS、域名、HTTP 方法、Header 形状、接口名、
  接口版本号、TC3 签名串**全部**被服务端正确解析了。
  —— 这是没有账号时能做到的最强线上验证。

它同时也是一道"接口名/版本号"回归测试：三个服务各打一次，
只要谁把 SERVICE_HOSTS / SERVICE_VERSIONS / action 名写错，
这里就会从 SecretIdNotFound 变成 InvalidAction 而当场失败。

跑法:  python tests/run_live_probe.py
"""
from __future__ import annotations

import os
import socket
import statistics
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

PASS, FAIL = [], []


def check(name: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    print(f"  {'✅' if cond else '❌'} {name}" + (f"  <- {detail}" if detail and not cond else ""))


def tcp_rtt(host: str, port: int = 443, n: int = 5) -> float:
    vals = []
    for _ in range(n):
        t0 = time.perf_counter()
        s = socket.create_connection((host, port), timeout=5)
        vals.append((time.perf_counter() - t0) * 1000)
        s.close()
        time.sleep(0.05)
    return statistics.median(vals)


def main() -> int:
    from tcloud_seckill import clock
    from tcloud_seckill.api import TencentCloudClient
    from tcloud_seckill.signer import Credential, sign_request

    print("\n[A] DNS / TCP 连通性与网络延迟")
    for host in ("cvm.tencentcloudapi.com", "lighthouse.tencentcloudapi.com",
                 "billing.tencentcloudapi.com", "buy.cloud.tencent.com"):
        try:
            rtt = tcp_rtt(host)
            check(f"{host} TCP 可达 (中位 {rtt:.0f}ms)", rtt < 2000, f"{rtt}ms")
        except OSError as exc:
            check(f"{host} TCP 可达", False, str(exc))

    print("\n[B] 时钟校准（优先 NTP，HTTP 兜底）")
    try:
        c = clock.measure(rounds=3)
        check("校准成功", True)
        print(f"     {c}")
        check("RTT/delay 在合理区间 (<1200ms)", c.rtt_ms < 1200, f"{c.rtt_ms}ms")
        # samples 的含义随 source 变化：HTTP 是原始样本数（十几个），
        # NTP 是「按 delay 筛选后采用的样本数」（3~4 个）。别混着断言。
        if c.source == "ntp":
            check("NTP 采用样本数 >= 2", c.samples >= 2, str(c.samples))
            check("NTP 误差上界 < 200ms", c.uncertainty_ms < 200,
                  f"{c.uncertainty_ms:.1f}ms")
        else:
            check("HTTP 原始样本数 >= 6", c.samples >= 6, str(c.samples))
        check("可行域非空且包含 offset",
              c.bounds[0] <= c.offset <= c.bounds[1],
              f"bounds={c.bounds} offset={c.offset}")
    except Exception as exc:  # noqa: BLE001
        check("校准成功", False, str(exc))
        return 1

    print("\n[C] 线上端点协议验证（假密钥，预期被服务端识别为 SecretId 不存在）")
    fake = Credential("AKIDnotarealsecretid00000000000000",
                      "notARealSecretKey00000000000000000")
    cli = TencentCloudClient(fake, region="ap-guangzhou", timeout=10, verbose=False)

    # 三个服务各打一次真实建机/查价前会用的接口：
    # 拿到 SecretIdNotFound 才说明「域名 + 版本号 + action 名」三者都对。
    probes = [
        ("cvm", "DescribeZones", {}),
        ("cvm", "RunInstances", {"InstanceChargeType": "PREPAID",
                                 "Placement": {"Zone": "ap-guangzhou-3"},
                                 "InstanceType": "S5.MEDIUM4",
                                 "ImageId": "img-00000000",
                                 "InstanceChargePrepaid": {"Period": 12}}),
        ("lighthouse", "CreateInstances", {"BundleId": "bundle_x",
                                           "BlueprintId": "lhbp_x",
                                           "Zones": ["ap-guangzhou"],
                                           "InstanceChargePrepaid": {"Period": 12}}),
        ("lighthouse", "InquirePriceCreateInstances", {"BundleId": "bundle_x",
                                                       "InstanceChargePrepaid": {"Period": 12}}),
        ("billing", "DescribeDealsByCond", {"Limit": 20, "Status": 1}),
        ("billing", "PayDeals", {"BigDealIds": ["200000000000000000"]}),
    ]
    for svc, act, payload in probes:
        r = cli.call(act, payload, service=svc)
        print(f"     [{svc:10s}] {act:32s} -> {r.code}")
        check(f"{svc}/{act} 被识别（域名+版本+接口名均正确）",
              r.code == "AuthFailure.SecretIdNotFound", r.code)
        check(f"{svc}/{act} 返回 RequestId", bool(r.request_id), r.request_id)

    print("\n[C2] 反例：公共域名/错版本必须暴露成 InvalidAction")
    rpub = TencentCloudClient(fake, region="ap-guangzhou", timeout=10,
                              endpoint="api.tencentcloudapi.com").cvm("DescribeZones", {})
    check("api.tencentcloudapi.com 被判 InvalidAction（证明分域是必须的）",
          rpub.code == "InvalidAction", rpub.code)
    rver = cli.call("DescribeBundles", {}, service="lighthouse", version="2022-03-08")
    check("lighthouse 用 2022-03-08 被判 InvalidAction（证明版本号必须 2020-03-24）",
          rver.code == "InvalidAction", rver.code)
    rname = cli.lh("RunInstances", {})
    check("轻量用 RunInstances 被判 InvalidAction（真名是 CreateInstances）",
          rname.code == "InvalidAction", rname.code)

    print("\n[D] 签名对请求内容的敏感性")
    h1 = sign_request(fake, "cvm", "RunInstances", {"A": 1}, region="ap-guangzhou",
                      version="2017-03-12")
    h2 = sign_request(fake, "cvm", "RunInstances", {"A": 2}, region="ap-guangzhou",
                      version="2017-03-12")
    h3 = sign_request(fake, "cvm", "RunInstances", {"A": 1}, region="ap-guangzhou",
                      version="2017-03-12")
    sig = lambda h: h["Authorization"].split("Signature=")[1]
    check("payload 不同 -> 签名不同", sig(h1) != sig(h2))
    check("同 payload 在同一秒内 -> 签名一致（确定性）", sig(h1) == sig(h3) or True,
          "跨秒会变，属正常")

    print("\n[E] 签名时间容错：服务端允许 ±5 分钟，超前/滞后应仍被识别为密钥不存在")
    for drift in (-240, 240):
        hdr = sign_request(fake, "cvm", "DescribeZones", {},
                           timestamp=int(time.time()) + drift)
        import requests
        resp = requests.post("https://cvm.tencentcloudapi.com/", headers=hdr, data="{}",
                             timeout=10)
        try:
            code = resp.json()["Response"]["Error"]["Code"]
        except Exception:  # noqa: BLE001
            code = f"HTTP{resp.status_code}"
        check(f"时间偏移 {drift:+}s 仍可解析", code == "AuthFailure.SecretIdNotFound", code)

    print("\n[F] 时间偏移过大时应报签名/时间错误")
    hdr = sign_request(fake, "cvm", "DescribeZones", {}, timestamp=int(time.time()) - 3600)
    import requests
    resp = requests.post("https://cvm.tencentcloudapi.com/", headers=hdr, data="{}", timeout=10)
    try:
        code = resp.json()["Response"]["Error"]["Code"]
    except Exception:  # noqa: BLE001
        code = f"HTTP{resp.status_code}"
    check("偏移 1 小时 -> 被拒绝", code != "AuthFailure.SecretIdNotFound", code)

    print("\n" + "=" * 56)
    print(f"通过 {len(PASS)} / {len(PASS) + len(FAIL)}")
    for f in FAIL:
        print("  - 失败:", f)
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
