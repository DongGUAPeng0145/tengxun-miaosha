#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Web 模式：回放浏览器下单请求。

为什么需要它？
  腾讯云秒杀活动价（38 元/年这类）**只认活动页下单链路**：
  浏览器 -> 选配置 -> 领券 -> POST /cgi-bin/deal。
  API 直连买不到折扣价，所以真正的"抢"必须复刻这条 HTTP 请求。

本模块做三件事:
  1) capture : 用 Playwright 打开活动页，扫码登录后点一次"立即购买"，
               拦截并保存最后一次 /deal 请求(URL/Header/Cookie/Body)。
  2) import_curl : 嫌麻烦就直接在 DevTools 里右键 Copy as cURL 粘进来。
  3) replay  : 到点并发重放，按响应规则判定成功。

模板里的占位符（到点重放前会被替换）:
  {{TS}}      毫秒时间戳
  {{TS_SEC}}  秒级时间戳
  {{UUID}}    随机 uuid4 hex
  {{RAND}}    18 位随机数字
  {{NONCE}}   16 位十六进制
"""
from __future__ import annotations

import json
import random
import re
import shlex
import time
import uuid
from threading import local as threading_local
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests

PLACEHOLDERS = {
    "{{TS}}": lambda: str(int(time.time() * 1000)),
    "{{TS_SEC}}": lambda: str(int(time.time())),
    "{{UUID}}": lambda: uuid.uuid4().hex,
    "{{RAND}}": lambda: "".join(random.choices("0123456789", k=18)),
    "{{NONCE}}": lambda: uuid.uuid4().hex[:16],
}


def render(text: str) -> str:
    for key, fn in PLACEHOLDERS.items():
        if key in text:
            text = text.replace(key, fn())
    return text


# --------------------------------------------------------------------------
@dataclass
class RequestTemplate:
    url: str
    method: str = "POST"
    headers: Dict[str, str] = field(default_factory=dict)
    body: str = ""
    # 成功判定
    success_json_key: str = "code"        # 响应 JSON 里判定用的字段
    success_json_value: Any = 0           # 命中即成功
    success_contains: str = ""            # 或：响应文本包含该串
    fail_keywords: List[str] = field(default_factory=lambda: [
        "已售罄", "售罄", "soldOut", "SoldOut", "库存不足", "抢购结束", "活动已结束",
    ])
    note: str = ""
    # 请求体是 JSON 时，可在这里放 {占位符} 模板，到点填充
    body_json_template: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "RequestTemplate":
        allowed = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in d.items() if k in allowed})

    @classmethod
    def load(cls, path: str) -> "RequestTemplate":
        with open(path, "r", encoding="utf-8") as fh:
            return cls.from_dict(json.load(fh))

    def dump(self, path: str) -> None:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(self.__dict__, fh, ensure_ascii=False, indent=2)

    def build(self) -> Tuple[str, str, Dict[str, str], str]:
        """渲染占位符，返回 (url, method, headers, body)。"""
        headers = {k: render(v) for k, v in self.headers.items()}
        if self.body_json_template:
            body = render(json.dumps(self.body_json_template, ensure_ascii=False))
        else:
            body = render(self.body)
        return render(self.url), self.method.upper(), headers, body

    def judge(self, status: int, text: str) -> Tuple[bool, str]:
        # 服务端 JSON 可能把中文转义成 \uXXXX，这里再解一次码后判断
        if text.strip()[:1] in ("{", "["):
            try:
                text_for_kw = text + json.dumps(json.loads(text), ensure_ascii=False)
            except ValueError:
                text_for_kw = text
        else:
            text_for_kw = text
        low = text_for_kw.lower()
        for kw in self.fail_keywords:
            if kw.lower() in low:
                return False, f"sold-out({kw})"
        if self.success_contains and self.success_contains in text:
            return True, "contains-match"
        try:
            data = json.loads(text)
        except ValueError:
            if status >= 400:
                return False, f"http{status}"
            return False, "not-json"
        # 支持 a>b>c 的点路径
        cur: Any = data
        for part in self.success_json_key.split(">"):
            part = part.strip()
            if part == "":
                continue
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            elif isinstance(cur, list) and part.isdigit():
                cur = cur[int(part)]
            else:
                return False, f"no-field:{self.success_json_key}"
        if cur == self.success_json_value or str(cur) == str(self.success_json_value):
            return True, "json-match"
        return False, f"json={cur}"


# --------------------------------------------------------------------------
def parse_curl(raw: str) -> RequestTemplate:
    """解析 DevTools 拷出来的 cURL(bash 语法)。"""
    raw = raw.strip()
    if raw.startswith("$"):
        raw = raw[1:]
    raw = raw.replace("\\\n", " ").replace("^\n", " ").replace("`\n", " ")
    parts = shlex.split(raw)
    url, method, headers, body = "", "POST", {}, ""
    i = 1
    while i < len(parts):
        p = parts[i]
        if p in ("-H", "--header") and i + 1 < len(parts):
            k, _, v = parts[i + 1].partition(":")
            headers[k.strip()] = v.strip()
            i += 2
        elif p in ("-b", "--cookie") and i + 1 < len(parts):
            headers["Cookie"] = parts[i + 1]
            i += 2
        elif p in ("-X", "--request") and i + 1 < len(parts):
            method = parts[i + 1].upper()
            i += 2
        elif p in ("--data", "--data-raw", "--data-binary", "-d") and i + 1 < len(parts):
            body = parts[i + 1]
            method = "POST"
            i += 2
        elif p.startswith("http"):
            url = p
            i += 1
        elif p in ("--compressed", "-k", "--insecure", "-s", "--silent", "--location", "-L"):
            i += 1
        else:
            i += 1
    headers.pop("Content-Length", None)
    headers.pop("Host", None)
    return RequestTemplate(url=url, method=method, headers=headers, body=body)


# --------------------------------------------------------------------------
@dataclass
class ReplayResult:
    ok: bool
    reason: str
    status: int = 0
    text: str = ""
    elapsed_ms: float = 0.0
    ts: float = 0.0


class Replayer:
    """并发重放器，与 api.Volley 同构的屏障式开火。"""

    def __init__(
        self,
        tpl: RequestTemplate,
        *,
        threads: int = 12,
        timeout: float = 5.0,
        proxy: Optional[str] = None,
        min_interval_ms: float = 30.0,
        log: Callable[[str], None] = print,
        verbose: bool = True,
    ) -> None:
        self.tpl = tpl
        self.threads = threads
        self.timeout = timeout
        self.proxies = {"http": proxy, "https": proxy} if proxy else None
        self.min_interval_ms = min_interval_ms
        self.log = log
        self.verbose = verbose
        self._tls = threading_local()

    def _get_session(self) -> requests.Session:
        sess = getattr(self._tls, "sess", None)
        if sess is None:
            sess = requests.Session()
            adapter = requests.adapters.HTTPAdapter(pool_connections=8, pool_maxsize=16,
                                                    max_retries=0)
            sess.mount("https://", adapter)
            sess.mount("http://", adapter)
            self._tls.sess = sess
        return sess

    def fire_once(self) -> ReplayResult:
        url, method, headers, body = self.tpl.build()
        sess = self._get_session()
        t0 = time.perf_counter()
        try:
            r = sess.request(
                method, url, headers=headers, data=body.encode("utf-8"),
                timeout=self.timeout, proxies=self.proxies,
            )
            elapsed = (time.perf_counter() - t0) * 1000
            ok, reason = self.tpl.judge(r.status_code, r.text)
            return ReplayResult(ok, reason, r.status_code, r.text[:4000], elapsed, time.time())
        except requests.RequestException as exc:
            return ReplayResult(False, f"net:{exc}"[:160], 0, "",
                                (time.perf_counter() - t0) * 1000, time.time())

    def run(self, target_ts: float, window: float = 30.0,
            clock_offset: float = 0.0) -> ReplayResult:
        import threading

        stop = threading.Event()
        winner: List[ReplayResult] = []
        lock = threading.Lock()
        barrier = threading.Barrier(self.threads + 1)

        def worker(idx: int) -> None:
            try:
                barrier.wait(timeout=max(1.0, window + 30))
            except threading.BrokenBarrierError:
                return
            while not stop.is_set():
                res = self.fire_once()
                if self.verbose:
                    self.log(f"  #{idx:02d} ok={res.ok} {res.reason:<28} "
                             f"{res.status} {res.elapsed_ms:6.1f}ms")
                if res.ok:
                    with lock:
                        if not winner:
                            winner.append(res)
                            stop.set()
                    return
                if self.min_interval_ms:
                    time.sleep(self.min_interval_ms / 1000.0)

        ths = [threading.Thread(target=worker, args=(i,), daemon=True)
               for i in range(self.threads)]
        for t in ths:
            t.start()

        from . import clock
        clock.sleep_until(target_ts, clock_offset)
        if self.verbose:
            self.log("[fire] web 模式放闸")
        try:
            barrier.wait(timeout=5)
        except threading.BrokenBarrierError:
            pass

        deadline = time.time() + window
        while time.time() < deadline and not stop.is_set():
            time.sleep(0.02)
        stop.set()
        for t in ths:
            t.join(timeout=2)
        if winner:
            return winner[0]
        return ReplayResult(False, "timeout", ts=time.time())


# --------------------------------------------------------------------------
def capture_with_playwright(
    template_path: str = "template.json",
    activity_url: str = "https://buy.cloud.tencent.com/",
    match: str = "deal",
    timeout_sec: int = 600,
    headless: bool = False,
) -> RequestTemplate:
    """打开浏览器 -> 扫码登录 -> 你手动点到"提交订单"前一步 -> 自动抓包保存。

    之所以要人工点：活动页的领券/资格校验是动态 JS，脚本复刻容易漏参数；
    让真人走一遍，我们只负责把最后一跳的请求原样记下来。
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:  # pragma: no cover
        raise SystemExit(
            "缺少 playwright：pip install playwright && playwright install chromium\n"
            "或者不用它，直接用 `--import-curl` 粘贴 DevTools 的 cURL。"
        ) from exc

    captured: List[Dict[str, Any]] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless, args=["--disable-blink-features=AutomationControlled"])
        ctx = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
            ),
            locale="zh-CN",
        )
        page = ctx.new_page()

        def on_request(req) -> None:
            if match in req.url and req.method in ("POST", "GET"):
                try:
                    body = req.post_data or ""
                except Exception:  # noqa: BLE001
                    body = ""
                captured.append({
                    "url": req.url,
                    "method": req.method,
                    "headers": dict(req.headers),
                    "body": body,
                    "at": datetime.now().isoformat(timespec="seconds"),
                })
                print(f"\n[capture] {req.method} {req.url[:120]}  body={body[:200]}")

        page.on("request", on_request)
        page.goto(activity_url, wait_until="domcontentloaded")
        print("\n>>> 浏览器已打开：请扫码登录，进入秒杀活动页，选好配置，")
        print(">>> 点到「提交订单/立即购买」前一步即可（不必真付款）。")
        print(f">>> 抓到含 '{match}' 的请求后自动保存；{timeout_sec}s 无动作则退出。\n")
        deadline = time.time() + timeout_sec
        while time.time() < deadline and not captured:
            page.wait_for_timeout(500)
        browser.close()

    if not captured:
        raise SystemExit("没有抓到任何匹配请求，检查 match 关键字或活动页地址")
    last = captured[-1]
    tpl = RequestTemplate(
        url=last["url"],
        method=last["method"],
        headers={k: v for k, v in last["headers"].items()
                 if k.lower() not in ("content-length", "host", ":authority", ":method", ":path", ":scheme")},
        body=last["body"],
        note=f"captured@{last['at']} from {activity_url}",
    )
    tpl.dump(template_path)
    print(f"\n[capture] 已保存 {len(captured)} 条，取最后一条 -> {template_path}")
    print("[capture] 建议先在浏览器里手动跑一次确认能下单，再交给脚本并发。")
    return tpl
