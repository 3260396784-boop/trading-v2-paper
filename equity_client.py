"""
US & HK Stock Market Data Client (Yahoo Finance public chart API, zero-dependency).

Supports:
- Real-time / latest market price & multi-year daily/hourly OHLCV candles for:
  * US Stocks & ETFs (e.g., NVDA, AAPL, MSFT, TSLA, META, AMZN, GOOGL, AMD, QQQ, SPY)
  * HK Stocks & ETFs (e.g., 0700.HK, 9988.HK, 3690.HK, 1810.HK, 1211.HK, 0981.HK, 9618.HK, 2800.HK)
- Local JSON caching under data/ for fast offline re-runs.
- #26 Data Freeze check adapted for market trading days (accounts for weekends/holidays).
"""

import concurrent.futures
import http.cookiejar
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple


USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"

DEFAULT_US_UNIVERSE = [
    # Core 12
    "NVDA",
    "AAPL",
    "MSFT",
    "TSLA",
    "META",
    "AMZN",
    "GOOGL",
    "AMD",
    "PLTR",
    "COIN",
    "QQQ",
    "SPY",
    # Expanded 13 liquid leaders & high-beta growth (total 25)
    "AVGO",
    "NFLX",
    "ORCL",
    "CRM",
    "UBER",
    "TSM",
    "ARM",
    "MSTR",
    "HOOD",
    "MU",
    "CRWD",
    "SHOP",
    "IWM",
]

DEFAULT_HK_UNIVERSE = [
    "0700.HK",  # 腾讯控股
    "9988.HK",  # 阿里巴巴-W
    "3690.HK",  # 美团-W
    "1810.HK",  # 小米集团-W
    "1211.HK",  # 比亚迪股份
    "0981.HK",  # 中芯国际
    "9618.HK",  # 京东集团-SW
    "9888.HK",  # 百度集团-SW
    "0941.HK",  # 中国移动
    "2800.HK",  # 盈富基金
]

HK_NAMES = {
    "0700.HK": "腾讯",
    "9988.HK": "阿里",
    "3690.HK": "美团",
    "1810.HK": "小米",
    "1211.HK": "比亚迪",
    "0981.HK": "中芯国际",
    "9618.HK": "京东",
    "9888.HK": "百度",
    "0941.HK": "中国移动",
    "2800.HK": "盈富基金",
}


class EquityAPIError(RuntimeError):
    pass


def _http_get_json(url: str, timeout: int = 12) -> Dict:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except (urllib.error.HTTPError, urllib.error.URLError) as e:
        raise EquityAPIError(f"Request failed for {url}: {e}") from e


