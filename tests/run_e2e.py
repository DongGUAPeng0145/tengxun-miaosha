#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""端到端测试：真正调 CLI 子命令，而不是调库函数。

`run_selftest.py` 测的是各个模块的契约（signer/api/webmode/clock 的输入输出），
本文件测的是**它们被 `cli.py` 串起来之后还对不对** —— 那段胶水代码最容易出问题：
参数拼错、payload 少字段、支付串错接口、退出码不对，单元测试一个都抓不到。

覆盖：
  E1 api 模式全链路：校准 -> 预热 -> 并发开火 -> 拿 InstanceId -> 自动支付
  E2 probe 模式：只读查询，绝不能下单
  E3 配置校验：密钥/规格缺失时必须拒绝启动并给出可读原因
  E4 web 模式：cURL 模板回放 + 成功判定

跑法:  python3 tests/run_e2e.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

PASS, FAIL = [], []


def check(name: str, ok: bool, detail: str = "") -> None:
    (PASS if ok else FAIL).append(name)
    print(f"  {'✅' if ok else '❌'} {name}" + (f"  <- {detail}" if detail and not ok else ""))


def write_cfg(port: int, *, start_in: float = 3.0, product: str = "cvm",
              auto_pay: bool = True, extra: str = "") -> str:
    start = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() + start_in))
    cfg = f'''mode: api
cred:
  secret_id: "AKIDmockmockmockmockmockmock"
  secret_key: "mockSecretKey0123456789abcdefghij"
api:
  endpoint: ""
  connect_host: "127.0.0.1:{port}"
  scheme: "http"
target:
  product: {product}
  region: ap-guangzhou
  zone: "ap-guangzhou-3"
  instance_type: S5.MEDIUM4
  image_id: img-mock1234
  period_months: 12
  count: 1
  allow_zone_fallback: false
timing:
  start_at: "{start}"
  lead_ms: 80
  window_sec: 8
  calibrate: false
shot:
  threads: 4
  min_interval_ms: 40
  max_attempts: 6
  timeout_sec: 4
  auto_pay: {str(auto_pay).lower()}
  prewarm_sec: 1
{extra}'''
    fd, path = tempfile.mkstemp(suffix=".yaml")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(cfg)
    return path


def run_cli(*args: str, timeout: int = 90) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "tcloud_seckill", *args],
                          capture_output=True, text=True, timeout=timeout, cwd=ROOT)


