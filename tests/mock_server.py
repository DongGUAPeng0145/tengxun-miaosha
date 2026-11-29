#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
本地 Mock 腾讯云 API v3 服务：用于离线验证签名、并发、重试与成功判定。

它按官方文档独立实现了 TC3-HMAC-SHA256 的**验签**一侧
(和 tcloud_seckill/signer.py 的签名一侧互为对照)，
并模拟秒杀场景：前 N 次返回库存不足，之后放行。

用法:
    python tests/mock_server.py --port 8899 --fail-first 5
    # 另一个终端
    python -m tcloud_seckill api -c tests/config.mock.yaml
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SECRET_ID = "AKIDmockmockmockmockmockmock"
SECRET_KEY = "mockSecretKey0123456789abcdefghij"
STATE = {"attempts": 0, "buys": 0, "success": 0, "fail_first": 0, "orders": {},
         "paid": 0, "dup_token_hits": 0, "lock": threading.Lock()}

# 与 tcloud_seckill/api.py 中的 SERVICE_HOSTS / SERVICE_VERSIONS 保持一致，
# 但这里是**独立抄写**的一份：如果被测代码把这些值写错，mock 就会返回
# InvalidAction，自测当场失败 —— 这正是我们希望它起的作用。
HOST_SERVICE = {
    "cvm.tencentcloudapi.com": "cvm",
    "lighthouse.tencentcloudapi.com": "lighthouse",
    "billing.tencentcloudapi.com": "billing",
}
SERVICE_VERSIONS = {
    "cvm": "2017-03-12",
    "lighthouse": "2020-03-24",
    "billing": "2018-07-09",
}
SERVICE_ACTIONS = {
    "cvm": {"RunInstances", "TerminateInstances", "DescribeZones", "DescribeImages",
            "DescribeInstances", "DescribeInstanceTypeConfigs",
            "InquiryPriceRunInstances"},
    "lighthouse": {"CreateInstances", "DescribeBundles", "DescribeBlueprints",
                   "DescribeRegions", "DescribeInstances", "DescribeZones",
                   "ResetInstance", "DescribeFirewallRules",
                   "InquirePriceCreateInstances"},
    "billing": {"DescribeAccountBalance", "DescribeDealsByCond", "PayDeals",
                "DescribeBillSummary"},
}


