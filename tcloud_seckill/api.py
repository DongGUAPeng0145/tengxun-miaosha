#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
腾讯云 API v3 客户端（仅标准库 + requests）。

覆盖抢购用得到的三个服务（**必须按服务分域，共用一个域名会 InvalidAction**）:
  * CVM        云服务器        cvm.tencentcloudapi.com         2017-03-12
  * Lighthouse 轻量应用服务器   lighthouse.tencentcloudapi.com  2020-03-24
  * Billing    费用中心(订单/支付) billing.tencentcloudapi.com   2018-07-09

  实测：用 api.tencentcloudapi.com 发 X-TC-Action=DescribeZones 会返回
  InvalidAction（公共域名不按 service 字段分发），必须换成服务专属域名。

核心用途:
  1) 秒杀前便宜地"预热"：查库存/查价格，确认参数没写错；
  2) 到点后并发建机：CVM=RunInstances，Lighthouse=CreateInstances，
     返回 InstanceIdSet 即建单成功；
  3) 建单后订单是"待支付"状态，可选立刻调 billing.PayDeals 扣款。

⚠️ 秒杀商品(活动价)必须由活动页领券/下单才能拿到折扣价。
   API 直连拿到的是**官网按量/包年原价**，适合"库存型"秒杀（库存释放窗口窄、
   到手价无争议的场次），或者作为兜底：原价下单占住机器，活动期间再走客服
   补差。请先 `--dry-run` 用 InquiryPriceRunInstances 核对实付金额。
