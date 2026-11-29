#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""配置加载：YAML 文件 + 环境变量 + 命令行覆盖，后者优先级最高。"""
from __future__ import annotations

import os
from dataclasses import dataclass, field, fields
from typing import Any, Dict, List, Optional

import yaml


@dataclass
class CredCfg:
    secret_id: str = ""
    secret_key: str = ""
    token: str = ""


@dataclass
class ApiCfg:
    # 留空 = 按服务自动选专属域名（cvm./lighthouse./billing.tencentcloudapi.com）。
    # ⚠️ 千万不要填 api.tencentcloudapi.com：公共域名不按 service 分发，
    #    实测直接返回 InvalidAction。仅当要强制走内网时才覆盖，例如
    #    endpoint: "cvm.internal.tencentcloudapi.com"（只能跑 CVM，轻量/计费会失败）。
    endpoint: str = ""
    # 只替换 TCP 连接地址（签名与 Host 头仍用真实域名），主要给本地 mock 自测用。
    # 形如 "127.0.0.1:8899"，通常留空。
    connect_host: str = ""
    scheme: str = "https"
    proxy: str = ""                  # 如 http://127.0.0.1:7890


@dataclass
class TargetCfg:
    product: str = "cvm"              # cvm | lighthouse
    region: str = "ap-guangzhou"
    zone: str = ""                    # 留空=由可用区列表轮询
    instance_type: str = "S5.MEDIUM4" # CVM 规格
    bundle_id: str = ""               # 轻量套餐 ID，如 bundle_starter_...
    image_id: str = ""                # CVM 镜像 ID，如 img-xxxx
    blueprint_id: str = ""            # 轻量镜像 ID，如 lhbp-xxxx
    period_months: int = 12
    renew_flag: str = "NOTIFY_AND_MANUAL_RENEW"
    count: int = 1
    password: str = ""                # 留空则用 SSH 密钥
    key_ids: List[str] = field(default_factory=list)
    security_group_ids: List[str] = field(default_factory=list)
    internet_max_bandwidth_out: int = 0
    system_disk_type: str = "CLOUD_PREMIUM"
    system_disk_size: int = 0
    allow_zone_fallback: bool = True


@dataclass
class TimeCfg:
    # 秒杀开始时间，任意可被 datetime.fromisoformat 解析的格式，按本地时区。
    # 也可用 unix 时间戳（float/int / 字符串）。
    start_at: str = ""
    # 提前多少毫秒放闸（负值=秒杀开始后 xx ms）
    lead_ms: int = 80
    # 到达 start_at 后继续搜刮多久（秒）
    window_sec: float = 30.0
    # 是否在启动时做时钟校准
    calibrate: bool = True
    # NTP 服务器列表（优先于 HTTP Date 头校准）。留空则跳过 NTP、只用 HTTP 兜底。
    ntp_hosts: Optional[List[str]] = None


@dataclass
class ShotCfg:
    threads: int = 8
    min_interval_ms: float = 40.0
    max_attempts: int = 0            # 0 = 不限，按 window_sec 收兵
    timeout_sec: float = 4.0
    auto_pay: bool = True            # 建单成功后自动支付（账户有余额就一步到位）
    stop_on_success: bool = True
    # 开火前 N 秒，用同样参数发一次"预演"请求(询价)：打通 TLS/连接池，
    # 避免第一个真实请求把 100~300ms 花在握手和 DNS 上
    prewarm_sec: float = 10.0
    # 成功后的付款兜底：若自动支付失败，每 N 秒查一次订单状态
    verify_sec: float = 20.0


@dataclass
class WebCfg:
    """Web/Cookie 模式：回放浏览器里抓到的下单请求（活动价必须走这条路）。"""
    template_path: str = "template.json"
    cookie: str = ""
    user_agent: str = ""
    referer: str = "https://buy.cloud.tencent.com/"
    threads: int = 12
    min_interval_ms: float = 30.0
    success_keys: List[str] = field(default_factory=lambda: ["data>dealSuccess", "code"])
    success_values: List[str] = field(default_factory=lambda: ["0", "true"])


@dataclass
class NotifyCfg:
    webhook: str = ""                # 企业微信/钉钉/飞书/Server酱 通用 POST
    webhook_type: str = "wework"     # wework | dingtalk | feishu | json
    bark_url: str = ""


