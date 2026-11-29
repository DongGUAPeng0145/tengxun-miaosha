#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""命令行入口。"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

from . import clock
from .api import ApiResult, TencentCloudClient, Volley, _stable_token
from .config import Config
from .signer import Credential

LOG = logging.getLogger("tcloud")


# --------------------------------------------------------------------------
def setup_logging(path: str = "", verbose: bool = True) -> None:
    handlers: List[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if path:
        handlers.append(logging.FileHandler(path, encoding="utf-8"))
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s.%(msecs)03d %(levelname)-5s %(message)s",
        datefmt="%H:%M:%S",
        handlers=handlers,
    )
    # 压掉 requests/urllib3 的连接日志，抢购时日志要能一眼看出打了哪一枪
    for noisy in ("urllib3", "requests"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def parse_start_at(raw: str) -> float:
    """'2026-12-01T10:00:00' / '2026-12-01 10:00:00' / '10:00:00' / unix 秒。"""
    raw = str(raw).strip()
    try:
        val = float(raw)
        if val > 1e9:
            return val
    except ValueError:
        pass
    fmt_variants = ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S",
                    "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M")
    for fmt in fmt_variants:
        try:
            return datetime.strptime(raw, fmt).timestamp()
        except ValueError:
            continue
    # 只给 HH:MM:SS -> 取今天或明天
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            t = datetime.strptime(raw, fmt)
            today = datetime.now().replace(hour=t.hour, minute=t.minute,
                                           second=t.second, microsecond=0)
            ts = today.timestamp()
            return ts if ts > time.time() else ts + 86400
        except ValueError:
            continue
    raise SystemExit(f"看不懂的时间格式: {raw!r}（例: 2026-12-01T10:00:00 或 1790000000）")


def _calib(cfg, rounds: int) -> float:
    """按配置校准时钟；返回本机需要补偿的偏移量（秒）。

    timing.ntp_hosts 未配置时退回 clock.DEFAULT_NTP_HOSTS，
    显式配成空列表 [] 才表示"禁用 NTP，只用 HTTP Date 头"。
    """
    if not cfg.timing.calibrate:
        return 0.0
    hosts = cfg.timing.ntp_hosts
    if hosts is None:
        hosts = clock.DEFAULT_NTP_HOSTS
    res = clock.measure(rounds=rounds, ntp_hosts=list(hosts) or None,
                        use_ntp=bool(hosts))
    LOG.info("时钟校准: %s", res)
    return res.offset


def client_from_cfg(cfg: Config, offset: float = 0.0) -> TencentCloudClient:
    cred = Credential(cfg.cred.secret_id, cfg.cred.secret_key, cfg.cred.token or None)
    cli = TencentCloudClient(
        cred,
        region=cfg.target.region,
        endpoint=cfg.api.endpoint,
        connect_host=cfg.api.connect_host,
        scheme=cfg.api.scheme,
        timeout=cfg.shot.timeout_sec,
        clock_offset=offset,
        proxy=cfg.api.proxy or None,
        verbose=True,
    )
    return cli


# --------------------------------------------------------------------------
def build_cvm_payload(cfg: Config, zone: str) -> Dict[str, Any]:
    t = cfg.target
    p: Dict[str, Any] = {
        "InstanceChargeType": "PREPAID",
        "Placement": {"Zone": zone},
        "InstanceType": t.instance_type,
        "ImageId": t.image_id,
        "InstanceCount": t.count,
        "InstanceName": "seckill",
        "InternetAccessible": {
            "InternetMaxBandwidthOut": t.internet_max_bandwidth_out or 1,
            "PublicIpAssigned": True,
            "InternetChargeType": "TRAFFIC_POSTPAID_BY_HOUR",
        },
        "InstanceChargePrepaid": {"Period": t.period_months, "RenewFlag": t.renew_flag},
    }
    if t.system_disk_size:
        p["SystemDisk"] = {"DiskType": t.system_disk_type, "DiskSize": t.system_disk_size}
    if t.password:
        p["LoginSettings"] = {"Password": t.password}
    elif t.key_ids:
        p["LoginSettings"] = {"KeyIds": t.key_ids}
    if t.security_group_ids:
        p["SecurityGroupIds"] = t.security_group_ids
    return p