class YahooEquityClient:
    """Public Yahoo Finance v8 chart API client for US & HK equities."""

    def __init__(self, cache_dir: str = "data"):
        self.cache_dir = cache_dir
        os.makedirs(cache_dir, exist_ok=True)

    def get_candles_and_meta(
        self,
        symbol: str,
        interval: str = "1d",
        period1: Optional[int] = None,
        period2: Optional[int] = None,
        range_str: Optional[str] = "6mo",
    ) -> Tuple[List[Dict], Dict]:
        """Fetch OHLCV candles and market metadata."""
        base = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}"
        params = {"interval": interval, "includePrePost": "false"}
        if period1 is not None and period2 is not None:
            params["period1"] = str(period1)
            params["period2"] = str(period2)
        else:
            params["range"] = range_str or "6mo"

        url = f"{base}?{urllib.parse.urlencode(params)}"
        payload = _http_get_json(url)
        chart = payload.get("chart", {})
        if chart.get("error"):
            raise EquityAPIError(f"Yahoo error for {symbol}: {chart['error']}")
        results = chart.get("result") or []
        if not results:
            raise EquityAPIError(f"Empty chart result for {symbol}")

        res = results[0]
        meta = res.get("meta", {})
        timestamps = res.get("timestamp") or []
        quote = (res.get("indicators", {}).get("quote") or [{}])[0]
        opens = quote.get("open") or []
        highs = quote.get("high") or []
        lows = quote.get("low") or []
        closes = quote.get("close") or []
        vols = quote.get("volume") or []

        candles: List[Dict] = []
        bar_ms = 86_400_000 if interval == "1d" else 3_600_000
        for i, ts in enumerate(timestamps):
            o = opens[i] if i < len(opens) else None
            h = highs[i] if i < len(highs) else None
            l = lows[i] if i < len(lows) else None
            c = closes[i] if i < len(closes) else None
            v = vols[i] if i < len(vols) else 0
            if None in (o, h, l, c) or c <= 0:
                continue
            ot_ms = int(ts) * 1000
            candles.append(
                {
                    "open_time": ot_ms,
                    "open": float(o),
                    "high": float(h),
                    "low": float(l),
                    "close": float(c),
                    "volume": float(v or 0.0),
                    "close_time": ot_ms + bar_ms - 1,
                    "quote_volume": float(v or 0.0) * float(c),
                }
            )
        return candles, meta

    def fetch_history_cached(
        self,
        symbol: str,
        interval: str,
        start_dt: datetime,
        end_dt: datetime,
    ) -> List[Dict]:
        safe_sym = symbol.replace(".", "_")
        cache_name = (
            f"eq_{safe_sym}_{interval}_{start_dt.strftime('%Y%m%d')}_{end_dt.strftime('%Y%m%d')}.json"
        )
        cache_path = os.path.join(self.cache_dir, cache_name)
        if os.path.exists(cache_path):
            with open(cache_path, "r", encoding="utf-8") as f:
                return json.load(f)

        p1 = int(start_dt.timestamp())
        p2 = int(end_dt.timestamp())
        candles, _ = self.get_candles_and_meta(symbol, interval=interval, period1=p1, period2=p2)
        if candles:
            with open(cache_path, "w", encoding="utf-8") as f:
                json.dump(candles, f)
        return candles

    def fetch_upcoming_earnings(self, symbols: List[str]) -> Dict[str, str]:
        """
        Fetch next upcoming earnings date (YYYY-MM-DD) for US & HK equities via
        Yahoo Finance quoteSummary(calendarEvents). Returns {symbol: 'YYYY-MM-DD'}.
        Fails gracefully per symbol so it never breaks a live paper cycle.
        """
        etfs = {"SPY", "QQQ", "2800.HK"}
        targets = [s for s in symbols if s not in etfs]
        if not targets:
            return {}

        cj = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
        opener.addheaders = [("User-Agent", USER_AGENT)]
        try:
            try:
                opener.open("https://fc.yahoo.com", timeout=6)
            except Exception:
                pass
            crumb = opener.open(
                "https://query2.finance.yahoo.com/v1/test/getcrumb", timeout=8
            ).read().decode("utf-8").strip()
        except Exception:
            return {}

        if not crumb:
            return {}

        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        out: Dict[str, str] = {}

        def _one(sym: str) -> Tuple[str, Optional[str]]:
            url = (
                f"https://query2.finance.yahoo.com/v10/finance/quoteSummary/"
                f"{urllib.parse.quote(sym)}?modules=calendarEvents&crumb={urllib.parse.quote(crumb)}"
            )
            try:
                raw = opener.open(url, timeout=8).read().decode("utf-8")
                data = json.loads(raw)
                res = (data.get("quoteSummary", {}).get("result") or [{}])[0]
                edates = res.get("calendarEvents", {}).get("earnings", {}).get("earningsDate") or []
                fmts = [e.get("fmt") for e in edates if isinstance(e, dict) and e.get("fmt")]
                future = [d for d in sorted(fmts) if d >= today_str]
                if future:
                    return sym, future[0]
            except Exception:
                pass
            return sym, None

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
            for f in concurrent.futures.as_completed([ex.submit(_one, s) for s in targets]):
                sym, dt_str = f.result()
                if dt_str:
                    out[sym] = dt_str
        return out


def check_equity_data_freeze(candles: List[Dict], now_ms: int, max_stale_days: int = 5) -> Tuple[bool, str]:
    """#26 Data Freeze check for stocks (allows up to 5 calendar days for long holiday weekends)."""
    if len(candles) < 4:
        return True, "Insufficient bars (<4)"
    last_ts = candles[-1]["open_time"]
    age_days = (now_ms - last_ts) / 86_400_000.0
    if age_days > max_stale_days:
        return True, f"Equity data stale: last bar is {age_days:.1f} days old"
    recent = candles[-4:-1]
    if all(
        c["open"] == recent[0]["open"]
        and c["high"] == recent[0]["high"]
        and c["low"] == recent[0]["low"]
        and c["close"] == recent[0]["close"]
        for c in recent
    ):
        return True, "Last 3 bars identical OHLC (suspended/frozen)"
    return False, "OK"
