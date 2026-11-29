#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""结果通知：企业微信 / 钉钉 / 飞书 / Bark / 自定义 JSON webhook。"""
from __future__ import annotations

import json
import time
from typing import Optional

import requests


def send(webhook: str, text: str, kind: str = "wework",
         bark_url: str = "", timeout: float = 5.0) -> bool:
    ok = True
    if webhook:
        try:
            if kind == "wework":
                payload = {"msgtype": "text", "text": {"content": text}}
            elif kind == "dingtalk":
                payload = {"msgtype": "text", "text": {"content": text}}
            elif kind == "feishu":
                payload = {"msg_type": "text", "content": {"text": text}}
            else:
                payload = {"text": text, "ts": time.time()}
            r = requests.post(webhook, json=payload, timeout=timeout)
            ok = ok and r.status_code < 300
        except requests.RequestException:
            ok = False
    if bark_url:
        try:
            r = requests.get(
                f"{bark_url.rstrip('/')}/抢购结果/{requests.utils.quote(text[:200])}",
                timeout=timeout,
            )
            ok = ok and r.status_code < 300
        except requests.RequestException:
            ok = False
    return ok