def build_lh_payload(cfg: Config, zone: str) -> Dict[str, Any]:
    """轻量 CreateInstances 的入参（用官方 SDK 校过，别照 CVM 的形状抄）。

    踩过的坑：
      * 没有 InstanceChargeType（轻量只支持预付费，传了是未知字段）
      * 可用区是 **Zones**（list），不是单个 Zone
      * 数量是 **InstanceCount**，不是 Count
      * 登录信息是 **LoginConfiguration**，不是 LoginSettings；
        自定义密码要同时给 AutoGeneratePassword="NO"
    """
    t = cfg.target
    p: Dict[str, Any] = {
        "BundleId": t.bundle_id,
        "BlueprintId": t.blueprint_id,
        "InstanceName": "seckill",
        "Zones": [zone],
        "InstanceCount": t.count,
        "InstanceChargePrepaid": {"Period": t.period_months,
                                  "RenewFlag": t.renew_flag},
    }
    if t.password:
        p["LoginConfiguration"] = {"AutoGeneratePassword": "NO", "Password": t.password}
    elif t.key_ids:
        p["LoginConfiguration"] = {"AutoGeneratePassword": "NO", "KeyIds": t.key_ids}
    return p


def zones_for(cli: TencentCloudClient, product: str) -> List[str]:
    if product == "cvm":
        res = cli.cvm("DescribeZones", {})
        if not res.ok:
            LOG.warning("DescribeZones 失败: %s", res)
            return []
        return [z["Zone"] for z in res.data.get("ZoneSet", []) if z.get("ZoneState") == "AVAILABLE"]
    res = cli.lh("DescribeRegions", {})
    if not res.ok:
        return []
    for r in res.data.get("RegionSet", []):
        if r.get("Region") == cli.region:
            # 轻量的 Zone 字段就是 region，直接用它
            return [cli.region]
    return [cli.region]


# --------------------------------------------------------------------------
def cmd_calibrate(args: argparse.Namespace) -> int:
    LOG.info("正在校准本机时钟（%d 轮）...", args.rounds)
    # 注意：ntp_hosts=None 在 clock.measure 里表示「禁用」，不是「用默认值」，
    # 所以没传 --ntp-host 时必须显式回落到 DEFAULT_NTP_HOSTS。
    res = clock.measure(rounds=args.rounds,
                        ntp_hosts=args.ntp_host or clock.DEFAULT_NTP_HOSTS,
                        use_ntp=not args.no_ntp)
    LOG.info("结果: %s", res)
    LOG.info("本机 %s  |  腾讯云估算 %s",
             datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
             datetime.fromtimestamp(res.now()).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3])
    if abs(res.offset) > 0.5:
        LOG.warning("偏差超过 500ms。本工具会按这个 offset 自动补偿，"
                    "但若想根治可执行: sudo chronyc makestep")
    if res.source == "http":
        LOG.warning("本次走的是 HTTP Date 头（±%.0fms）。"
                    "如果 123/UDP 没被挡，用 NTP 能到 ±2ms。", res.uncertainty_ms)
    return 0


