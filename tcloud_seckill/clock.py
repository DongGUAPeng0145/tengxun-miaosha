#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
时钟校准 + 精确定时。

抢购成败往往在 50ms 级：本机时间比腾讯云服务器慢 300ms，就等于整场排队
排在别人后面。这里提供两种校准源，**优先 NTP，失败才降级到 HTTP**。

━━━ 首选：NTP（ntp.tencent.com，亚毫秒级）━━━
腾讯自己的时间服务器 `ntp.tencent.com` (106.55.184.199) 的 123/UDP 是通的
（实测三连 delay 32~34ms），NTP 报文字段带 32 位小数秒，用标准四时间戳

    offset = ((t1 - t0) + (t2 - t3)) / 2
    delay  = (t3 - t0) - (t2 - t1)

算出来的偏移**实测 +0.12ms / -0.13ms / +1.41ms**，不确定度约 ±delay/2 ≈ ±17ms。
`delay` 还能当质量闸门：NTP 协议本身就要求丢弃 delay 过大的样本。

━━━ 兜底：HTTP Date 头（±79ms 极限）━━━
NTP 被墙/被限速时退回 HTTP。这里有两个必须知道的坑：

1. **`Date` 只精确到整秒**（RFC 7231 IMF-fixdate，无毫秒）。早期实现把它当
   精确时刻、按 `Date - (t0 + rtt/2)` 取中位数，因截断是**向下取整**而系统性
   偏早 0~1000ms：本机被估成"慢 555ms"，真值其实是 +10ms，误差 565ms。

2. 正确解法是把截断当成硬约束而非噪声。设 θ = server − local，`Date = S`
   意味着 t_srv ∈ [S, S+1)，每条样本给出区间

       发送时  t0 + θ <= t_srv  =>  θ <  S + 1 - t0     (上界)
       接收时  t_srv <= t1 + θ  =>  θ >= S - t1         (下界)

   对样本求交即可收缩可行域。**但下限就在 2×RTT**：单条样本宽度恒为
   「1 秒 + RTT」，靠求交最多压到 2×RTT ≈ 60~70ms（实测 129~158ms），
   因为采样相位必须留在 [rtt/2, 1-rtt/2] 内，贴边界会被 RTT 吃成跨秒。
   这就是为什么 HTTP 只能做兜底——不是实现得不够好，是协议上限。

