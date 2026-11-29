#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
长时间稳定性测试（soak test，默认 60 分钟）。

跑法:
    python3 tests/run_soak.py --minutes 60 --out /tmp/soak.jsonl

它在**同一个进程**里起一个本地 mock，然后循环做五件事：

  P1 线上端点探活   每 20s 用假密钥打真实 cvm 端点。短测只能证明"协议对"，
                    长时间才能暴露"跑久了被限流 / DNS 变化 / 证书轮换 / 长连接被
                    中间设备掐断"这类只在时间维度上出现的问题。
  P2 开火时序精度   每 2min 让 sleep_until 瞄准 1.5s 后，量真实唤醒误差。
                    秒杀脚本的命门就是这几十毫秒，且它受 GC / 调度压力影响，
                    只有在长跑的后半程才看得出退化。
  P3 时钟漂移跟踪   每 5min 重新校准。本机晶振与腾讯云的偏差如果在一小时内单调
                    漂到几百毫秒，那"提前校准一次"的攻略就是假的 —— 必须现场证明
                    漂移速度，才能决定要不要在开火前再校准一次。
                    同时记录 uncertainty_ms（可行域宽度）和 via（ntp/http）：
                    只看 offset 抖 50ms 分不清是"真漂移"还是"这次测不准"，
                    而宽度突然变大才是链路劣化的真信号。
  P4 并发抢购压测   每 3min 打一轮完整 Volley（10 线程）到 mock，断言：
                    每轮只落 1 张订单、只返回 1 个 InstanceId、最终必成功。
                    这是对 ClientToken 幂等性的反复施压 —— 重复扣费是最贵的 bug，
                    一次通过不算数，要 20 次都通过。
  P5 资源泄漏采样   每 15s 采 RSS / 线程数 / fd 数。泄漏在这里表现为曲线斜率，
                    单次运行看不出来。

所有样本以 JSONL 写入 --out；每 60s 打一行滚动摘要；结束时输出分阶段统计。
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import threading
import time
import traceback
from http.server import ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

# 各阶段间隔（秒）；--scale 会整体缩放，方便先跑一遍 3 分钟的冒烟
BASE_INTERVALS = {
    "P1": 20.0,    # 线上探活
    "P2": 120.0,   # 时序精度
    "P3": 300.0,   # 时钟漂移
    "P4": 180.0,   # 并发抢购压测
    "P5": 15.0,    # 资源采样
}

FAKE_ID = "AKIDnotarealsecretid00000000000000"
FAKE_KEY = "notARealSecretKey00000000000000000"


# ---------------------------------------------------------------- 采样记录
class Recorder:
    def __init__(self, path: str) -> None:
        self.path = path
        self.fh = open(path, "w", encoding="utf-8") if path else None
        self.lock = threading.Lock()
        self.n = 0
        self.buckets: dict[str, list] = {}

    def add(self, phase: str, **kv) -> None:
        rec = {"t": time.time(), "phase": phase, **kv}
        with self.lock:
            self.n += 1
            self.buckets.setdefault(phase, []).append(rec)
            if self.fh:
                self.fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                self.fh.flush()

    def close(self) -> None:
        if self.fh:
            self.fh.close()


