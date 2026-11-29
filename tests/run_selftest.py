#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
离线自测：不需要真实腾讯云账号，全部打在本地 mock 服务上。

覆盖:
  1. TC3-HMAC-SHA256 签名（mock 服务用官方文档独立实现验签，互为对照）
  2. 库存不足 -> 重试 -> 成功 的并发抢购链路
  3. 轻量应用服务器(lighthouse) 的请求构造（仅验签/路由）
  4. Web 模式的占位符渲染、响应判定、并发重放
  5. cURL 解析

跑法:  python tests/run_selftest.py
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

PASS, FAIL = [], []


def check(name: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    print(f"  {'✅' if cond else '❌'} {name}" + (f"  <- {detail}" if detail and not cond else ""))


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def write(path: str, text: str) -> str:
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    return path


def base_cfg(port: int, mode: str = "api", product: str = "cvm", at: str = "") -> str:
    at = at or (datetime.now() + timedelta(seconds=5)).strftime("%Y-%m-%dT%H:%M:%S")
    return f"""
mode: {mode}
log_file: ""
cred:
  secret_id: "AKIDmockmockmockmockmockmock"
  secret_key: "mockSecretKey0123456789abcdefghij"
api:
  # endpoint 留空 = 按 service 自动选专属域名；connect_host 把 TCP 打到 mock，
  # 但 Host 头与签名仍是 cvm./lighthouse./billing.tencentcloudapi.com
  endpoint: ""
  connect_host: "127.0.0.1:{port}"
  scheme: "http"
target:
  product: {product}
  region: ap-guangzhou
  instance_type: S5.MEDIUM4
  image_id: img-mock1234
  bundle_id: bundle-mock
  blueprint_id: lhbp-mock
  period_months: 12
timing:
  start_at: "{at}"
  lead_ms: 0
  window_sec: 8
  calibrate: false
shot:
  threads: 6
  min_interval_ms: 15
  auto_pay: false
web:
  template_path: "{os.path.join(ROOT, 'tests', 'template.mock.json')}"
  threads: 6
  min_interval_ms: 15
notify:
  webhook: ""
"""


def main() -> int:
    port = free_port()
    mock = subprocess.Popen(
        [sys.executable, os.path.join(ROOT, "tests", "mock_server.py"),
         "--port", str(port), "--fail-first", "6"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    time.sleep(0.8)
    tmp = tempfile.mkdtemp(prefix="tcseckill-")
    try:
        # ---------- 1. 签名 ----------
        print("\n[1] 签名校验（mock 侧独立验签）")
        from tcloud_seckill.signer import Credential, sign_request   # noqa: E402
        from tcloud_seckill.api import TencentCloudClient            # noqa: E402
        cred = Credential("AKIDmockmockmockmockmockmock",
                          "mockSecretKey0123456789abcdefghij")
        hdr = sign_request(cred, "cvm", "DescribeZones", {}, region="", version="2017-03-12")
        check("Authorization 以 TC3-HMAC-SHA256 开头",
              hdr["Authorization"].startswith("TC3-HMAC-SHA256 Credential="))
        check("SignedHeaders 固定为 content-type;host;x-tc-action",
              "SignedHeaders=content-type;host;x-tc-action" in hdr["Authorization"])

        cli = TencentCloudClient(cred, region="ap-guangzhou",
                                 connect_host=f"127.0.0.1:{port}",
                                 scheme="http", timeout=5)
        r = cli.cvm("DescribeZones", {})
        check("合法签名被接受（DescribeZones 200）", r.ok, str(r))
        check("可用区被解析", len(r.data.get("ZoneSet", [])) == 3, str(r.data)[:200])

        bad = TencentCloudClient(
            Credential("AKIDmockmockmockmockmockmock", "wrong-key-xxxxxxxxxxxx"),
            region="ap-guangzhou", connect_host=f"127.0.0.1:{port}",
            scheme="http", timeout=5)
        rb = bad.cvm("DescribeZones", {})
        check("错误密钥被拒绝",
              (not rb.ok) and rb.code == "AuthFailure.SignatureFailure", str(rb))

        # ---------- 1b. 服务分域 / 接口名 / 参数名（真实协议） ----------
        print("\n[1b] 服务分域与接口契约")
        from tcloud_seckill.api import SERVICE_HOSTS, SERVICE_VERSIONS, _stable_token  # noqa: E402
        check("cvm 域名", SERVICE_HOSTS["cvm"] == "cvm.tencentcloudapi.com")
        check("lighthouse 版本是 2020-03-24（不是 2022-03-08）",
              SERVICE_VERSIONS["lighthouse"] == "2020-03-24", SERVICE_VERSIONS["lighthouse"])
        check("billing 版本是 2018-07-09",
              SERVICE_VERSIONS["billing"] == "2018-07-09", SERVICE_VERSIONS["billing"])

        # 把 cvm 独有的 action 发到 lighthouse 域名上 -> 必须 InvalidAction
        # （注意别拿 DescribeZones 测：轻量也有这个 action）
        rw = cli.lh("RunInstances", {})
        check("跨服务发 action 被拒（InvalidAction）",
              (not rw.ok) and rw.code == "InvalidAction", str(rw))
        check("轻量建机接口是 CreateInstances 而非 RunInstances",
              (not cli.lh("RunInstances", {}).ok) and
              cli.lh("CreateInstances", {"ClientToken": "x", "BundleId": "b",
                                         "BlueprintId": "p", "Zones": ["ap-guangzhou"],
                                         "InstanceChargePrepaid": {"Period": 1}}
                     ).code != "InvalidAction", "RunInstances 不应存在于 lighthouse")

        # 公共域名 api.tencentcloudapi.com 不按 service 分发
        wrong = TencentCloudClient(cred, region="ap-guangzhou", scheme="http",
                                   endpoint="api.tencentcloudapi.com",
                                   connect_host=f"127.0.0.1:{port}", timeout=5)
        rpub = wrong.cvm("DescribeZones", {})
        check("公共域名 api.tencentcloudapi.com 被判 InvalidAction",
              (not rpub.ok) and rpub.code == "InvalidAction", str(rpub))

        # ClientToken 必须整场恒定（否则重试=重复扣费）
        p1, p2 = {"BundleId": "b1"}, {"BundleId": "b1"}
        check("_stable_token 对相同参数稳定", _stable_token(p1) == _stable_token(p2))
        check("_stable_token 小于 64 字符（服务端上限）", len(_stable_token(p1)) <= 64)

        # 订单：billing 服务 + Deals 字段 + Status 是 int
        rd = cli.deals(status=1, limit=5)
        check("DescribeDealsByCond 可调用", rd.ok, str(rd))
        check("订单列表字段是 Deals（不是 DealSet）", "Deals" in rd.data, str(rd.data)[:200])
        first = (rd.data.get("Deals") or [{}])[0]
        check("订单含 BigDealId/OrderId", bool(first.get("BigDealId")) and
              bool(first.get("OrderId")), str(first)[:200])
        check("Status 是 int 且 1=待支付", first.get("Status") == 1, str(first.get("Status")))

        rp = cli.pay_deals([first["BigDealId"]], auto_voucher=True)
        check("PayDeals 走 BigDealIds 成功", rp.ok, str(rp))
        check("PayDeals 回包里是 BigDealIds", "BigDealIds" in rp.data, str(rp.data)[:200])

        # 用订单接口时绝不能挂到 cvm 服务上
        rc = cli.cvm("PayDeals", {"BigDealIds": ["2"]})
        check("PayDeals 挂 cvm 服务被拒（订单接口在 billing）",
              (not rc.ok) and rc.code == "InvalidAction", str(rc))

        # ---------- 1c. ClientToken 幂等（最贵的 bug：重复扣费） ----------
        print("\n[1c] ClientToken 幂等：并发多枪只落一张订单")
        import threading  # noqa: E402
        import urllib.request  # noqa: E402
        # 重置 mock 状态：前面 1b 的探测已经把 fail_first 的售罄次数消耗掉了
        urllib.request.urlopen(f"http://127.0.0.1:{port}/reset", data=b"", timeout=3).read()
        body = {"InstanceChargeType": "PREPAID", "InstanceType": "S5.MEDIUM4",
                "ImageId": "img-mock1234", "InstanceCount": 1,
                "Placement": {"Zone": "ap-guangzhou-3"},
                "InstanceChargePrepaid": {"Period": 12}}
        tok = _stable_token(body)
        results = []
        lk = threading.Lock()

        def _shoot():
            # 每枪都重新构造 payload（真实场景就是 fire() 里 build 一次），
            # 但 client_token 由外面统一传入 —— 必须整场不变。
            # 遇库存不足就继续打，和秒杀 worker 的循环一致。
            for _ in range(40):
                r = cli.cvm_run(dict(body), client_token=tok)
                if r.ok:
                    with lk:
                        results.append(r)
                    return
                time.sleep(0.02)
            with lk:
                results.append(r)

        ts = [threading.Thread(target=_shoot) for _ in range(8)]
        for t_ in ts:
            t_.start()
        for t_ in ts:
            t_.join()
        ok_ids = {tuple(r.data.get("InstanceIdSet", [])) for r in results if r.ok}
        all_ids = [i for r in results for i in r.data.get("InstanceIdSet", [])]
        check("8 枪全部返回成功（幂等重放）", all(r.ok for r in results),
              str([r.code for r in results if not r.ok])[:200])
        check("8 枪只产生 1 个 InstanceId（未重复下单）",
              len(set(all_ids)) == 1, f"unique={set(all_ids)}")
        check("各枪回包一致（同一个幂等结果）", len(ok_ids) == 1, str(ok_ids)[:200])

        # ---------- 2. API 模式抢购 ----------
        print("\n[2] API 模式并发抢购（库存不足 -> 重试 -> 成功）")
        urllib.request.urlopen(f"http://127.0.0.1:{port}/reset", data=b"", timeout=3).read()
        cfg = write(os.path.join(tmp, "api.yaml"), base_cfg(port, "api"))
        p = subprocess.run([sys.executable, "-m", "tcloud_seckill", "api", "-c", cfg],
                           cwd=ROOT, capture_output=True, text=True, timeout=90)
        out = p.stdout + p.stderr
        check("CLI 退出码 0", p.returncode == 0, out[-800:])
        check("日志出现抢购成功", "抢购成功" in out, out[-800:])
        check("返回了 InstanceId", "ins-mock" in out, out[-500:])
        check("出现过库存不足重试", "SoldOut" in out or "ResourceInsufficient" in out, out[-500:])

        # ---------- 3. 轻量应用服务器路由 ----------
        print("\n[3] Lighthouse 产品分支")
        cfg2 = write(os.path.join(tmp, "lh.yaml"), base_cfg(port, "api", "lighthouse",
                                                           (datetime.now() + timedelta(seconds=4)).strftime("%Y-%m-%dT%H:%M:%S")))
        p2 = subprocess.run([sys.executable, "-m", "tcloud_seckill", "api", "-c", cfg2],
                            cwd=ROOT, capture_output=True, text=True, timeout=90)
        o2 = p2.stdout + p2.stderr
        check("Lighthouse 下单走到同一 mock 且成功", p2.returncode == 0 and "抢购成功" in o2, o2[-700:])

        # ---------- 4. Web 模式 ----------
        print("\n[4] Web 模式（占位符渲染 + 并发重放）")
        from tcloud_seckill.webmode import RequestTemplate, Replayer, parse_curl, render  # noqa: E402
        tpl = RequestTemplate.load(os.path.join(ROOT, "tests", "template.mock.json"))
        tpl.url = tpl.url.replace("127.0.0.1:8899", f"127.0.0.1:{port}")
        tpl_path = tpl.dump(os.path.join(tmp, "tpl.json")) or os.path.join(tmp, "tpl.json")
        tpl.dump(tpl_path)
        check("占位符 {{TS}} 被替换为 13 位毫秒", len(render("{{TS}}")) == 13)
        check("占位符 {{UUID}} 为 32 位 hex", len(render("{{UUID}}")) == 32)
        ok, why = tpl.judge(200, json.dumps({"code": 0, "msg": "ok"}))
        check("success_json_key 判定成功", ok, why)
        ok2, why2 = tpl.judge(200, json.dumps({"code": -1, "msg": "该商品已售罄"}))
        check("售罄被判定为失败", (not ok2) and "sold-out" in why2, why2)

        cfg3 = write(os.path.join(tmp, "web.yaml"),
                     base_cfg(port, "web", at=(datetime.now() + timedelta(seconds=4)).strftime("%Y-%m-%dT%H:%M:%S")))
        # 让 web 模式用临时模板
        cfg3_txt = open(cfg3, encoding="utf-8").read().replace(
            os.path.join(ROOT, "tests", "template.mock.json"), tpl_path)
        write(cfg3, cfg3_txt)
        p3 = subprocess.run([sys.executable, "-m", "tcloud_seckill", "web", "-c", cfg3],
                            cwd=ROOT, capture_output=True, text=True, timeout=90)
        o3 = p3.stdout + p3.stderr
        check("Web 模式抢购成功", p3.returncode == 0 and "提交成功" in o3, o3[-800:])

        # ---------- 5. cURL 解析 ----------
        print("\n[5] cURL 解析")
        curl = (
            "curl 'https://buy.cloud.tencent.com/cgi-bin/deal?from=act' \\\n"
            "  -H 'accept: application/json' \\\n"
            "  -H 'content-type: application/x-www-form-urlencoded' \\\n"
            "  -H 'cookie: uin=o123; skey=@abc' \\\n"
            "  --data-raw 'goodsId=1234&count=1' \\\n"
            "  --compressed"
        )
        t = parse_curl(curl)
        check("URL 解析", t.url.endswith("/cgi-bin/deal?from=act"), t.url)
        check("method=POST", t.method == "POST", t.method)
        check("header 解析", t.headers.get("accept") == "application/json", str(t.headers))
        check("body 解析", t.body == "goodsId=1234&count=1", t.body)

        # ---------- 7. 时钟校准算法（合成样本，不联网） ----------
        print("\n[7] 时钟校准：区间法 + NTP 解码 + 相位采样")
        from tcloud_seckill import clock as clockmod

        # 7.1 区间法必须把真值夹住：构造已知 offset，检查可行域包含它
        TRUE_OFFSET = 0.137          # 假设本机比服务器慢 137ms
        synth = []
        for i in range(24):
            # 让 t0 铺开到不同整秒，服务端时间 = 本机 + TRUE_OFFSET
            t0 = 1000.0 + i * 0.137
            rtt = 0.030
            t1 = t0 + rtt
            t_srv = t1 + TRUE_OFFSET                      # 响应生成时刻(服务器)
            S = int(t_srv)                                # Date 向下取整
            synth.append((t0, t1, S))
        lo = max(S - t1 for t0, t1, S in synth)
        hi = min(S + 1.0 - t0 for t0, t1, S in synth)
        check("区间法可行域非空", lo <= hi, f"[{lo:.3f},{hi:.3f}]")
        check("区间法把真值夹在可行域内", lo <= TRUE_OFFSET <= hi,
              f"true={TRUE_OFFSET} bounds=[{lo:.3f},{hi:.3f}]")
        mid_err = abs((lo + hi) / 2.0 - TRUE_OFFSET) * 1000
        check("区间法中点误差 < 100ms", mid_err < 100, f"{mid_err:.1f}ms")

        # 7.2 回归保护：必须证明「旧的中点中位数法」确实是错的
        naive = [(S - (t0 + t1) / 2.0) for t0, t1, S in synth]
        naive_med = sorted(naive)[len(naive) // 2]
        naive_err = abs(naive_med - TRUE_OFFSET) * 1000
        check("旧方法误差显著更大（证明修复有效）", naive_err > mid_err,
              f"旧={naive_err:.1f}ms 新={mid_err:.1f}ms")

        # 7.3 交集为空时必须优雅降级，不能抛异常
        bad = [(1000.0, 1000.03, 1000), (2000.0, 2000.03, 1000)]   # S 明显冲突
        try:
            clockmod._host_bounds(bad)
            check("交集为空时优雅降级", True)
        except Exception as exc:  # noqa: BLE001
            check("交集为空时优雅降级", False, str(exc))

        # 7.4 NTP 时间戳解码：手工构造一个已知时刻的回包
        import struct as _struct
        unix_ts = 1795924563.25          # 秒 + 0.25 秒
        ntp_sec = int(unix_ts) + 2208988800
        ntp_frac = int((unix_ts % 1.0) * 2 ** 32)
        # NTP 头 = 12 个 32 位字：前 8 个是控制/参考字段，第 8~11 是
        # receive(8,9) 与 transmit(10,11) 的秒/小数
        pkt = _struct.pack("!12I",
                           0x23, 0, 0, 0,
                           0, 0, 0, 0,
                           ntp_sec, ntp_frac,
                           ntp_sec, ntp_frac)
        t_recv, t_xmit = clockmod._ntp_decode(pkt)
        check("NTP 解码 receive 时间正确", abs(t_recv - unix_ts) < 1e-3,
              f"{t_recv} vs {unix_ts}")
        check("NTP 解码 transmit 时间正确", abs(t_xmit - unix_ts) < 1e-3,
              f"{t_xmit} vs {unix_ts}")
        check("NTP 小数秒精度优于毫秒",
              abs((t_recv - int(t_recv)) - 0.25) < 1e-6, f"{t_recv % 1}")
        try:
            clockmod._ntp_decode(b"short")
            check("NTP 坏包被拒绝", False, "没有抛异常")
        except ValueError:
            check("NTP 坏包被拒绝", True)

        # 7.5 ClockResult 的 source/bounds 语义
        cr = clockmod.ClockResult(offset=0.001, rtt_ms=30, samples=3,
                                  spread_ms=0.5, uncertainty_ms=30,
                                  bounds=(-0.014, 0.016), source="ntp")
        check("ClockResult 标注校准来源", "via=ntp" in str(cr), str(cr))
        check("ClockResult.now() 反映 offset",
              abs(cr.now() - (time.time() + 0.001)) < 0.01)

        # ---------- 8. Volley 重试语义与计数口径 ----------
        # 用一个独立的一次性 HTTP 服务注入错误码，验证：
        #   (a) 可重试错误会继续打；(b) 致命错误立即收手；
        #   (c) outcome.attempts 是**全场总枪数**（不是某个 worker 的次数）。
        print("\n[8] Volley 重试语义与 attempts 计数")
        import json as _json
        import threading as _threading
        import uuid as _uuid
        from http.server import BaseHTTPRequestHandler as _BH
        from http.server import ThreadingHTTPServer as _THS

        class _Inject(_BH):
            plan: list = []
            hits = 0
            lk = _threading.Lock()

            def log_message(self, *a):  # noqa: D401
                pass

            def do_POST(self):  # noqa: N802
                n = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(n)
                with _Inject.lk:
                    i = _Inject.hits
                    _Inject.hits += 1
                act = _Inject.plan[i] if i < len(_Inject.plan) else "ok"
                rid = _uuid.uuid4().hex
                if act == "ok":
                    body = {"Response": {"InstanceIdSet": [f"ins-{rid[:8]}"],
                                         "RequestId": rid}}
                else:
                    body = {"Response": {"Error": {"Code": act, "Message": "inj"},
                                         "RequestId": rid}}
                raw = _json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        inj = _THS(("127.0.0.1", 0), _Inject)
        inj_port = inj.server_address[1]
        _threading.Thread(target=inj.serve_forever, daemon=True).start()
        try:
            from tcloud_seckill.api import Volley as _Volley

            def _shoot(plan, threads=2, max_attempts=8, window=6.0):
                _Inject.plan = plan
                _Inject.hits = 0
                c = TencentCloudClient(cred, region="ap-guangzhou", endpoint="",
                                       scheme="http",
                                       connect_host=f"127.0.0.1:{inj_port}",
                                       verbose=False)
                v = _Volley(lambda i: c.cvm_run({"InstanceCount": 1},
                                                client_token="tok"),
                            threads=threads, target_ts=time.time(), window=window,
                            max_attempts=max_attempts, min_interval_ms=20,
                            verbose=False, log=lambda *_: None)
                return v.fire_all()

            o = _shoot(["ResourceInsufficient.SpecifiedProductSoldOut"] * 5 + ["ok"])
            check("售罄后可重试至成功", o.success, str(o.result))
            check("attempts 等于真实 HTTP 请求数",
                  o.attempts == _Inject.hits, f"{o.attempts} vs {_Inject.hits}")
            check("winner_attempts <= attempts",
                  o.winner_attempts <= o.attempts,
                  f"{o.winner_attempts} / {o.attempts}")

            # 注意：2 个 worker 是同一瞬间开火的，致命错误只能让
            # **已经收到它的那个**收手，另一个在途的请求收不回来。
            # 所以正确断言是"每个 worker 最多一枪"（attempts <= threads），
            # 而不是全局 attempts == 1 —— 后者物理上做不到。
            # ⚠️ 注入计划必须**全部**是致命码。早期版本写成
            # ["AuthFailure"] + ["ok"]*50，2 个 worker 同时开火时第 0 个
            # 吃致命码、第 1 个正好吃到 "ok" 并成功，于是断言时红时绿 ——
            # 这是个 flaky test，不是代码 bug。
            o = _shoot(["AuthFailure.SignatureFailure"] * 50, threads=2)
            check("AuthFailure 立即收手（每 worker <= 1 枪）",
                  (not o.success) and o.attempts <= 2, f"attempts={o.attempts}")

            o = _shoot(["InvalidParameterValue"] * 50, threads=2)
            check("InvalidParameter 立即收手（每 worker <= 1 枪）",
                  (not o.success) and o.attempts <= 2, f"attempts={o.attempts}")

            # InvalidAction（接口名/版本号写错）必须致命，不能无限重试
            o = _shoot(["InvalidAction"] * 50, threads=1, max_attempts=20)
            check("InvalidAction 立即收手（接口写错不重试）",
                  (not o.success) and o.attempts == 1, f"attempts={o.attempts}")

            # 网络错误必须可重试（本地断连不等于服务端拒绝）
            o = _shoot(["NetworkError"] * 2 + ["ok"], threads=1, max_attempts=10)
            check("NetworkError 可重试", o.success, f"attempts={o.attempts}")

            # 单线程时才能真正断言"只打了一枪"
            o = _shoot(["AuthFailure.SignatureFailure"] * 50, threads=1)
            check("单线程致命错误只打 1 枪", (not o.success) and o.attempts == 1,
                  f"attempts={o.attempts}")

            o = _shoot(["RequestLimitExceeded"] * 3 + ["ok"])
            check("限流可重试成功", o.success, str(o.result))
        finally:
            inj.shutdown()
            inj.server_close()

    finally:
        mock.terminate()
        try:
            mock.wait(timeout=5)
        except subprocess.TimeoutExpired:
            mock.kill()

    print("\n" + "=" * 56)
    print(f"通过 {len(PASS)} / {len(PASS) + len(FAIL)}")
    if FAIL:
        print("失败项:")
        for f in FAIL:
            print("  -", f)
        return 1
    print("全部通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