def cmd_probe(args: argparse.Namespace) -> int:
    cfg = Config.load(args.config)
    errs = cfg.validate()
    if errs:
        for e in errs:
            LOG.error("配置错误: %s", e)
        return 2
    offset = _calib(cfg, 3)
    cli = client_from_cfg(cfg, offset)
    LOG.info("region=%s product=%s", cfg.target.region, cfg.target.product)

    zones = zones_for(cli, cfg.target.product)
    LOG.info("可用区: %s", ", ".join(zones) or "(空)")

    # 1) 镜像 / 套餐是否存在
    if cfg.target.product == "cvm":
        if cfg.target.image_id:
            r = cli.cvm_images([cfg.target.image_id])
            LOG.info("镜像检查: %s %s", "OK" if r.ok else "FAIL",
                     r.data.get("ImageSet", [{}])[0].get("ImageDescription", r.message)[:60] if r.ok else r.message)
        else:
            r = cli.cvm("DescribeImages", {"Limit": 5})
            if r.ok:
                LOG.info("可用镜像示例: %s",
                         [i["ImageId"] for i in r.data.get("ImageSet", [])][:5])
    else:
        if cfg.target.bundle_id:
            r = cli.lh_bundles([cfg.target.bundle_id])
            if r.ok:
                for b in r.data.get("BundleSet", []):
                    LOG.info("套餐 %s: %s核%sG/%sGB 月流量%s 价格¥%s/%s月",
                             b.get("BundleId"), b.get("CPU"), b.get("Memory"),
                             b.get("TrafficPackageSize"), b.get("Price"),
                             b.get("Period"))
        if cfg.target.blueprint_id:
            r = cli.lh_blueprints(cfg.target.blueprint_id)
            if r.ok:
                for bp in r.data.get("BlueprintSet", []):
                    LOG.info("镜像 %s: %s", bp.get("BlueprintId"), bp.get("BlueprintName"))

    # 1.5) 余额（预付费下单必须有钱，否则 RunInstances 直接 FailedOperation.NotEnoughBalance）
    bal = cli.balance()
    if bal.ok:
        cash = bal.data.get("RealBalance", bal.data.get("Balance", 0))
        LOG.info("账户余额: ¥%s", cash)
        if float(cash or 0) < 50:
            LOG.warning("余额偏低，秒杀下单可能因 NotEnoughBalance 失败，先充值")
    else:
        LOG.debug("余额查询失败: %s", bal)

    # 2) 询价（不会真下单）
    zone = cfg.target.zone or (zones[0] if zones else cfg.target.region)
    payload = (build_cvm_payload if cfg.target.product == "cvm" else build_lh_payload)(cfg, zone)
    payload.pop("ClientToken", None)
    price = cli.cvm_price(payload) if cfg.target.product == "cvm" else cli.lh_price(payload)
    if price.ok:
        LOG.info("询价 OK (%s): %s", zone, json.dumps(price.data.get("Price", price.data), ensure_ascii=False)[:400])
        LOG.warning("注意：这是官网原价。秒杀活动价必须走活动页/领券链路，见 README 的 web 模式。")
    else:
        LOG.error("询价失败: %s", price)
        LOG.info("常见原因: 规格在该地域不可售 / 镜像与机型架构不匹配 / 账户未实名")
    return 0 if price.ok else 3