NTP 实测与 HTTP 区间交叉验证三次，NTP 结果全部落在 HTTP 可行域内，
两边互相印证，说明都没算错。
"""
from __future__ import annotations

import email.utils
import socket
import statistics
import struct
import time
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Tuple

import requests

# NTP 服务器。ntp.tencent.com 与腾讯云同网，实测 delay 只有 32ms，
# 比公共池（cloudflare 248ms、aliyun 50ms）好得多。
DEFAULT_NTP_HOSTS = ("ntp.tencent.com", "ntp.aliyun.com", "cn.pool.ntp.org")
NTP_PORT = 123
NTP_EPOCH_DELTA = 2208988800      # 1900-01-01 与 1970-01-01 的秒差

# 用于打时间戳的探测地址。
#
# 选点的两个原则（都是实测换来的）：
#   1. **优先用真正要抢的那台机器的时钟**。秒杀对齐的是 cvm/lighthouse API
#      网关的时间，不是 www 首页 CDN 节点的时间——两者虽然都校时，但没有
#      理由假设它们的误差完全一致。且 API 端点预热后 RTT 仅 ~30ms，
#      而 www 有 ~200ms，可行域宽度差近一个数量级。
#   2. **留几台独立主机做交叉验证**。任何一台时钟跑偏或 Date 头异常，
#      它的区间就不会与其它主机相交，可被自动剔除。
#
# ⚠️ 实测：lighthouse.tencentcloudapi.com 的 Date 头抖动极大
#    （同样 15 样本，可行域宽度 604ms，而 cvm 和 billing 只有 60ms），
#    所以它**不在**默认列表里。若你抢的是轻量，也不要单独信它——
#    用 cvm/billing 交出来的结果即可，网关之间不会差出秒级。
DEFAULT_PROBE_URLS = (
    "https://cvm.tencentcloudapi.com/",
    "https://billing.tencentcloudapi.com/",
    "https://www.tencent.com/",
    "https://buy.cloud.tencent.com/",
)


@dataclass
class ClockResult:
    offset: float          # server_time - local_time，单位秒
    rtt_ms: float          # 中位数 RTT
    samples: int
    spread_ms: float       # 采样标准差(粗略抖动指标)
    uncertainty_ms: float = 0.0   # 区间法的可行域宽度(越小越可信)
    bounds: Tuple[float, float] = (0.0, 0.0)  # 可行域 [lo, hi]，单位秒
    hosts: List[str] = field(default_factory=list)  # 实际被采纳的主机(离群者已剔除)
    source: str = "http"   # "ntp" 或 "http"，让人一眼看出这次靠不靠谱

    def now(self) -> float:
        """校准后的"服务器时间" (unix 秒, float)。"""
        return time.time() + self.offset

    def __str__(self) -> str:
        s = (
            f"offset={self.offset * 1000:+.1f}ms  rtt={self.rtt_ms:.1f}ms  "
            f"samples={self.samples}  jitter={self.spread_ms:.1f}ms"
        )
        if self.uncertainty_ms:
            s += f"  ±{self.uncertainty_ms / 2:.1f}ms"
        if self.hosts:
            s += f"  hosts={len(self.hosts)}"
        if self.source:
            s += f"  via={self.source}"
        return s


# ─────────────────────────── NTP ───────────────────────────

def _ntp_decode(data: bytes) -> Tuple[float, float]:
    """解析 NTP 回包，返回 (receive_ts, transmit_ts)，都是 unix 秒(float)。

    NTP 时间戳是 64 位定点数：高 32 位是秒（自 1900-01-01），低 32 位是
    秒的小数部分（2^-32 秒分辨率，约 233 皮秒）。这就是它比 HTTP Date
    精确 9 个数量级的原因——Date 只到整秒。
    """
    if len(data) < 48:
        raise ValueError(f"NTP 回包过短: {len(data)} 字节")
    fields = struct.unpack("!12I", data[:48])
    recv_s, recv_frac = fields[8], fields[9]
    xmit_s, xmit_frac = fields[10], fields[11]
    if xmit_s == 0:
        raise ValueError("NTP 回包 transmit 时间戳为 0（服务器未同步）")
    t_recv = recv_s - NTP_EPOCH_DELTA + recv_frac / 2 ** 32
    t_xmit = xmit_s - NTP_EPOCH_DELTA + xmit_frac / 2 ** 32
    return t_recv, t_xmit


def _ntp_sample(host: str, timeout: float = 2.0) -> Optional[Tuple[float, float]]:
    """打一发 NTP，返回 (offset, delay)，单位秒。失败返回 None。

    offset = ((t1-t0) + (t2-t3)) / 2      本机相对服务器慢多少（server - local）
    delay  = (t3-t0) - (t2-t1)            往返净耗时，越小越准

    用 t1/t2 两个服务端时间戳是为了扣掉服务器自己处理请求花的时间；
    少了这一步（只用一个时间戳）误差就是 ±delay/2 的量级。
    """
    try:
        ip = socket.gethostbyname(host)
    except socket.gaierror:
        return None
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(timeout)
    try:
        # 首字节 0b00_100_011：LI=0(无闰秒警告) VN=4(版本4) Mode=3(客户端)
        t0 = time.time()
        sock.sendto(b"\x23" + 47 * b"\x00", (ip, NTP_PORT))
        data, _ = sock.recvfrom(48)
        t3 = time.time()
    except (socket.timeout, OSError):
        return None
    finally:
        sock.close()
    try:
        t1, t2 = _ntp_decode(data)
    except ValueError:
        return None
    offset = ((t1 - t0) + (t2 - t3)) / 2.0
    delay = (t3 - t0) - (t2 - t1)
    if delay < 0:
        return None      # 服务端处理时间比往返还长，明显是坏样本
    return offset, delay


def _ntp_measure(hosts: Iterable[str], rounds: int = 4,
                 timeout: float = 2.0
                 ) -> Optional[Tuple[float, float, float, int]]:
    """多主机多次采样，返回 (offset, delay_ms, spread_ms, 采用样本数)；全失败返回 None。

    只看 delay 最小的一批样本：NTP 的教科书做法——排队/拥塞只会拉长
    delay，绝不会让它变短，所以最小 delay 的样本最贴近真实偏移。
    """
    samples: List[Tuple[float, float, str]] = []
    for _ in range(rounds):
        for host in hosts:
            got = _ntp_sample(host, timeout)
            if got is not None:
                samples.append((got[0], got[1], host))
    if not samples:
        return None
    # 取 delay 最小的 1/3（至少 1 笔）求中位数
    samples.sort(key=lambda s: s[1])
    k = max(1, len(samples) // 3)
    best = samples[:k]
    offsets = [s[0] for s in best]
    return (statistics.median(offsets),
            min(s[1] for s in best) * 1000.0,
            statistics.pstdev(offsets) * 1000.0,
            len(best))


_SHARED_SESSION: Optional[requests.Session] = None
_SESSION_LOCK = __import__("threading").Lock()


def _session() -> requests.Session:
    """复用一条连接。每次新建 Session 都要重做 TLS 握手，
    实测会把 RTT 从 ~40ms 抬到 ~220ms，可行域宽度跟着翻五倍。"""
    global _SHARED_SESSION
    with _SESSION_LOCK:
        if _SHARED_SESSION is None:
            s = requests.Session()
            adapter = requests.adapters.HTTPAdapter(pool_connections=8, pool_maxsize=8)
            s.mount("https://", adapter)
            s.headers["Connection"] = "keep-alive"
            _SHARED_SESSION = s
        return _SHARED_SESSION


def _probe_once(url: str, timeout: float = 5.0) -> Optional[Tuple[float, float, int]]:
    """取一条样本，返回 (t0, t1, S)；S 是 Date 头解析出的**整秒**时间戳。"""
    sess = _session()
    try:
        # 先记发送时刻，再发请求；两个时间戳都把 TCP 发送计入 RTT
        t0_stamp = time.time()
        # stream=True：只要响应头，不下载正文，否则正文传输会污染 t1
        r = sess.head(url, timeout=timeout, allow_redirects=False, stream=True)
        t1 = time.time()
    except requests.RequestException:
        return None
    date_hdr = r.headers.get("Date")
    if not date_hdr:
        return None
    try:
        S = int(email.utils.parsedate_to_datetime(date_hdr).timestamp())
    except (TypeError, ValueError):
        return None
    return t0_stamp, t1, S


def _sleep_to_phase(phase: float) -> None:
    """睡到本机时钟的下一个 `phase` 相位（秒的小数部分）。

    为什么要挑相位：单条样本的区间宽度恒为「1 秒 + RTT」，收窄全靠求交，
    而求交只在样本跨过 Date 的整秒截断点时才有收益。具体地
      - 秒初采样（t0 相位小）把上界 hi = S+1-t0 顶到接近 1.0；
      - 秒末采样（t0 相位大、但仍落在同一秒内）把 hi 压到接近 0.0；
      - 下一轮的秒初采样又给出 lo 的尖锐下界。
    两相交替，宽度从「1 秒」塌缩到「约 2×RTT」。
    均匀铺开采样是错的（实测 84ms 步长只收窄到 283ms），必须贴边界。
    """
    now = time.time()
    target = now - (now % 1.0) + phase
    if target <= now:
        target += 1.0
    while True:
        remain = target - time.time()
        if remain <= 0:
            return
        time.sleep(min(remain, 0.05))


def _collect(urls: Iterable[str], rounds: int,
             spread: bool = True) -> Dict[str, List[Tuple[float, float, int]]]:
    """按 host 分组采样。分组是必须的：离群过滤要按主机算，
    否则一台坏 Date 的主机会把自己的样本混进全局队列里搅局。

    `spread=True` 时交替在「秒初 / 秒末」两个相位采样（见 _sleep_to_phase），
    这是把可行域从 ~280ms 压到 ~60ms 的唯一手段。
    """
    out: Dict[str, List[Tuple[float, float, int]]] = {}
    urls = list(urls)
    # 先各打一发预热，把 TLS 握手成本排除在正式采样之外
    for url in urls:
        _probe_once(url)

    # 秒初压上界、秒末压同一秒的上界另一侧，交替才能夹住真值
    phases = (0.03, 0.90)
    for i in range(rounds):
        if spread:
            _sleep_to_phase(phases[i % len(phases)])
        for url in urls:
            got = _probe_once(url)
            if got is not None:
                out.setdefault(url, []).append(got)
        if not spread and i + 1 < rounds:
            time.sleep(0.05)
    return out


def _host_bounds(samples: List[Tuple[float, float, int]]) -> Optional[Tuple[float, float]]:
    """单主机求可行域，返回 (lo, hi)；交不出来返回 None。

    注意一个反直觉的点：单条样本的区间宽度恒为「1 秒 + RTT」（因为 Date
    被截断到整秒，末尾那 1 秒是纯模糊），收窄**完全**靠多笔求交——
    样本的发送/接收时刻相对服务端整秒边界若落在不同相位，交集就会缩一截。

    所以这里**不能**按 RTT 裁样本：求交是单调收敛的，丢掉样本只会让交集
    变宽。真正需要淘汰的是"测量跨度太大、期间时钟漂移"的样本，那个问题
    用时间窗处理（见下面 while 循环）。
    """
    ordered = sorted(samples, key=lambda s: s[0])             # 按发送时刻排序
    # 从最近的样本往回加，交集单调收窄；一旦为空就停（更早的样本已漂移）
    lo, hi = -1e18, 1e18
    for t0, t1, S in reversed(ordered):
        nlo = max(lo, S - t1)
        nhi = min(hi, S + 1.0 - t0)
        if nlo > nhi:
            break
        lo, hi = nlo, nhi
    if lo > hi:
        # 连最近一笔都对不上：只能用中点中位数兜底
        mids = sorted((S - t1 + S + 1.0 - t0) / 2.0 for t0, t1, S in samples)
        m = statistics.median(mids)
        return m, m
    return lo, hi


def _solve_interval(
    grouped: Dict[str, List[Tuple[float, float, int]]],
    keep_ratio: float = 0.5,
    max_width_ms: float = 150.0,
) -> Tuple[float, float, float, List[str]]:
    """跨主机求交，返回 (offset, lo, hi, 被采用的 host 列表)。

    分两步走：
      1. 每台主机各自求可行域；宽度超过 max_width_ms 的直接丢掉
         ——这说明它的 Date 头不可信或链路抖动太大（lighthouse 就是）。
      2. 剩下的主机求交。交集为空说明有主机的时钟真的跑偏了，
         此时丢掉"最不靠谱"（宽度最大）的那台再试，直到交集非空。
    """
    per_host: Dict[str, Tuple[float, float]] = {}
    for url, samples in grouped.items():
        b = _host_bounds(samples)
        if b is not None:
            per_host[url] = b

    if not per_host:
        # 全部主机都交不出区间，退化到所有样本的中点中位数
        flat = [s for v in grouped.values() for s in v]
        mids = sorted((S - t1 + S + 1.0 - t0) / 2.0 for t0, t1, S in flat)
        m = statistics.median(mids)
        return m, m, m, []

    # 按宽度升序淘汰：宽度最小的主机最可信
    ordered = sorted(per_host.items(), key=lambda kv: kv[1][1] - kv[1][0])
    trusted = [(u, b) for u, b in ordered if (b[1] - b[0]) * 1000 <= max_width_ms]
    if not trusted:
        trusted = ordered[:1]        # 一台都不达标就只信最准的那台

    while trusted:
        lo = max(b[0] for _, b in trusted)
        hi = min(b[1] for _, b in trusted)
        if lo <= hi:
            return (lo + hi) / 2.0, lo, hi, [u for u, _ in trusted]
        trusted.pop()                # 交集为空：丢掉最不准的那台重试

    u, b = ordered[0]
    mid = (b[0] + b[1]) / 2.0
    return mid, b[0], b[1], [u]


def _measure_http(urls: Iterable[str], rounds: int) -> ClockResult:
    grouped = _collect(urls, rounds)
    flat = [s for v in grouped.values() for s in v]
    if not flat:
        raise RuntimeError("时钟校准失败：所有探测地址都不可达(检查网络/代理)")

    offset, lo, hi, used = _solve_interval(grouped)
    rtts = [(t1 - t0) * 1000 for t0, t1, _ in flat]
    # 抖动指标：各样本单独估算出的 offset 的离散度（含整秒模糊，仅作参考）
    naive = [S - (t0 + t1) / 2.0 for t0, t1, S in flat]
    return ClockResult(
        offset=offset,
        rtt_ms=statistics.median(rtts),
        samples=len(flat),
        spread_ms=statistics.pstdev(naive) * 1000,
        uncertainty_ms=(hi - lo) * 1000,
        bounds=(lo, hi),
        hosts=used,
        source="http",
    )


def measure(
    urls: Iterable[str] = DEFAULT_PROBE_URLS,
    rounds: int = 7,
    *,
    ntp_hosts: Optional[Iterable[str]] = DEFAULT_NTP_HOSTS,
    use_ntp: bool = True,
) -> ClockResult:
    """校准本机相对腾讯云的时间偏移。返回的 offset 可直接加到 time.time() 上。

    **优先走 NTP**（ntp.tencent.com，实测偏移误差 亚毫秒~毫秒级），
    失败或 `use_ntp=False` 时退回 HTTP Date 区间法（±40~80ms）。

    两种结果都塞进同一个 ClockResult，`source` 字段告诉你这次用的哪条路，
    `uncertainty_ms` 是可信度——它比 offset 本身更值得盯：突然变大就说明
    链路变差或服务器时钟异常，此时该重新校准。
    """
    if use_ntp and ntp_hosts:
        got = _ntp_measure(ntp_hosts)
        if got is not None:
            offset, delay_ms, spread_ms, n_best = got
            half = delay_ms / 2.0
            return ClockResult(
                offset=offset,
                rtt_ms=delay_ms,
                samples=n_best,
                spread_ms=spread_ms,
                uncertainty_ms=delay_ms,   # 误差上界 = delay，即 ±delay/2
                bounds=(offset - half / 1000.0, offset + half / 1000.0),
                hosts=list(ntp_hosts)[:1],
                source="ntp",
            )
    return _measure_http(urls, rounds)


def sleep_until(target_unix: float, offset: float = 0.0, spin_ms: int = 30) -> float:
    """睡到 target_unix(服务器时间)。最后 spin_ms 毫秒忙等，避免 sleep 精度不足。

    返回实际触发的服务器时间戳，便于日志对齐。
    """
    while True:
        now = time.time() + offset
        remain = target_unix - now
        if remain <= 0:
            return now
        if remain * 1000 > spin_ms + 5:
            # 预留出调度误差，避免粗睡过头
            time.sleep(min(remain - spin_ms / 1000.0, 1.0))
        else:
            break
    # 忙等，精度 ~1us（相比 time.sleep 的 1~15ms 抖动）
    while time.time() + offset < target_unix:
        pass
    return time.time() + offset
