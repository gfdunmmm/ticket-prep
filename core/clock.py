"""时间基准层。

抢票场景下本机时钟常有几十毫秒到数秒的偏差，直接用它算倒计时会导致
"以为还有 3 秒、其实已经开售" 这类致命误判。本模块通过读取公共网站的
HTTP Date 响应头估算本机时钟偏差，并给出精度估计。

关键设计（踩过的坑）：
  * HTTP Date 可能来自 CDN 缓存，比真实时间慢几十秒。实测淘宝首页的
    Date 头就会稳定慢 40~60 秒，因此**不能**简单按 RTT 择优。
  * 正确做法：多源采样 -> 取中位数 -> 剔除偏离中位数超过 2 秒的离群样本
    -> 对存活样本按精度加权平均。
  * 请求带上时间戳查询参数，尽量绕过缓存拿到源站响应。
  * Date 头通常被截断到秒，故单样本服务器时间取 [S, S+1) 的中值 S+0.5，
    单样本精度 = RTT/2 + 0.5 秒；多源平均后误差会进一步收敛。
"""

from __future__ import annotations

import email.utils
import http.client
import ssl
import statistics
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import timezone
from urllib.parse import urlsplit

# 已知百度、京东、腾讯、网易的 Date 头与真实时间一致；淘宝首页 Date 来自缓存，已排除
DEFAULT_SOURCES = (
    "https://www.baidu.com",
    "https://www.jd.com",
    "https://www.qq.com",
    "https://www.163.com",
)

OUTLIER_THRESHOLD = 2.0  # 秒。偏离中位数超过该值的样本视为缓存污染

# HTTP Date 只精确到秒且是截断值，单样本固有 ±0.5 秒误差。多轮采样时
# 各样本的小数相位不同，平均后误差按 1/sqrt(n) 收敛，两轮四源约 ±0.2 秒。
SAMPLE_ROUNDS = 2
SAMPLE_INTERVAL = 0.4  # 秒，轮次间隔

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0 Safari/537.36"
)


@dataclass
class Calibration:
    ok: bool
    offset: float = 0.0        # 服务器时间 - 本机时间（秒）
    accuracy: float = 0.0      # 误差上界（秒）
    source: str = ""
    rtt: float = 0.0
    used: list[str] = field(default_factory=list)
    rejected: list[str] = field(default_factory=list)
    message: str = ""

    def describe(self) -> str:
        if not self.ok:
            return "未校准（使用本机时间）"
        sign = "+" if self.offset >= 0 else ""
        return f"偏差 {sign}{self.offset * 1000:.0f}ms（±{self.accuracy * 1000:.0f}ms）"

    def detail(self) -> str:
        parts = [self.message]
        if self.used:
            parts.append(f"采用 {len(self.used)} 个源")
        if self.rejected:
            parts.append(f"剔除 {len(self.rejected)} 个缓存污染源（{', '.join(self.rejected)}）")
        return "；".join(parts)


def _parse_date_header(value: str | None) -> float | None:
    if not value:
        return None
    try:
        dt = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).timestamp()
    return dt.timestamp()


def _evaluate(server_ts: float, t0: float, t1: float, url: str) -> tuple[float, float, float, str]:
    rtt = t1 - t0
    midpoint = (t0 + t1) / 2.0
    offset = (server_ts + 0.5) - midpoint
    accuracy = rtt / 2.0 + 0.5
    return offset, accuracy, rtt, url


def _probe_direct(url: str, timeout: float) -> tuple[float, float, float, str] | None:
    """直连探测：先完成 TCP/TLS 握手再计时，把握手开销排除在 RTT 之外。

    这一步很关键——用 urllib 时 RTT 里混进了 DNS + 三次握手 + TLS 协商
    （实测 120~150ms），而服务器生成 Date 的时刻明显更接近响应到达，
    导致偏差估计系统性偏大近 1 秒。预热连接后 RTT 只有 20ms 左右。
    """
    parts = urlsplit(url)
    if not parts.hostname:
        return None
    conn = http.client.HTTPSConnection(
        parts.hostname, parts.port or 443, timeout=timeout, context=ssl.create_default_context()
    )
    try:
        conn.connect()
        path = (parts.path or "/") + f"?_={int(time.time() * 1000)}"
        headers = {"User-Agent": USER_AGENT, "Cache-Control": "no-cache", "Pragma": "no-cache"}
        t0 = time.time()
        conn.request("HEAD", path, headers=headers)
        response = conn.getresponse()
        t1 = time.time()
        header_value = response.getheader("Date")
        try:
            response.read()
        except Exception:  # noqa: BLE001
            pass
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass

    server_ts = _parse_date_header(header_value)
    if server_ts is None:
        return None
    return _evaluate(server_ts, t0, t1, url)