def cmd_api(args: argparse.Namespace) -> int:
    cfg = Config.load(args.config)
    errs = cfg.validate()
    if errs:
        for e in errs:
            LOG.error("配置错误: %s", e)
        return 2
    target_ts = parse_start_at(cfg.timing.start_at)
    offset = _calib(cfg, 5)
    fire_ts = target_ts - cfg.timing.lead_ms / 1000.0
    now = time.time()
    LOG.info("服务器时钟偏移 %+.0fms，距离开火还有 %.1fs（开火 %s）",
             offset * 1000, fire_ts - now - offset,
             datetime.fromtimestamp(fire_ts).strftime("%H:%M:%S.%f")[:-3])
    if fire_ts - now < 0:
        LOG.warning("目标时间已过，立即开火")

    cli = client_from_cfg(cfg, offset)
    zones = zones_for(cli, cfg.target.product)
    if cfg.target.zone:
        zones = [cfg.target.zone] + [z for z in zones if z != cfg.target.zone]
    if not zones:
        zones = [cfg.target.region]
    LOG.info("开火可用区顺序: %s", zones)

    state = {"rot": 0}
    lock_zone = [zones[0]]
    # 整场抢购共用一个 ClientToken：重试/多线程都只会落到同一张订单上。
    # zone 参与不了这个 token（否则切换可用区就变成新订单了），
    # 所以 token 只由「商品身份」决定。
    token_body = {k: v for k, v in builder_for(cfg)(cfg, zones[0]).items()
                  if k not in ("ClientToken", "Zones", "Placement")}
    client_token = _stable_token(token_body)
    LOG.info("ClientToken(幂等键) = %s", client_token)

    def fire(idx: int) -> ApiResult:
        # 轮换可用区：库存往往只在部分可用区释放
        if cfg.target.allow_zone_fallback and len(zones) > 1:
            zone = zones[(idx + state["rot"]) % len(zones)]
        else:
            zone = lock_zone[0]
        builder = build_cvm_payload if cfg.target.product == "cvm" else build_lh_payload
        payload = builder(cfg, zone)
        runner = cli.cvm_run if cfg.target.product == "cvm" else cli.lh_run
        res = runner(payload, client_token=client_token)
        if res.ok:
            res.data.setdefault("_zone", zone)
        return res

    volley = Volley(
        fire,
        threads=cfg.shot.threads,
        target_ts=fire_ts,
        clock_offset=offset,
        window=cfg.timing.window_sec,
        min_interval_ms=cfg.shot.min_interval_ms,
        max_attempts=cfg.shot.max_attempts,
        prewarm_sec=cfg.shot.prewarm_sec,
        prewarm=lambda: do_prewarm(cli, cfg, zones[0]),
        log=LOG.info,
    )
    outcome = volley.fire_all()
    return report_outcome(cfg, cli, outcome, target_ts, fire_ts)


def builder_for(cfg: Config):
    return build_cvm_payload if cfg.target.product == "cvm" else build_lh_payload


def price_payload(cfg: Config, zone: str):
    """预热用的询价请求。真正建机的 field 集不能直接拿去询价：
    CVM 询价收 InstanceChargePrepaid/Placement 等，但不认 ClientToken 之外的差异；
    轻量询价只认 BundleId/BlueprintId/InstanceCount/InstanceChargePrepaid。
    这里按产品各自裁剪，避免预热就吃 InvalidParameter。"""
    t = cfg.target
    if t.product == "cvm":
        p = build_cvm_payload(cfg, zone)
        p.pop("ClientToken", None)
        return p
    return {
        "BundleId": t.bundle_id,
        "BlueprintId": t.blueprint_id,
        "InstanceCount": t.count,
        "InstanceChargePrepaid": {"Period": t.period_months, "RenewFlag": t.renew_flag},
    }


def do_prewarm(cli: TencentCloudClient, cfg: Config, zone: str) -> ApiResult:
    payload = price_payload(cfg, zone)
    return (cli.cvm_price if cfg.target.product == "cvm" else cli.lh_price)(payload)


def report_outcome(cfg: Config, cli: Optional[TencentCloudClient],
                   outcome, target_ts: float, fire_ts: float = 0.0) -> int:
    from . import notify

    if outcome.success:
        ids = outcome.instance_ids
        # 耗时基准是**实际放闸时刻** fire_ts（= target_ts - lead_ms/1000），
        # 不是名义开抢时间 target_ts；否则提前量会被算成负数耗时。
        base = fire_ts or target_ts
        cost_ms = (outcome.first_ok_ts - base) * 1000
        LOG.info("=" * 60)
        LOG.info("抢购成功！InstanceIds = %s", ids)
        LOG.info("下单耗时 %+.0fms（相对放闸时刻，提前量 %dms）", cost_ms, cfg.timing.lead_ms)
        msg = f"【腾讯云抢购成功】{','.join(ids)} 耗时{cost_ms:+.0f}ms"
        # 自动支付：建机只是下单，必须付完才算数
        if cfg.shot.auto_pay and cli is not None:
            pay_msg = _auto_pay(cfg, cli, outcome)
            LOG.info("支付结果: %s", pay_msg)
            msg += f" | {pay_msg}"
        LOG.info("若未支付，请尽快到控制台「订单」完成付款，超时订单会被释放。")
        notify.send(cfg.notify.webhook, msg, cfg.notify.webhook_type, cfg.notify.bark_url)
        return 0

    LOG.error("=" * 60)
    LOG.error("没抢到：%s", outcome.result or outcome.details)
    notify.send(cfg.notify.webhook, f"【腾讯云抢购失败】{outcome.result}", cfg.notify.webhook_type,
                cfg.notify.bark_url)
    return 1