def main() -> int:
    from tcloud_seckill.api import _stable_token  # noqa: F401  (确认包可导入)

    port = 4412
    mock = subprocess.Popen([sys.executable, os.path.join(HERE, "mock_server.py"),
                             "--port", str(port)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(1.2)
    cfg_paths = []
    try:
        # ---------------- E1: api 模式全链路 ----------------
        print("\n[E1] api 模式全链路（下单 + 自动支付）")
        cfg = write_cfg(port)
        cfg_paths.append(cfg)
        urllib.request.urlopen(f"http://127.0.0.1:{port}/reset", data=b"", timeout=5).read()
        r = run_cli("api", "-c", cfg)
        check("CLI 退出码 0", r.returncode == 0, f"rc={r.returncode}")
        check("拿到 InstanceId", "抢购成功" in r.stdout and "ins-mock" in r.stdout,
              r.stdout[-300:])
        check("自动支付走通", "已支付" in r.stdout, r.stdout[-300:])
        check("耗时非负数（回归保护）",
              "下单耗时 +" in r.stdout, r.stdout[-300:])
        # 幂等：整场只应产生 1 张订单
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/state", timeout=5) as resp:
            st = json.load(resp)
        check("并发多枪只落 1 张订单", len(st.get("orders", {})) == 1,
              f"orders={len(st.get('orders', {}))}")

        # ---------------- E1b: 轻量（lighthouse）分支 ----------------
        # 轻量走的是完全独立的接口(CreateInstances)与 payload builder，
        # CVM 那条路通了不代表这条通。
        print("\n[E1b] lighthouse 分支（CreateInstances）")
        lh = write_cfg(port, product="lighthouse")
        cfg_paths.append(lh)
        txt = open(lh, encoding="utf-8").read().replace(
            "  instance_type: S5.MEDIUM4\n", "").replace(
            "  image_id: img-mock1234\n", "").replace(
            "  period_months: 12\n",
            '  bundle_id: "bundle-mock123"\n'
            '  blueprint_id: "lhbp-mock123"\n'
            "  period_months: 12\n")
        open(lh, "w", encoding="utf-8").write(txt)
        urllib.request.urlopen(f"http://127.0.0.1:{port}/reset", data=b"", timeout=5).read()
        r = run_cli("api", "-c", lh)
        check("lighthouse 退出码 0", r.returncode == 0, f"rc={r.returncode}\n{(r.stdout+r.stderr)[-400:]}")
        check("lighthouse 走 CreateInstances",
              "CreateInstances" in r.stdout, r.stdout[-300:])
        check("lighthouse 也拿到 InstanceId", "ins-mock" in r.stdout, r.stdout[-300:])

        # ---------------- E2: probe 只读 ----------------
        print("\n[E2] probe 模式（只读，不许下单）")
        urllib.request.urlopen(f"http://127.0.0.1:{port}/reset", data=b"", timeout=5).read()
        r = run_cli("probe", "-c", cfg)
        check("probe 退出码 0", r.returncode == 0, f"rc={r.returncode}")
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/state", timeout=5) as resp:
            st = json.load(resp)
        check("probe 没有产生任何订单", len(st.get("orders", {})) == 0,
              f"orders={len(st.get('orders', {}))}")

        # ---------------- E3: 配置校验 ----------------
        print("\n[E3] 配置校验必须拦住明显错误")
        bad = write_cfg(port)
        cfg_paths.append(bad)
        txt = open(bad, encoding="utf-8").read().replace(
            '"AKIDmockmockmockmockmockmock"', '"AKIDxxxx"').replace(
            '"mockSecretKey0123456789abcdefghij"', '"xxxx"')
        open(bad, "w", encoding="utf-8").write(txt)
        r = run_cli("api", "-c", bad, timeout=30)
        check("占位密钥被拒绝（退出码非 0）", r.returncode != 0, f"rc={r.returncode}")
        check("给出了可读的错误原因",
              "配置错误" in r.stdout or "配置错误" in r.stderr,
              (r.stdout + r.stderr)[-300:])

        # ---------------- E4: web 模式 ----------------
        print("\n[E4] web 模式（cURL 模板回放）")
        tpl = {
            "url": f"http://127.0.0.1:{port}/cgi-bin/deal",
            "method": "POST",
            "headers": {"content-type": "application/x-www-form-urlencoded"},
            "body": "goodsId=1234&count=1",
            "success_json_key": "code",
            "success_json_value": 0,
            "fail_keywords": ["售罄", "sold out"],
        }
        fd, tpl_path = tempfile.mkstemp(suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(tpl, fh)
        cfg_paths.append(tpl_path)
        web_cfg = write_cfg(port, start_in=2.0, extra=f'''
web:
  template_path: "{tpl_path}"
  cookie: ""
  threads: 3
  window_sec: 6
''').replace("mode: api", "mode: web")
        cfg_paths.append(web_cfg)
        urllib.request.urlopen(f"http://127.0.0.1:{port}/reset", data=b"", timeout=5).read()
        r = run_cli("web", "-c", web_cfg)
        check("web 模式退出码 0", r.returncode == 0, f"rc={r.returncode}\n{(r.stdout+r.stderr)[-500:]}")
        check("web 模式判定成功", "成功" in r.stdout, r.stdout[-300:])

    finally:
        mock.terminate()
        try:
            mock.wait(timeout=5)
        except subprocess.TimeoutExpired:
            mock.kill()
        for p in cfg_paths:
            try:
                os.unlink(p)
            except OSError:
                pass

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