def _hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def verify(secret_id: str, secret_key: str,
           authorization: str, headers, body: bytes) -> bool:
    """独立实现验签：解析 Authorization，重算签名并与比对。"""
    try:
        algo, _, rest = authorization.partition(" ")
        assert algo == "TC3-HMAC-SHA256"
        parts = {}
        for chunk in rest.split(", "):
            k, _, v = chunk.partition("=")
            parts[k.strip()] = v.strip()
        cred_scope = parts["Credential"]
        signed_headers = parts["SignedHeaders"]
        signature = parts["Signature"]
        sid, _, scope = cred_scope.partition("/")
        if sid != secret_id:
            return False
        date, service, term = scope.split("/")
        assert term == "tc3_request"
    except Exception:  # noqa: BLE001
        return False

    lower = {k.lower(): v for k, v in headers.items()}
    ts = lower.get("x-tc-timestamp")
    action = lower.get("x-tc-action")
    host = lower.get("host")
    if not (ts and action and host):
        return False

    canonical_headers = "".join(
        f"{h}:{lower.get(h, '').strip()}\n" for h in signed_headers.split(";")
    )
    canonical_request = "\n".join([
        "POST",
        "/",
        "",
        canonical_headers,
        signed_headers,
        hashlib.sha256(body).hexdigest(),
    ])
    string_to_sign = "\n".join([
        "TC3-HMAC-SHA256",
        ts,
        f"{date}/{service}/tc3_request",
        hashlib.sha256(canonical_request.encode()).hexdigest(),
    ])
    kd = _hmac(("TC3" + secret_key).encode(), date)
    ks = _hmac(kd, service)
    ksig = _hmac(ks, "tc3_request")
    expect = hmac.new(ksig, string_to_sign.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expect, signature)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # noqa: D401
        pass

    def _send(self, obj: dict, code: int = 200) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):  # noqa: N802
        # 测试控制面：GET /state 读状态（只读，供 e2e 断言订单数）
        if self.path.startswith("/state"):
            with STATE["lock"]:
                snap = {k: v for k, v in STATE.items() if k != "lock"}
            self._send(snap)
            return
        self.send_error(404, "not found")

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        rid = uuid.uuid4().hex
        # --- 测试控制面：重置状态（让各测试段互不干扰）---
        # --- 测试控制面：读状态（只读，供 e2e 断言订单数）---
        if self.path.startswith("/state"):
            with STATE["lock"]:
                snap = {k: v for k, v in STATE.items() if k != "lock"}
            self._send(snap)
            return
        if self.path.startswith("/reset"):
            with STATE["lock"]:
                STATE.update({"attempts": 0, "buys": 0, "success": 0, "orders": {},
                              "paid": 0, "dup_token_hits": 0})
            self._send({"ok": True})
            return
        # --- Web 模式：模拟活动页下单接口 ---
        if self.path.startswith("/cgi-bin/deal"):
            with STATE["lock"]:
                STATE["attempts"] += 1
                n = STATE["attempts"]
            if n <= STATE["fail_first"]:
                self._send({"code": -1, "msg": "该商品已售罄"})
                return
            with STATE["lock"]:
                STATE["success"] += 1
            self._send({"code": 0, "msg": "ok",
                        "data": {"dealSuccess": True, "orderId": f"2{uuid.uuid4().int % 10**18}"}})
            return

        auth = self.headers.get("Authorization", "")
        if not verify(SECRET_ID, SECRET_KEY, auth, self.headers, body):
            self._send({"Response": {"Error": {"Code": "AuthFailure.SignatureFailure",
                                               "Message": "The provided credentials could not be validated."},
                                     "RequestId": rid}})
            return

        action = self.headers.get("X-TC-Action", "")
        version = self.headers.get("X-TC-Version", "")
        host = (self.headers.get("Host") or "").split(":")[0]
        payload = json.loads(body or b"{}")

        # ---- 真实服务端的三道校验，缺一不可 ----
        # 1) 域名必须与 service 匹配（公共域名 api.tencentcloudapi.com 会 InvalidAction）
        svc = HOST_SERVICE.get(host)
        if svc is None:
            self._send({"Response": {"Error": {
                "Code": "InvalidAction",
                "Message": f"The request action=`{action}` is invalid or not found in host=`{host}`."},
                "RequestId": rid}})
            return
        # 2) 版本号必须与该服务真实版本一致
        if version != SERVICE_VERSIONS.get(svc):
            self._send({"Response": {"Error": {
                "Code": "InvalidAction",
                "Message": f"version `{version}` does not exist in service `{svc}`."},
                "RequestId": rid}})
            return
        # 3) action 必须属于该服务
        if action not in SERVICE_ACTIONS.get(svc, set()):
            self._send({"Response": {"Error": {
                "Code": "InvalidAction",
                "Message": f"The request action=`{action}` is invalid or not found in "
                           f"service=`{svc}` and version=`{version}`."},
                "RequestId": rid}})
            return

        with STATE["lock"]:
            STATE["attempts"] += 1
            n = STATE["attempts"]
            fail_first = STATE["fail_first"]

        if action == "DescribeInstanceTypeConfigs":
            self._send({"Response": {"InstanceTypeConfigSet": [
                {"InstanceType": "S5.MEDIUM4", "CPU": 2, "Memory": 4, "InstanceFamily": "S5"},
                {"InstanceType": "S5.LARGE8", "CPU": 4, "Memory": 8, "InstanceFamily": "S5"},
                {"InstanceType": "SA5.MEDIUM4", "CPU": 2, "Memory": 4, "InstanceFamily": "SA5"},
            ], "TotalCount": 3, "RequestId": rid}})
            return
        if action == "DescribeBundles":
            self._send({"Response": {"BundleSet": [
                {"BundleId": "bundle_starter_med4_12", "CPU": 2, "Memory": 4,
                 "MonthlyTraffic": 300, "Price": {"Price": 38.0},
                 "BundleSalesState": "AVAILABLE"},
                {"BundleId": "bundle_general_large8_12", "CPU": 4, "Memory": 8,
                 "MonthlyTraffic": 600, "Price": {"Price": 118.0},
                 "BundleSalesState": "AVAILABLE"},
            ], "TotalCount": 2, "RequestId": rid}})
            return
        if action == "DescribeBlueprints":
            self._send({"Response": {"BlueprintSet": [
                {"BlueprintId": "lhbp-ubuntu2404", "BlueprintName": "ubuntu2404",
                 "Platform": "UBUNTU", "OsName": "Ubuntu 24.04 LTS",
                 "BlueprintType": "PURE_OS", "BlueprintState": "NORMAL",
                 "RequiredSystemDiskSize": 40, "RequiredMemorySize": 2}],
                "TotalCount": 1, "RequestId": rid}})
            return
        if action == "DescribeAccountBalance":
            self._send({"Response": {"Balance": 10000, "RealBalance": 100.0,
                                     "Currency": "CNY", "RequestId": rid}})
            return

        # ---- 订单：billing 服务，字段是 Deals / OrderId / BigDealId ----
        if action == "DescribeDealsByCond":
            if "Status" in payload and not isinstance(payload["Status"], int):
                self._send({"Response": {"Error": {
                    "Code": "InvalidParameterValue",
                    "Message": "Status expects int, got str."}, "RequestId": rid}})
                return
            with STATE["lock"]:
                d = f"2{STATE['success']:016d}"
            self._send({"Response": {"Deals": [{
                "OrderId": f"{d}-0001", "BigDealId": d, "Status": 1,
                "RealTotalCost": 3800, "TotalCost": 76800.0,
                "PayMode": "prePay", "Currency": "CNY"}],
                "TotalCount": 1, "RequestId": rid}})
            return
        if action == "PayDeals":
            if ("OrderIds" in payload) == ("BigDealIds" in payload):
                self._send({"Response": {"Error": {
                    "Code": "InvalidParameter",
                    "Message": "OrderIds and BigDealIds: exactly one must be given."},
                    "RequestId": rid}})
                return
            ids = payload.get("OrderIds") or payload.get("BigDealIds") or []
            with STATE["lock"]:
                STATE["paid"] += len(ids)
            self._send({"Response": {"OrderIds": ids if "OrderIds" in payload else [],
                                     "BigDealIds": ids if "BigDealIds" in payload else [],
                                     "RequestId": rid}})
            return

        # ---- 建机 ----
        if action in ("RunInstances", "CreateInstances"):
            token = payload.get("ClientToken")
            if not token:
                self._send({"Response": {"Error": {
                    "Code": "InvalidParameter",
                    "Message": "ClientToken is required for idempotency."},
                    "RequestId": rid}})
                return
            if action == "CreateInstances":
                bad = [k for k in ("Zone", "Count", "LoginSettings",
                                   "InstanceChargeType") if k in payload]
                if bad:
                    self._send({"Response": {"Error": {
                        "Code": "InvalidParameter",
                        "Message": f"Unknown fields for CreateInstances: {bad}"},
                        "RequestId": rid}})
                    return
                if not payload.get("Zones") or not payload.get("InstanceChargePrepaid"):
                    self._send({"Response": {"Error": {
                        "Code": "InvalidParameter",
                        "Message": "Zones and InstanceChargePrepaid are required."},
                        "RequestId": rid}})
                    return

            # 幂等：同一个 ClientToken 只签发一张订单，重复提交原样返回上次结果。
            #
            # ⚠️ 这里必须把「判定是否已存在」和「写入新订单」放进**同一个**
            # 临界区，否则就是典型的 check-then-act 竞态：两个线程可能都
            # 看到 token 不存在，各自建单，一共问出两个 InstanceId ——
            # 幂等就被自己破了，而且只在并发时偶发（实测 8 线程约 1/5 概率）。
            # 真实腾讯云是用分布式锁保证这步原子的，mock 必须同样原子，
            # 否则测试会在该红的时候绿、该绿的时候红。
            new_iid = None
            with STATE["lock"]:
                if token in STATE["orders"]:
                    replay = STATE["orders"][token]
                    idempotent = True
                    STATE["dup_token_hits"] += 1
                else:
                    replay = None
                    idempotent = False
                    # 售罄计数只统计**真实建机尝试**，不受前置探测请求干扰
                    STATE["buys"] += 1
                    sold_out = STATE["buys"] <= fail_first
                    if not sold_out:
                        new_iid = f"ins-mock{uuid.uuid4().hex[:10]}"
                        STATE["orders"][token] = [new_iid]
                        STATE["success"] += 1
            if idempotent:
                self._send({"Response": {"InstanceIdSet": replay,
                                         "RequestId": rid,
                                         "_idempotent": True}})
                return
            if new_iid is None:
                self._send({"Response": {"Error": {
                    "Code": "ResourceInsufficient.SpecifiedProductSoldOut",
                    "Message": "The specified product is sold out."},
                    "RequestId": rid}})
                return
            self._send({"Response": {"InstanceIdSet": [new_iid], "RequestId": rid}})
            return

        if action in ("InquiryPriceRunInstances", "InquirePriceCreateInstances"):
            self._send({"Response": {"Price": {"InstancePrice": {
                "OriginalPrice": 768.0, "DiscountPrice": 768.0}, "Currency": "CNY"},
                "RequestId": rid}})
            return
        if action == "DescribeZones":
            self._send({"Response": {"ZoneSet": [
                {"Zone": "ap-guangzhou-3", "ZoneState": "AVAILABLE"},
                {"Zone": "ap-guangzhou-4", "ZoneState": "AVAILABLE"},
                {"Zone": "ap-guangzhou-6", "ZoneState": "AVAILABLE"},
            ], "TotalCount": 3, "RequestId": rid}})
            return
        if action == "DescribeImages":
            self._send({"Response": {"ImageSet": [{"ImageId": "img-mock1234",
                                                   "ImageDescription": "Ubuntu 24.04 LTS"}],
                                     "TotalCount": 1, "RequestId": rid}})
            return
        if action == "DescribeRegions":
            self._send({"Response": {"RegionSet": [
                {"Region": "ap-guangzhou", "RegionName": "广州",
                 "RegionState": "AVAILABLE"}],
                "TotalCount": 1, "RequestId": rid}})
            return

        self._send({"Response": {"Error": {"Code": "InternalError",
                                           "Message": f"mock 未实现 {action}"},
                                 "RequestId": rid}})


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8899)
    ap.add_argument("--fail-first", type=int, default=5,
                    help="前 N 次下单请求返回库存不足")
    args = ap.parse_args()
    STATE["fail_first"] = args.fail_first
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"mock TC3 server on http://127.0.0.1:{args.port}  fail_first={args.fail_first}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        print(f"attempts={STATE['attempts']} success={STATE['success']}")
        srv.server_close()


if __name__ == "__main__":
    main()