def _auto_pay(cfg: Config, cli: TencentCloudClient, outcome) -> str:
    """建机成功后订单处于「待支付」，尝试立刻付款。

    RunInstances / CreateInstances 的响应只有 InstanceIdSet，**不带订单号**，
    所以先用 billing.DescribeDealsByCond(Status=1 待支付) 捞最近的未支付单。
    接口不支持批量 DealIds，返回的是 DealSet，字段是 OrderId / BigDealId。
    """
    deal_ids: List[str] = []
    if outcome.result is not None:
        deal_ids += [str(x) for x in (outcome.result.data.get("DealIds") or [])]
    if not deal_ids:
        d = cli.deals(status=1, limit=20)   # 1 = 待支付
        if d.ok:
            for x in d.data.get("Deals", []):   # 注意是 Deals，不是 DealSet
                bid = x.get("BigDealId") or x.get("OrderId")
                if bid:
                    deal_ids.append(str(bid))
            if deal_ids:
                LOG.info("DescribeDealsByCond 找到待支付订单: %s", deal_ids[:5])
        else:
            LOG.warning("查询待支付订单失败: %s", d)
    if not deal_ids:
        LOG.warning("没拿到订单号，无法自动支付，请手动去控制台付款")
        return "需手动付款"
    # 只自动支付刚才这一单：取最新一条，避免把历史未付订单一起付了
    newest = deal_ids[0]
    r = cli.pay_deals([newest], auto_voucher=True)
    LOG.info("PayDeals(%s): %s", newest, r)
    if r.ok:
        return "已支付"
    LOG.warning("支付失败(%s)，请手动付款，订单保留时间有限", r.code)
    return f"支付失败:{r.code}"


# --------------------------------------------------------------------------
def cmd_discover(args: argparse.Namespace) -> int:
    """列出该地域可售的规格/镜像/套餐，帮你把 config.yaml 填对。"""
    cfg = Config.load(args.config)
    cli = client_from_cfg(cfg)
    if cfg.target.product == "lighthouse":
        r = cli.lh_bundles()
        if not r.ok:
            LOG.error("DescribeBundles 失败: %s", r)
            return 3
        print(f"{'BundleId':<34}{'CPU':>4}{'内存GB':>7}{'流量GB':>8}{'价格':>10}")
        for b in r.data.get("BundleSet", []):
            print(f"{b.get('BundleId',''):<34}{b.get('CPU',0):>4}{b.get('Memory',0):>7}"
                  f"{b.get('TrafficPackageSize',0):>8}{b.get('Price',0):>10}")
        r2 = cli.lh_blueprints()
        if r2.ok:
            print("\n常用镜像(BlueprintId):")
            for bp in r2.data.get("BlueprintSet", [])[:20]:
                print(f"  {bp.get('BlueprintId',''):<28}{bp.get('BlueprintName','')}"
                      f"  [{bp.get('Platform','')}]")
        return 0

    r = cli.cvm("DescribeInstanceTypeConfigs", {"Filters": [
        {"Name": "zone", "Values": [args.zone or f"{cfg.target.region}-3"]}]})
    if not r.ok:
        r = cli.cvm("DescribeInstanceTypeConfigs", {})
    if not r.ok:
        LOG.error("DescribeInstanceTypeConfigs 失败: %s", r)
        return 3
    rows = r.data.get("InstanceTypeConfigSet", [])
    if args.grep:
        rows = [x for x in rows if args.grep in x.get("InstanceType", "")]
    print(f"{'实例规格':<22}{'CPU':>4}{'内存GB':>7}{'族':>12}")
    for x in rows[: args.limit]:
        print(f"{x.get('InstanceType',''):<22}{x.get('CPU',0):>4}{x.get('Memory',0):>7}"
              f"{x.get('InstanceFamily',''):>12}")
    r2 = cli.cvm("DescribeImages", {"Limit": 20, "ImageType": ["PUBLIC_IMAGE"]})
    if r2.ok:
        print("\n公共镜像(ImageId):")
        for i in r2.data.get("ImageSet", [])[:20]:
            print(f"  {i.get('ImageId',''):<16}{i.get('ImageDescription','')[:50]}")
    return 0


