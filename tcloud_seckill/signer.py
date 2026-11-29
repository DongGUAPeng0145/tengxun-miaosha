#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
腾讯云 API v3 (TC3-HMAC-SHA256) 签名实现。

官方文档: https://cloud.tencent.com/document/api/213/30654

⚠️ 关于 host：签名里的 `host` 必须与真实请求的**域名**一致，而腾讯云各服务
域名不同（cvm./lighthouse./billing.tencentcloudapi.com），并不存在一个通用域名。
公共域名 api.tencentcloudapi.com 不按 service 分发，实测直接返回 InvalidAction。
所以这里的默认值只作兜底，生产路径请始终显式传入 host
（TencentCloudClient.call 会按 service 自动选好）。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from typing import Dict, Optional


ALGORITHM = "TC3-HMAC-SHA256"
REGION_HOST = "cvm.tencentcloudapi.com"   # 兜底值；不适用于 lighthouse / billing


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _sha256_hex(data: str) -> str:
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


@dataclass
class Credential:
    secret_id: str
    secret_key: str
    token: Optional[str] = None  # 临时密钥(CAM 角色/STS)时必填


def sign_request(
    cred: Credential,
    service: str,
    action: str,
    payload: Dict,
    *,
    region: str = "",
    version: str = "2017-03-12",
    host: str = REGION_HOST,
    method: str = "POST",
    uri: str = "/",
    timestamp: Optional[int] = None,
) -> Dict[str, str]:
    """生成完整的请求头(含 Authorization)。

    POST 场景下 payload 全部放在 body，query 只保留 action。
    返回可直接喂给 requests.request(headers=...) 的 dict。
    """
    ts = int(timestamp if timestamp is not None else time.time())
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)

    # 注意：CanonicalHeaders 里的值必须与真实发送的头**逐字节一致**
    # （官方文档的坑：action 在头里是驼峰，不能小写成 x-tc-action:describezones）
    canonical_headers = (
        f"content-type:application/json; charset=utf-8\n"
        f"host:{host}\n"
        f"x-tc-action:{action}\n"
    )
    signed_headers = "content-type;host;x-tc-action"
    canonical_request = "\n".join(
        [
            method,
            uri,
            "",
            canonical_headers,
            signed_headers,
            _sha256_hex(body),
        ]
    )

    date = time.strftime("%Y-%m-%d", time.gmtime(ts))
    credential_scope = f"{date}/{service}/tc3_request"
    string_to_sign = "\n".join(
        [ALGORITHM, str(ts), credential_scope, _sha256_hex(canonical_request)]
    )

    secret_date = _hmac_sha256(("TC3" + cred.secret_key).encode("utf-8"), date)
    secret_service = _hmac_sha256(secret_date, service)
    secret_signing = _hmac_sha256(secret_service, "tc3_request")
    signature = hmac.new(
        secret_signing, string_to_sign.encode("utf-8"), hashlib.sha256
    ).hexdigest()

    headers = {
        "Authorization": (
            f"{ALGORITHM} Credential={cred.secret_id}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        ),
        "Content-Type": "application/json; charset=utf-8",
        "Host": host,
        "X-TC-Action": action,
        "X-TC-Timestamp": str(ts),
        "X-TC-Version": version,
        "X-TC-Language": "zh-CN",
    }
    if region:
        headers["X-TC-Region"] = region
    if cred.token:
        headers["X-TC-Token"] = cred.token
    return headers


def body_json(payload: Dict) -> str:
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