def pct(vals: list, p: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    k = max(0, min(len(s) - 1, int(round((p / 100.0) * (len(s) - 1)))))
    return s[k]


def rss_mb() -> float:
    try:
        with open("/proc/self/status", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024.0
    except OSError:
        pass
    return 0.0


def fd_count() -> int:
    try:
        return len(os.listdir("/proc/self/fd"))
    except OSError:
        return -1


# ---------------------------------------------------------------- 各阶段
def phase_probe(rec: Recorder, cli) -> None:
    """P1：真实端点探活，只记录，不抛异常。"""
    r = cli.cvm("DescribeZones", {})
    rec.add("P1", code=r.code, ms=round(r.elapsed_ms, 1),
            ok=r.ok, has_reqid=bool(r.request_id))


def phase_timing(rec: Recorder, clockmod) -> None:
    """P2：量 sleep_until 的真实唤醒误差（正=唤醒晚了）。"""
    from tcloud_seckill import clock as clockmod_dyn  # noqa: F401
    errs_us = []
    for _ in range(3):
        target = time.time() + 1.5
        clockmod.sleep_until(target, 0.0, spin_ms=30)
        # 用微秒记录：忙等的精度就在这个量级，用毫秒会被四舍五入成 0.0
        errs_us.append((time.time() - target) * 1e6)
    rec.add("P2", errors_us=[round(e, 1) for e in errs_us],
            max_us=round(max(errs_us), 1), avg_us=round(sum(errs_us) / len(errs_us), 1),
            max_ms=round(max(errs_us) / 1000.0, 4))


def phase_drift(rec: Recorder, clockmod, t0: float) -> None:
    """P3：重新校准，记录偏移随时间的变化。

    除了 offset 本身，必须同时记录 `uncertainty_ms`（区间法可行域宽度）：
    没有它，offset 抖 50ms 时你分不清是"真漂移"还是"这次测不准"。
    长跑里真正要抓的异常是「宽度突然变大」——那说明链路开始拥塞或某台
    服务器的 Date 头出了问题，此时靠 offset 绝对值看不出任何异常。
    """
    c = clockmod.measure(rounds=8)
    rec.add("P3", offset_ms=round(c.offset * 1000, 1),
            rtt_ms=round(c.rtt_ms, 1), spread_ms=round(c.spread_ms, 1),
            uncertainty_ms=round(c.uncertainty_ms, 1),
            lo_ms=round(c.bounds[0] * 1000, 1),
            hi_ms=round(c.bounds[1] * 1000, 1),
            hosts=len(c.hosts),
            samples=c.samples, elapsed_s=round(time.time() - t0, 1))


def phase_volley(rec: Recorder, cli, mock_state, seq: int) -> None:
    """P4：整轮并发抢购 + 幂等断言。

    每一轮内部同时验证**两条路径**，这是幂等的完整定义：
      * 新 token（真实场景）  -> 必须**新增恰好 1 张订单**；
      * 重复提交上一次的 token -> 必须**新增 0 张订单**，且回包里的
        InstanceId 与上一轮完全一致（服务端把上次结果原样重放）。
    只测前者会漏掉"重试变成重复下单"，只测后者会漏掉"根本没下单"。
    """
    from tcloud_seckill.api import Volley, _stable_token

    body = {
        "InstanceChargeType": "PREPAID",
        "InstanceType": "S5.MEDIUM4",
        "ImageId": "img-mock1234",
        "InstanceCount": 1,
        "Placement": {"Zone": "ap-guangzhou-3"},
        "InstanceChargePrepaid": {"Period": 12},
    }
    # 每轮用全新 token（一场抢购一个 token），保证"新单"路径每轮都被真正走到
    token = _stable_token({**body, "_soak_round": seq})

    with mock_state["lock"]:
        mock_state["fail_first"] = 40          # 让前面 40 枪都吃售罄
        mock_state["buys"] = 0
    before_orders = len(mock_state["orders"])

    def fire(idx: int):
        return cli.cvm_run(dict(body), client_token=token)

    t_fire = time.time() + 1.0
    v = Volley(fire, threads=10, target_ts=t_fire, window=12.0,
               max_attempts=300, verbose=False, log=lambda *_: None)
    outcome = v.fire_all()
    fire_ms = (outcome.first_ok_ts - t_fire) * 1000 if outcome.first_ok_ts else None

    with mock_state["lock"]:
        new_orders = len(mock_state["orders"]) - before_orders
        sold = mock_state["buys"]

    ids = outcome.instance_ids
    fresh_ok = bool(outcome.success) and len(ids) == 1 and new_orders == 1

    # ---- 幂等重放：拿同一个 token 再打一次，必须不产生新订单 ----
    with mock_state["lock"]:
        orders_before_replay = len(mock_state["orders"])
    replay = cli.cvm_run(dict(body), client_token=token)
    with mock_state["lock"]:
        replay_new = len(mock_state["orders"]) - orders_before_replay
    replay_ids = replay.data.get("InstanceIdSet") or []
    replay_ok = bool(replay.ok) and replay_new == 0 and replay_ids == ids

    rec.add("P4", seq=seq, ok=(fresh_ok and replay_ok),
            success=outcome.success, unique_ids=len(set(ids)),
            new_orders=new_orders, attempts=outcome.attempts,
            winner_attempts=outcome.winner_attempts,
            sold_out_hits=sold, ms=round(fire_ms, 1) if fire_ms else None,
            replay_new_orders=replay_new, replay_same_ids=(replay_ids == ids),
            replay_ok=replay.ok)
    if not (fresh_ok and replay_ok):
        rec.add("P4_FAIL", seq=seq, success=outcome.success, ids=ids,
                new_orders=new_orders, attempts=outcome.attempts,
            winner_attempts=outcome.winner_attempts,
                replay_new=replay_new, replay_ids=replay_ids,
                replay_code=replay.code,
                message=str(outcome.result)[:300] if outcome.result else "")


def phase_resources(rec: Recorder, t0: float) -> None:
    """P5：RSS / 线程 / fd。"""
    rec.add("P5", rss_mb=round(rss_mb(), 1), threads=threading.active_count(),
            fds=fd_count(), elapsed_s=round(time.time() - t0, 1))


# ---------------------------------------------------------------- 主流程
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=60.0, help="总时长（分钟）")
    ap.add_argument("--out", default="", help="JSONL 输出路径")
    ap.add_argument("--scale", type=float, default=1.0,
                    help="阶段间隔缩放，<1 表示加速（冒烟用）")
    ap.add_argument("--port", type=int, default=0)
    args = ap.parse_args()

    import mock_server  # noqa: E402  同目录
    from tcloud_seckill import clock
    from tcloud_seckill.api import TencentCloudClient
    from tcloud_seckill.signer import Credential

    total = max(30.0, args.minutes * 60.0)
    intervals = {k: max(2.0, v * args.scale) for k, v in BASE_INTERVALS.items()}

    # ---- 起 in-process mock（线程），真实端点和 mock 用不同 client ----
    port = args.port
    if not port:
        import socket
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
    mock_state = mock_server.STATE
    with mock_state["lock"]:
        mock_state.update({"fail_first": 40, "buys": 0, "attempts": 0,
                           "success": 0, "orders": {}, "paid": 0,
                           "dup_token_hits": 0})
    srv = ThreadingHTTPServer(("127.0.0.1", port), mock_server.Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    rec = Recorder(args.out)
    t0 = time.time()
    deadline = t0 + total

    # 两个 client：线上（无 connect_host）与本地 mock
    real_cli = TencentCloudClient(Credential(FAKE_ID, FAKE_KEY), region="ap-guangzhou",
                                  timeout=10, verbose=False)
    mock_cli = TencentCloudClient(
        Credential(mock_server.SECRET_ID, mock_server.SECRET_KEY),
        region="ap-guangzhou", connect_host=f"127.0.0.1:{port}",
        scheme="http", timeout=8, verbose=False)

    base_rss = rss_mb()
    base_fd = fd_count()
    print(f"soak 启动：{total/60:.1f} 分钟  mock=127.0.0.1:{port}  "
          f"jsonl={args.out or '(不写文件)'}", flush=True)
    print(f"baseline: rss={base_rss:.1f}MB fd={base_fd} threads={threading.active_count()}",
          flush=True)
    print(f"间隔: " + " ".join(f"{k}={v:.1f}s" for k, v in intervals.items()), flush=True)

    next_at = {k: t0 for k in intervals}
    seq = 0
    p1_err = p2_worst = 0.0
    last_summary = t0
    phase_hits = {k: 0 for k in intervals}

    try:
        while time.time() < deadline:
            now = time.time()
            ran = False
            for ph in ("P5", "P1", "P2", "P4", "P3"):
                if now < next_at[ph]:
                    continue
                next_at[ph] = now + intervals[ph]
                phase_hits[ph] += 1
                ran = True
                try:
                    if ph == "P1":
                        phase_probe(rec, real_cli)
                    elif ph == "P2":
                        phase_timing(rec, clock)
                    elif ph == "P3":
                        phase_drift(rec, clock, t0)
                    elif ph == "P4":
                        seq += 1
                        phase_volley(rec, mock_cli, mock_state, seq)
                    elif ph == "P5":
                        phase_resources(rec, t0)
                except Exception as exc:  # noqa: BLE001
                    rec.add("ERR", phase=ph, err=f"{type(exc).__name__}: {exc}",
                            tb=traceback.format_exc()[-600:])
                    print(f"  [{ph}] 异常: {type(exc).__name__}: {exc}", flush=True)

            # 每 60s 一行滚动摘要
            if now - last_summary >= 60:
                last_summary = now
                p1 = [r["ms"] for r in rec.buckets.get("P1", [])]
                p1_bad = [r["code"] for r in rec.buckets.get("P1", [])
                          if r["code"] != "AuthFailure.SecretIdNotFound"]
                p2 = [r["max_us"] for r in rec.buckets.get("P2", [])]
                p4 = rec.buckets.get("P4", [])
                p4_bad = [r for r in p4 if not r["ok"]]
                p3 = [r["offset_ms"] for r in rec.buckets.get("P3", [])]
                el = (now - t0) / 60
                print(f"[{el:5.1f}m] P1 n={len(p1)} p95={pct(p1,95):.0f}ms "
                      f"异常={len(p1_bad)} | P2 n={len(p2)} worst={max(p2) if p2 else 0:.1f}us "
                      f"| P4 n={len(p4)} 失败={len(p4_bad)} "
                      f"| P3 offset={p3[-1] if p3 else 0:+.0f}ms "
                      f"| rss={rss_mb():.1f}MB fd={fd_count()}", flush=True)
                if p1_bad:
                    print(f"        P1 异常码: {sorted(set(p1_bad))}", flush=True)
                if p4_bad:
                    print(f"        P4 失败: {p4_bad[-1]}", flush=True)
            if not ran:
                time.sleep(0.2)
    except KeyboardInterrupt:
        print("\n收到中断，输出阶段统计…", flush=True)
    finally:
        srv.shutdown()

    # ---------------- 终局报告 ----------------
    el = (time.time() - t0) / 60.0
    p1 = [r["ms"] for r in rec.buckets.get("P1", [])]
    p1_bad = [r for r in rec.buckets.get("P1", [])
              if r["code"] != "AuthFailure.SecretIdNotFound"]
    # P2 是忙等精度，单位必须是**微秒**；写字段是 errors_us / max_us。
    # 这里曾读 errors_ms 导致跑满后终局报告 KeyError（滚动摘要读 max_us
    # 一直没事，只有结束那一刻才炸）—— 单位改动必须两头一起改。
    p2 = [r["max_us"] for r in rec.buckets.get("P2", [])]
    p2all = [e for r in rec.buckets.get("P2", []) for e in r["errors_us"]]
    p3 = [(r["elapsed_s"] / 60.0, r["offset_ms"]) for r in rec.buckets.get("P3", [])]
    p4 = rec.buckets.get("P4", [])
    p4_bad = [r for r in p4 if not r["ok"]]
    p5 = rec.buckets.get("P5", [])
    errs = rec.buckets.get("ERR", [])

    print("\n" + "=" * 66, flush=True)
    print(f"SOAK 报告  实际运行 {el:.1f} 分钟  样本 {rec.n} 条", flush=True)
    print("=" * 66, flush=True)

    print(f"\n[P1] 线上端点探活  n={len(p1)}")
    if p1:
        print(f"     延迟 p50={pct(p1,50):.0f}ms p95={pct(p1,95):.0f}ms "
              f"max={max(p1):.0f}ms")
        print(f"     完好率 {(1-len(p1_bad)/len(p1))*100:.2f}%  "
              f"异常码 {sorted(set(r['code'] for r in p1_bad)) or '无'}")

    print(f"\n[P2] 开火时序误差(微秒)  n={len(p2all)}")
    if p2all:
        print(f"     p50={pct(p2all,50):+.1f}us p95={pct(p2all,95):+.1f}us "
              f"max={max(p2all):+.1f}us min={min(p2all):+.1f}us  "
              f"(= {max(p2all)/1000:.4f}ms)")

    print(f"\n[P3] 时钟漂移跟踪  n={len(p3)}")
    if len(p3) >= 2:
        drift = p3[-1][1] - p3[0][1]
        mins = max(0.01, p3[-1][0] - p3[0][0])
        print("     时刻(分) -> offset(ms): " +
              "  ".join(f"{m:.0f}->{o:+.0f}" for m, o in p3[:12]))
        print(f"     首末漂移 {drift:+.1f}ms / {mins:.1f}min "
              f"= {drift/mins:+.2f}ms/min")

    print(f"\n[P4] 并发抢购压测（幂等施压）  n={len(p4)}  失败={len(p4_bad)}")
    if p4:
        print(f"     平均尝试 {statistics.mean(r['attempts'] for r in p4):.1f} 次/轮")
        print(f"     每轮新单恰好 1 张: {all(r['new_orders']==1 for r in p4)}")
        print(f"     每轮重放 0 张新单: {all(r['replay_new_orders']==0 for r in p4)}")
        print(f"     每轮重放回包同 ID: {all(r['replay_same_ids'] for r in p4)}")
        print(f"     每轮唯一 InstanceId 全为 1: "
              f"{all(r['unique_ids']==1 for r in p4)}")
        print(f"     全部成功: {all(r['success'] for r in p4)}")
    if p4_bad:
        for b in p4_bad[-3:]:
            print(f"     ! 失败轮 seq={b['seq']} {b}")

    print(f"\n[P5] 资源曲线  n={len(p5)}")
    if p5:
        print(f"     RSS   {p5[0]['rss_mb']:.1f} -> {p5[-1]['rss_mb']:.1f} MB "
              f"(峰值 {max(r['rss_mb'] for r in p5):.1f})")
        print(f"     线程  {p5[0]['threads']} -> {p5[-1]['threads']} "
              f"(峰值 {max(r['threads'] for r in p5)})")
        print(f"     fd    {p5[0]['fds']} -> {p5[-1]['fds']} "
              f"(峰值 {max(r['fds'] for r in p5)})")

    print(f"\n[阶段命中] " + " ".join(f"{k}={v}" for k, v in phase_hits.items()))
    if errs:
        print(f"\n[未预期异常] {len(errs)} 次")
        for e in errs[:5]:
            print(f"     {e.get('phase')}: {e.get('err')}")

    verdict = (not p1_bad and not p4_bad and not errs)
    print("\n" + "=" * 66)
    print("结论: " + ("全部通过 ✅" if verdict else "存在问题 ❌"))
    print("=" * 66)
    rec.close()
    return 0 if verdict else 1


if __name__ == "__main__":
    sys.exit(main())