def cmd_web(args: argparse.Namespace) -> int:
    from .webmode import Replayer, RequestTemplate

    cfg = Config.load(args.config)
    tpl = RequestTemplate.load(cfg.web.template_path)
    if cfg.web.cookie:
        tpl.headers["Cookie"] = cfg.web.cookie
    if cfg.web.user_agent:
        tpl.headers["User-Agent"] = cfg.web.user_agent
    if cfg.web.referer:
        tpl.headers.setdefault("Referer", cfg.web.referer)
    LOG.info("模板 %s  %s  body=%dB", cfg.web.template_path, tpl.url[:100], len(tpl.body))

    target_ts = parse_start_at(cfg.timing.start_at)
    offset = _calib(cfg, 5)
    fire_ts = target_ts - cfg.timing.lead_ms / 1000.0
    LOG.info("时钟偏移 %+.0fms，%.1fs 后开火", offset * 1000, fire_ts - time.time() - offset)

    rp = Replayer(tpl, threads=cfg.web.threads, timeout=cfg.shot.timeout_sec,
                  min_interval_ms=cfg.web.min_interval_ms, log=LOG.info)
    res = rp.run(fire_ts, window=cfg.timing.window_sec, clock_offset=offset)

    from . import notify
    if res.ok:
        LOG.info("=" * 60)
        LOG.info("提交成功(%s)! 响应: %s", res.reason, res.text[:800])
        LOG.info("请立刻到 https://buy.cloud.tencent.com/ 的「我的订单」付款。")
        notify.send(cfg.notify.webhook, f"【腾讯云抢购成功】{res.reason} {res.text[:200]}",
                    cfg.notify.webhook_type, cfg.notify.bark_url)
        return 0
    LOG.error("未成功: %s | %s", res.reason, res.text[:400])
    notify.send(cfg.notify.webhook, f"【腾讯云抢购失败】{res.reason}",
                cfg.notify.webhook_type, cfg.notify.bark_url)
    return 1


def cmd_capture(args: argparse.Namespace) -> int:
    from .webmode import capture_with_playwright
    capture_with_playwright(
        template_path=args.out,
        activity_url=args.url,
        match=args.match,
        timeout_sec=args.timeout,
        headless=args.headless,
    )
    return 0


def cmd_import_curl(args: argparse.Namespace) -> int:
    from .webmode import parse_curl, RequestTemplate
    raw = sys.stdin.read() if args.file in (None, "-") else open(args.file, encoding="utf-8").read()
    tpl: RequestTemplate = parse_curl(raw)
    tpl.success_json_key = args.success_key
    tpl.success_json_value = args.success_value
    if args.contains:
        tpl.success_contains = args.contains
    tpl.dump(args.out)
    LOG.info("已写入 %s: %s %s  头%d个 body=%dB", args.out, tpl.method, tpl.url[:100],
             len(tpl.headers), len(tpl.body))
    LOG.info("下一步: 先 python -m tcloud_seckill web --config config.yaml --check 单发一次验证")
    return 0