"""
from __future__ import annotations

import hashlib
import json
import random
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

import requests

from . import clock
from .signer import Credential, body_json, sign_request

# 服务 -> 专属请求域名。**不能**共用一个 api.tencentcloudapi.com：
# 公共域名只按 X-TC-Action 找接口、不按 service 分发，实测会返回
#   InvalidAction: The request action=`DescribeZones` is invalid or not found
# 各服务的版本号也各不相同，一并放在这里，避免散落各处写错。
SERVICE_HOSTS = {
    "cvm": "cvm.tencentcloudapi.com",
    "lighthouse": "lighthouse.tencentcloudapi.com",
    "billing": "billing.tencentcloudapi.com",
}
SERVICE_VERSIONS = {
    "cvm": "2017-03-12",
    "lighthouse": "2020-03-24",   # 曾误写 2022-03-08，该版本不存在
    "billing": "2018-07-09",
}


def _stable_token(payload: Dict[str, Any]) -> str:
    """由下单参数派生一个**确定性**的 ClientToken。

    腾讯云的 ClientToken 幂等是按它去重的：同一 token 重复提交只会生成一单。
    如果每次 fire 都 uuid4()，N 个线程 = N 张订单 = N 次扣费，
    这是秒杀脚本最贵的 bug。这里用参数哈希，保证同一场抢购内恒定。
    """
    key = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]

# 重试判据只用**黑名单**（见 ApiResult.retryable）。
# 不用白名单的原因：秒杀里"没抢到"的形态太多（售罄/限流/系统繁忙/网络抖动/
# 服务端新加的错误码），白名单会把没见过但可恢复的情况误判成致命，
# 而真正致命的（鉴权/参数/余额）形态很稳定，全在下面的黑名单里。
#
# 常见可重试码（仅作参考，不在代码里判断）：
#   RequestLimitExceeded / RequestLimitExceeded.AllRuleQuota
#   InternalError / InternalError.CallOtherApiError
#   ServiceUnavailable / FailedOperation.SystemBusy
#   ResourceInsufficient / ResourceInsufficient.SpecifiedProductSoldOut
#   FailedOperation.InstanceOperationFailed / NetworkError(本地产生)
#
# 明确"别再打了"的错误码
FATAL_CODES = {
    "AuthFailure",
    "AuthFailure.SignatureFailure",
    "AuthFailure.SecretIdNotFound",
    "AuthFailure.TokenFailure",
    "AuthFailure.MFAFailure",
    "UnauthorizedOperation",
    "InvalidParameter",
    "InvalidParameterValue",
    "InvalidParameter.ClusterNotFound",
    "FailedOperation.NotEnoughBalance",
    "FailedOperation.UserNotVerified",
    "LimitExceeded",
    "UnsupportedOperation",
    "ResourcesSoldOut",
    # 接口名/版本号/域名写错时服务端返回的码。**必须致命**：
    # 这是"请求本身不合法"，重试一万次也是同样的结果，只会白烧配额。
    "InvalidAction",
    "InvalidVersion",
    "MissingParameter",
    "UnknownParameter",
    "InternalError.ActionNotFound",
}

# 前缀也致命的码：腾讯云常给 "InvalidParameterValue.xxx" 这类子码
FATAL_PREFIXES = ("AuthFailure", "InvalidParameter", "UnauthorizedOperation",
                  "LimitExceeded", "UnsupportedOperation")


@dataclass
class ApiResult:
    ok: bool
    action: str
    code: str = ""
    message: str = ""
    data: Dict[str, Any] = field(default_factory=dict)
    request_id: str = ""
    elapsed_ms: float = 0.0
    raw: Optional[requests.Response] = None

    @property
    def retryable(self) -> bool:
        if self.ok:
            return False
        if self.code in FATAL_CODES or self.code.startswith(FATAL_PREFIXES):
            return False
        # 唯一的重试判据：**黑名单**。不在 FATAL_CODES 里的一律重试。
        # 理由：秒杀里 "没抢到" 的形态太多（售罄/限流/系统繁忙/网络抖动/
        # 未知的新错误码），用白名单会把没见过但可恢复的情况误判成致命；
        # 而真正致命的（鉴权失败/参数非法/余额不足）全在 FATAL_CODES 里，
        # 重试它们只会白烧配额。
        # 注意 NetworkError 是**本地**产生的（连接被拒/超时/TLS 抖动），
        # 不在黑名单里，所以天然可重试 —— 这正是想要的。
        return True

    def __str__(self) -> str:
        tag = "OK " if self.ok else "ERR"
        return f"[{tag}] {self.action:<28} {self.code or '-':<38} {self.elapsed_ms:6.1f}ms {self.message[:80]}"


class TencentCloudClient:
    """极简 API v3 客户端，线程安全（requests.Session 每线程一份）。"""

    def __init__(
        self,
        cred: Credential,
        *,
        region: str = "",
        endpoint: str = "",
        connect_host: str = "",
        scheme: str = "https",
        timeout: float = 5.0,
        clock_offset: float = 0.0,
        proxy: Optional[str] = None,
        verbose: bool = True,
    ) -> None:
        self.cred = cred
        self.region = region
        # endpoint: 强制逻辑域名（留空=按 service 自动选）。
        # connect_host: 只改 TCP 连接目标、**不改 Host 头**，
        #               用于把请求打到本地 mock 而签名仍按真实域名计算。
        self.endpoint = endpoint
        self.connect_host = connect_host
        self.scheme = scheme
        self.timeout = timeout
        self.clock_offset = clock_offset
        self.verbose = verbose
        self._tls = threading.local()
        self._proxies = {"http": proxy, "https": proxy} if proxy else None
        self._lock = threading.Lock()
        self.stats = {"ok": 0, "err": 0}

    def host_for(self, service: str) -> str:
        return self.endpoint or SERVICE_HOSTS.get(
            service, f"{service}.tencentcloudapi.com"
        )

    # ---------------- 底层 ----------------
    @property
    def _session(self) -> requests.Session:
        s = getattr(self._tls, "session", None)
        if s is None:
            s = requests.Session()
            adapter = requests.adapters.HTTPAdapter(
                pool_connections=32,
                pool_maxsize=64,
                max_retries=0,           # 重试由我们自己控，保证时序可控
            )
            s.mount("https://", adapter)
            self._tls.session = s
        return s

    def call(
        self,
        action: str,
        payload: Dict[str, Any],
        *,
        service: str,
        version: str = "",
        region: Optional[str] = None,
    ) -> ApiResult:
        version = version or SERVICE_VERSIONS.get(service, "")
        if not version:
            raise ValueError(f"service={service!r} 没有登记 version，请显式传入")
        host = self.host_for(service)
        ts = time.time() + self.clock_offset
        headers = sign_request(
            self.cred,
            service=service,
            action=action,
            payload=payload,
            region=region if region is not None else self.region,
            version=version,
            host=host,
            timestamp=int(ts),
        )
        # 签名用逻辑域名 host（同时写进 Host 头），TCP 连接目标可以用
        # connect_host 顶替（本地 mock / 内网代理），两者刻意分开。
        url = f"{self.scheme}://{self.connect_host or host}/"
        t0 = time.perf_counter()
        try:
            resp = self._session.post(
                url,
                headers=headers,
                data=body_json(payload),
                timeout=self.timeout,
                proxies=self._proxies,
            )
            elapsed = (time.perf_counter() - t0) * 1000
        except requests.RequestException as exc:
            elapsed = (time.perf_counter() - t0) * 1000
            with self._lock:
                self.stats["err"] += 1
            return ApiResult(
                ok=False,
                action=action,
                code="NetworkError",
                message=str(exc)[:200],
                elapsed_ms=elapsed,
            )

        try:
            body = resp.json()
        except ValueError:
            with self._lock:
                self.stats["err"] += 1
            return ApiResult(
                ok=False,
                action=action,
                code=f"HTTP{resp.status_code}",
                message=(resp.text or "")[:200],
                elapsed_ms=elapsed,
                raw=resp,
            )

        rsp = body.get("Response", {})
        req_id = rsp.get("RequestId", "")
        if "Error" in rsp:
            err = rsp["Error"]
            with self._lock:
                self.stats["err"] += 1
            return ApiResult(
                ok=False,
                action=action,
                code=err.get("Code", "Unknown"),
                message=err.get("Message", ""),
                request_id=req_id,
                elapsed_ms=elapsed,
                raw=resp,
            )
        with self._lock:
            self.stats["ok"] += 1
        return ApiResult(
            ok=True,
            action=action,
            data=rsp,
            request_id=req_id,
            elapsed_ms=elapsed,
            raw=resp,
        )

    # ---------------- CVM ----------------
    def cvm(self, action: str, payload: Dict[str, Any]) -> ApiResult:
        return self.call(action, payload, service="cvm")

    def cvm_price(self, payload: Dict[str, Any]) -> ApiResult:
        return self.cvm("InquiryPriceRunInstances", payload)

    def cvm_run(self, payload: Dict[str, Any], *, client_token: str = "") -> ApiResult:
        """建机。client_token 必须在**整场抢购**内保持不变，
        否则每次重试都是一张新订单（会重复扣费）。"""
        payload = dict(payload)
        payload["ClientToken"] = client_token or _stable_token(payload)
        return self.cvm("RunInstances", payload)

    def cvm_images(self, image_ids: List[str]) -> ApiResult:
        return self.cvm("DescribeImages", {"ImageIds": image_ids})

    # ---------------- Lighthouse ----------------
    # 注意：轻量的建机接口叫 CreateInstances（不是 RunInstances），
    # 询价叫 InquirePriceCreateInstances（是 Inquire 不是 Inquiry）。
    def lh(self, action: str, payload: Dict[str, Any]) -> ApiResult:
        return self.call(action, payload, service="lighthouse")

    def lh_bundles(self, bundle_ids: Optional[List[str]] = None) -> ApiResult:
        return self.lh("DescribeBundles", {"BundleIds": bundle_ids or []})

    def lh_blueprints(self, blueprint_id: str = "") -> ApiResult:
        payload: Dict[str, Any] = {"Limit": 100}
        if blueprint_id:
            payload["BlueprintIds"] = [blueprint_id]
        return self.lh("DescribeBlueprints", payload)

    def lh_price(self, payload: Dict[str, Any]) -> ApiResult:
        return self.lh("InquirePriceCreateInstances", payload)

    def lh_run(self, payload: Dict[str, Any], *, client_token: str = "") -> ApiResult:
        payload = dict(payload)
        payload["ClientToken"] = client_token or _stable_token(payload)
        return self.lh("CreateInstances", payload)

    # ---------------- 计费 / 订单（billing 服务） ----------------
    # 订单接口**不在 cvm 服务**：cvm.tencentcloudapi.com 上打 DescribeDeals /
    # PayDeals 一律 InvalidAction。它们在 billing 服务（2018-07-09）。
    def billing(self, action: str, payload: Dict[str, Any]) -> ApiResult:
        return self.call(action, payload, service="billing", region="")

    def balance(self) -> ApiResult:
        return self.billing("DescribeAccountBalance", {})

    def deals(
        self,
        deal_ids: Optional[List[str]] = None,
        *,
        status: Optional[int] = None,
        limit: int = 20,
        offset: int = 0,
    ) -> ApiResult:
        """查询订单。

        DescribeDealsByCond 的真实参数：StartTime/EndTime/Limit/Offset/
        Status/OrderId/BigDealId/ResourceId/StatusSet。
        没有 DealIds —— 想按订单号查要用 OrderId 或 BigDealId 单条查。
        Status 是 **int**：1=待支付 2=已支付 3=发货中 4=已发货（默认）
        5=发货失败 6=已退款 7=已取消 8=订单过期 9=已失效 10=产品已失效
        11=代付拒绝 12=支付中 13=退款中 30=服务市场待确认。
        """
        payload: Dict[str, Any] = {"Limit": max(1, min(int(limit), 1000)),
                                   "Offset": max(0, int(offset))}
        if status is not None:
            payload["Status"] = int(status)
        if deal_ids:
            # 只取第一个按订单号精确查（接口不支持批量 DealIds）
            first = deal_ids[0]
            if str(first).isdigit() and len(str(first)) >= 15:
                payload["BigDealId"] = str(first)
            else:
                payload["OrderId"] = str(first)
        return self.billing("DescribeDealsByCond", payload)

    def pay_deals(
        self,
        deal_ids: List[str],
        *,
        auto_voucher: bool = False,
        voucher_ids: Optional[List[str]] = None,
    ) -> ApiResult:
        """支付订单。

        PayDeals 的真实参数：OrderIds / BigDealIds（二选一，必填且仅传一个）、
        AutoVoucher(1/0)、VoucherIds、AgentPay、CpsUin。
        注意参数名是 **OrderIds/BigDealIds**，不是 DealIds。
        """
        ids = [str(x) for x in deal_ids if x]
        if not ids:
            raise ValueError("pay_deals 需要至少一个订单号")
        # 大订单号形如 2024xxxxxxxxxx（纯数字，15+ 位）；子订单号形如 2024...-xxxx
        big = [x for x in ids if x.isdigit() and len(x) >= 15]
        payload: Dict[str, Any] = {}
        if big and len(big) == len(ids):
            payload["BigDealIds"] = big
        else:
            payload["OrderIds"] = ids
        if auto_voucher:
            payload["AutoVoucher"] = 1
            if voucher_ids:
                payload["VoucherIds"] = voucher_ids[:1]
        return self.billing("PayDeals", payload)


# --------------------------------------------------------------------------
# 并发抢购引擎
# --------------------------------------------------------------------------
@dataclass
class ShotOutcome:
    success: bool
    instance_ids: List[str] = field(default_factory=list)
    result: Optional[ApiResult] = None
    # 整场抢购**总共发出**的请求数（所有线程累加）。
    # 别拿它算单线程重试次数 —— 那是 winner_attempts。
    attempts: int = 0
    # 打中那台 worker 自己重试了多少次（失败时是最后一个收手的 worker）
    winner_attempts: int = 0
    first_ok_ts: float = 0.0
    details: Optional[Dict[str, Any]] = None


class Volley:
    """并发发炮器：N 个 worker 在 target_ts 同时开火，任一成功立刻收兵。

    设计要点（都是踩过的坑）:
      * 不用线程池的 submit 排队 —— 200 个任务排队会引入几十毫秒抖动；
        改成一个屏障(threading.Barrier) + 裸线程，全部睡到同一时刻再发。
      * 同一 ClientToken 只允许一个请求真实生效：腾讯云按 ClientToken 幂等，
        重复提交不会重复扣费 —— 所以"重试"是安全的。
      * ResourceInsufficient 等高并发错误码属于"继续打"，但要有退避，
        否则会被限流(RequestLimitExceeded)，反而更慢。
    """

    def __init__(
        self,
        fire,
        *,
        threads: int = 8,
        target_ts: float = 0.0,
        clock_offset: float = 0.0,
        window: float = 30.0,
        min_interval_ms: float = 0.0,
        max_attempts: int = 0,
        prewarm_sec: float = 0.0,
        prewarm=None,
        verbose: bool = True,
        log=print,
    ) -> None:
        self.fire = fire
        self.threads = max(1, threads)
        self.target_ts = target_ts
        self.clock_offset = clock_offset
        self.window = window
        self.min_interval_ms = min_interval_ms
        self.max_attempts = max_attempts
        self.prewarm_sec = prewarm_sec
        self.prewarm = prewarm
        self.verbose = verbose
        self.log = log
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.attempts = 0
        self.outcome: Optional[ShotOutcome] = None

    # -- worker --
    def _worker(self, idx: int, barrier: threading.Barrier) -> None:
        # 只在开火前等一次屏障：所有人同一瞬间起跑
        try:
            barrier.wait(timeout=max(1.0, self.window + 30))
        except threading.BrokenBarrierError:
            return

        attempts = 0
        backoff = 0.0
        while not self._stop.is_set():
            if self.max_attempts and attempts >= self.max_attempts:
                return
            attempts += 1
            with self._lock:
                self.attempts += 1
            res = self.fire(idx)
            if self.verbose:
                self.log(f"  #{idx:02d} {res}")
            if res.ok:
                ids = (
                    res.data.get("InstanceIdSet")
                    or ([res.data["InstanceId"]] if res.data.get("InstanceId") else [])
                )
                with self._lock:
                    if self.outcome is None:
                        self.outcome = ShotOutcome(
                            success=True,
                            instance_ids=list(ids),
                            result=res,
                            winner_attempts=attempts,
                            first_ok_ts=time.time() + self.clock_offset,
                            details=res.data,
                        )
                        self._stop.set()
                return
            if not res.retryable:
                with self._lock:
                    if self.outcome is None:
                        self.outcome = ShotOutcome(
                            success=False, result=res, winner_attempts=attempts,
                            details=res.data
                        )
                        self._stop.set()
                return
            # 退避：库存不足/限流 -> 抖动 30~150ms，避免整队同步撞墙
            backoff = min(1.0, (backoff or 0.03) * 1.6)
            if self.min_interval_ms:
                time.sleep(self.min_interval_ms / 1000.0)
            else:
                time.sleep(backoff * (0.6 + random.random() * 0.8))

    def fire_all(self) -> ShotOutcome:
        barrier = threading.Barrier(self.threads + 1)
        workers = [
            threading.Thread(target=self._worker, args=(i, barrier), daemon=True)
            for i in range(self.threads)
        ]
        for w in workers:
            w.start()
        # 预热：开火前 N 秒发一次询价，把 TLS 握手/DNS/连接池都提前完成，
        # 让 0ms 那一枪只剩一次已建立连接上的往返。
        if self.prewarm and self.prewarm_sec > 0:
            wait = self.target_ts - self.clock_offset - self.prewarm_sec - time.time()
            if wait > 0:
                time.sleep(wait)
            try:
                res = self.prewarm()
                if self.verbose:
                    self.log(f"[prewarm] 询价预演 {res}")
            except Exception as exc:  # noqa: BLE001
                self.log(f"[prewarm] 失败(忽略): {exc}")
        # 主线程先睡到目标时刻，再放闸
        clock.sleep_until(self.target_ts, self.clock_offset)
        if self.verbose:
            self.log(f"[fire] 放闸 @ 服务器时钟 "
                     f"{time.strftime('%H:%M:%S', time.localtime(time.time() + self.clock_offset))}"
                     f".{int((time.time() + self.clock_offset) % 1 * 1000):03d}  workers={self.threads}")
        try:
            barrier.wait(timeout=5)
        except threading.BrokenBarrierError:
            pass

        deadline = time.time() + self.window
        while time.time() < deadline:
            if self._stop.is_set():
                break
            time.sleep(0.02)
        self._stop.set()
        for w in workers:
            w.join(timeout=2)

        # attempts 在校准成"全场总枪数"，与 winner_attempts 互补
        if self.outcome is not None:
            self.outcome.attempts = self.attempts
            return self.outcome
        return ShotOutcome(success=False, attempts=self.attempts, details={"reason": "timeout"})