_PLACEHOLDER_MARKERS = ("xxxx", "XXXX", "your_", "YOUR_", "todo", "TODO",
                        "changeme", "CHANGEME", "replace-me")


def _looks_like_placeholder(val: str) -> bool:
    """粗略判断一个密钥是不是从示例文件里直接抄来的占位符。"""
    return any(m in val for m in _PLACEHOLDER_MARKERS)


@dataclass
class Config:
    cred: CredCfg = field(default_factory=CredCfg)
    api: ApiCfg = field(default_factory=ApiCfg)
    target: TargetCfg = field(default_factory=TargetCfg)
    timing: TimeCfg = field(default_factory=TimeCfg)
    shot: ShotCfg = field(default_factory=ShotCfg)
    web: WebCfg = field(default_factory=WebCfg)
    notify: NotifyCfg = field(default_factory=NotifyCfg)
    mode: str = "api"                # api | web
    dry_run: bool = False
    log_file: str = "seckill.log"

    # -- 从 dict 构造 --
    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "Config":
        cfg = cls()
        for f_ in fields(cls):
            if f_.name not in raw:
                continue
            val = raw[f_.name]
            cur = getattr(cfg, f_.name)
            if hasattr(cur, "__dataclass_fields__"):
                nested = type(cur)()
                for k, v in (val or {}).items():
                    if hasattr(nested, k):
                        setattr(nested, k, v)
                setattr(cfg, f_.name, nested)
            else:
                setattr(cfg, f_.name, val)
        return cfg

    @classmethod
    def load(cls, path: Optional[str]) -> "Config":
        raw: Dict[str, Any] = {}
        if path and os.path.exists(path):
            with open(path, "r", encoding="utf-8") as fh:
                raw = yaml.safe_load(fh) or {}
        cfg = cls.from_dict(raw)
        # 环境变量兜底（适合 CI / 不把密钥写进文件）
        env = os.environ
        cfg.cred.secret_id = cfg.cred.secret_id or env.get("TENCENTCLOUD_SECRET_ID", "")
        cfg.cred.secret_key = cfg.cred.secret_key or env.get("TENCENTCLOUD_SECRET_KEY", "")
        cfg.cred.token = cfg.cred.token or env.get("TENCENTCLOUD_TOKEN", "")
        cfg.web.cookie = cfg.web.cookie or env.get("TCLOUD_COOKIE", "")
        if env.get("TCLOUD_WEBHOOK"):
            cfg.notify.webhook = env["TCLOUD_WEBHOOK"]
        return cfg

    def validate(self) -> List[str]:
        errs: List[str] = []
        # 占位符检测：example 里的 AKIDxxxxxxxx 是非空字符串，只查"非空"
        # 拦不住它，用户会一路跑到真实端点才被 AuthFailure 打回。
        for label, val in (("secret_id", self.cred.secret_id),
                           ("secret_key", self.cred.secret_key)):
            if val and _looks_like_placeholder(val):
                errs.append(f"cred.{label} 看起来还是示例占位符（{val[:12]}...），请换成真实密钥")
        if self.mode == "api":
            if not self.cred.secret_id or not self.cred.secret_key:
                errs.append("缺少 SecretId/SecretKey（配置文件或 TENCENTCLOUD_SECRET_ID/KEY 环境变量）")
            if not self.target.region:
                errs.append("target.region 不能为空")
            if self.target.product == "cvm":
                if not self.target.image_id:
                    errs.append("CVM 模式必须填 target.image_id（img-xxxx）")
                if not self.target.instance_type:
                    errs.append("CVM 模式必须填 target.instance_type")
            elif self.target.product == "lighthouse":
                if not self.target.bundle_id:
                    errs.append("轻量模式必须填 target.bundle_id（bundle-xxxx）")
                if not self.target.blueprint_id:
                    errs.append("轻量模式必须填 target.blueprint_id（lhbp-xxxx）")
            else:
                errs.append(f"未知 product: {self.target.product}")
        elif self.mode == "web":
            if not os.path.exists(self.web.template_path) and not self.web.cookie:
                errs.append(f"web 模式需要先 capture 生成 {self.web.template_path} 或提供 cookie")
        else:
            errs.append(f"未知 mode: {self.mode}")
        if not self.timing.start_at:
            errs.append("timing.start_at 不能为空（如 2026-12-01T10:00:00 或 unix 时间戳）")
        return errs