def cmd_web_check(args: argparse.Namespace) -> int:
    from .webmode import Replayer, RequestTemplate
    cfg = Config.load(args.config)
    tpl = RequestTemplate.load(cfg.web.template_path)
    if cfg.web.cookie:
        tpl.headers["Cookie"] = cfg.web.cookie
    res = Replayer(tpl, threads=1, timeout=cfg.shot.timeout_sec, log=LOG.info).fire_once()
    LOG.info("单发结果 ok=%s reason=%s status=%s %0.1fms", res.ok, res.reason,
             res.status, res.elapsed_ms)
    print(res.text[:2000])
    return 0 if res.ok else 1


# --------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="tcloud-seckill",
        description="腾讯云限时秒杀抢购工具（API 直连 / 浏览器请求回放 双模式）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""\
示例:
  # 1. 对表
  python -m tcloud_seckill calibrate
  # 2. 用 API 查配置是否可买（不会下单）
  python -m tcloud_seckill probe -c config.yaml
  # 3. 抢（API 模式，原价单）
  python -m tcloud_seckill api -c config.yaml
  # 4. 活动价：抓请求 -> 检查 -> 抢
  python -m tcloud_seckill capture --url "https://buy.cloud.tencent.com/act/pro/xxx"
  python -m tcloud_seckill web-check -c config.yaml
  python -m tcloud_seckill web -c config.yaml
""")
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("calibrate", help="校准本机与腾讯云的时间差")
    c.add_argument("--rounds", type=int, default=7)
    c.add_argument("--no-ntp", action="store_true", help="跳过 NTP，只用 HTTP Date 头")
    c.add_argument("--ntp-host", action="append", metavar="HOST",
                   help="指定 NTP 服务器（可重复），默认 ntp.tencent.com 等")
    c.set_defaults(func=cmd_calibrate)

    for name, fn, helptext in (
        ("probe", cmd_probe, "只查询：可用区/镜像/套餐/价格，不下单"),
        ("api", cmd_api, "API 模式并发下单（原价，适合库存型秒杀）"),
        ("web", cmd_web, "Web 模式并发重放浏览器下单请求（活动价）"),
        ("web-check", cmd_web_check, "Web 模式单发一次，验证模板是否可用"),
    ):
        s = sub.add_parser(name, help=helptext)
        s.add_argument("-c", "--config", default="config.yaml")
        s.set_defaults(func=fn)

    dis = sub.add_parser("discover", help="列出可售规格/套餐/镜像，帮助填写配置")
    dis.add_argument("-c", "--config", default="config.yaml")
    dis.add_argument("--zone", default="")
    dis.add_argument("--grep", default="")
    dis.add_argument("--limit", type=int, default=30)
    dis.set_defaults(func=cmd_discover)

    cap = sub.add_parser("capture", help="用 Playwright 抓取活动页下单请求")
    cap.add_argument("--url", default="https://buy.cloud.tencent.com/",
                     help="活动页地址（秒杀页/购买页）")
    cap.add_argument("--match", default="deal", help="URL 关键字，如 /cgi-bin/deal")
    cap.add_argument("--out", default="template.json")
    cap.add_argument("--timeout", type=int, default=600)
    cap.add_argument("--headless", action="store_true")
    cap.set_defaults(func=cmd_capture)

    ic = sub.add_parser("import-curl", help="从 DevTools 的 cURL 生成模板")
    ic.add_argument("-f", "--file", default="-", help="cURL 文本文件，默认 stdin")
    ic.add_argument("-o", "--out", default="template.json")
    ic.add_argument("--success-key", default="code", help="成功判定字段，支持 a>b>c")
    ic.add_argument("--success-value", default=0)
    ic.add_argument("--contains", default="", help="改为：响应包含该串即成功")
    ic.set_defaults(func=cmd_import_curl)

    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    cfg_path = getattr(args, "config", "config.yaml")
    log_file = ""
    if os.path.exists(cfg_path):
        try:
            log_file = (Config.load(cfg_path).log_file or "")
        except Exception:  # noqa: BLE001
            pass
    setup_logging(log_file)
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        LOG.warning("已中断")
        return 130
    except SystemExit as exc:
        raise