def _probe_via_proxy(url: str, timeout: float) -> tuple[float, float, float, str] | None:
    """回退方案：走 urllib（自动读取系统代理设置）。"""
    bust = f"{'&' if '?' in url else '?'}_={int(time.time() * 1000)}"
    request = urllib.request.Request(
        url + bust,
        headers={"User-Agent": USER_AGENT, "Cache-Control": "no-cache", "Pragma": "no-cache"},
    )
    t0 = time.time()
    header_value = None
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            header_value = response.headers.get("Date")
            response.read(1)
    except urllib.error.HTTPError as exc:
        # 4xx/5xx 也代表已拿到服务器响应头，仍可用于校时
        header_value = exc.headers.get("Date") if exc.headers else None
    except Exception:  # noqa: BLE001 - 网络异常一律视为该源不可用
        return None
    t1 = time.time()

    server_ts = _parse_date_header(header_value)
    if server_ts is None:
        return None
    return _evaluate(server_ts, t0, t1, url)


def _probe(url: str, timeout: float) -> tuple[float, float, float, str] | None:
    """先试直连（精度高），失败再退回代理方式（兼容企业网络）。"""
    for strategy in (_probe_direct, _probe_via_proxy):
        try:
            result = strategy(url, timeout)
        except Exception:  # noqa: BLE001
            continue
        if result is not None:
            return result
    return None


class Clock:
    """带偏差补偿的时钟。未校准时退化为本机时间。"""

    def __init__(self, timeout: float = 3.0) -> None:
        self._offset = 0.0
        self._calibration: Calibration | None = None
        self._calibration_ts: float = 0.0
        self._timeout = timeout

    # ------------------------------------------------------------------ #
    def now(self) -> float:
        return time.time() + self._offset

    @property
    def offset(self) -> float:
        return self._offset

    @property
    def calibration(self) -> Calibration | None:
        return self._calibration

    def calibrated_at(self) -> float | None:
        return self._calibration_ts or None

    # ------------------------------------------------------------------ #
    def calibrate(self, timeout: float | None = None) -> Calibration:
        timeout = self._timeout if timeout is None else timeout

        samples: list[tuple[float, float, float, str]] = []
        for round_index in range(SAMPLE_ROUNDS):
            for url in DEFAULT_SOURCES:
                result = _probe(url, timeout)
                if result is not None:
                    samples.append(result)
            if round_index + 1 < SAMPLE_ROUNDS:
                time.sleep(SAMPLE_INTERVAL)

        if not samples:
            calibration = Calibration(ok=False, message="所有授时源均不可达（检查网络或代理设置），已回退到本机时间。")
            self._calibration = calibration
            self._calibration_ts = time.time()
            return calibration

        if len(samples) >= 3:
            median = statistics.median(s[0] for s in samples)
            kept = [s for s in samples if abs(s[0] - median) <= OUTLIER_THRESHOLD]
            rejected = [s for s in samples if abs(s[0] - median) > OUTLIER_THRESHOLD]
        else:
            kept, rejected = samples, []

        weights = [1.0 / max(s[1], 0.05) ** 2 for s in kept]
        total_weight = sum(weights)
        offset = sum(s[0] * w for s, w in zip(kept, weights)) / total_weight
        spread = (max(s[0] for s in kept) - min(s[0] for s in kept)) if len(kept) > 1 else 0.0
        # 单样本误差 RTT/2 + 0.5（Date 截断）；n 个独立样本平均后按 sqrt(n) 收敛
        worst_single = max(s[1] for s in kept)
        accuracy = max(0.05, (worst_single + spread / 2.0) / (len(kept) ** 0.5))
        best = min(kept, key=lambda s: s[2])
        hosts = sorted({s[3] for s in kept})

        calibration = Calibration(
            ok=True,
            offset=offset,
            accuracy=accuracy,
            source=best[3],
            rtt=best[2],
            used=hosts,
            rejected=sorted({s[3] for s in rejected}),
            message="校准成功" if len(hosts) >= 2 else "仅单源可用，置信度较低",
        )
        self._offset = offset
        self._calibration = calibration
        self._calibration_ts = time.time()
        return calibration

    def reset(self) -> None:
        self._offset = 0.0
        self._calibration = None

    def format_now(self) -> str:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.now()))
