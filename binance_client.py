"""
Binance Public Market Data Client (Zero-dependency, stdlib only).

Supports:
1. Live public market data via Binance Futures (fapi.binance.com) with automatic
   fallback to Binance official public market-data endpoint (data-api.binance.vision)
   if the current network exit IP receives HTTP 451 geo-restriction on fapi.
2. Official Binance Futures USDT-M historical archive downloads from
   https://data.binance.vision/data/futures/um/monthly/klines/ with local caching.
3. Built-in #26 Data Freeze detection.
"""

import csv
import io
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple


USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) trading-v2/1.0"

# Official Binance endpoints
FAPI_WWW_BASE = "https://www.binance.com"
FAPI_BASE = "https://fapi.binance.com"
DATA_API_BASE = "https://data-api.binance.vision"
ARCHIVE_UM_BASE = "https://data.binance.vision/data/futures/um"


class BinanceAPIError(RuntimeError):
    pass


def _http_get(url: str, timeout: int = 12) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as e:
        raise BinanceAPIError(f"HTTP {e.code} for {url}: {e.reason}") from e
    except urllib.error.URLError as e:
        raise BinanceAPIError(f"URL error for {url}: {e.reason}") from e


class BinancePublicClient:
    """Public read-only Binance client with automatic endpoint selection."""

    def __init__(self, prefer_futures: bool = True, cache_dir: str = "data"):
        self.prefer_futures = prefer_futures
        self.cache_dir = cache_dir
        os.makedirs(cache_dir, exist_ok=True)
        self.mode: Optional[str] = None  # "fapi" or "data-api"
        self.base_url: Optional[str] = None

    def detect_endpoint(self) -> Tuple[str, str]:
        """Detect which official Binance public endpoint is reachable."""
        candidates = []
        if self.prefer_futures:
            candidates.append(("fapi", FAPI_WWW_BASE, "/fapi/v1/time"))
            candidates.append(("fapi", FAPI_BASE, "/fapi/v1/time"))
        candidates.append(("data-api", DATA_API_BASE, "/api/v3/time"))

        errors = []
        for mode, base, path in candidates:
            try:
                raw = _http_get(base + path, timeout=8)
                data = json.loads(raw.decode("utf-8"))
                if "serverTime" in data:
                    self.mode = mode
                    self.base_url = base
                    return mode, base
            except Exception as exc:
                errors.append(f"{mode} ({base}): {exc}")
        raise BinanceAPIError("All Binance public endpoints failed:\n" + "\n".join(errors))

    def _ensure_endpoint(self) -> None:
        if not self.mode or not self.base_url:
            self.detect_endpoint()

    def get_server_time_ms(self) -> int:
        self._ensure_endpoint()
        path = "/fapi/v1/time" if self.mode == "fapi" else "/api/v3/time"
        data = json.loads(_http_get(self.base_url + path).decode("utf-8"))
        return int(data["serverTime"])

    def get_klines(
        self,
        symbol: str,
        interval: str = "4h",
        limit: int = 200,
        start_time_ms: Optional[int] = None,
        end_time_ms: Optional[int] = None,
    ) -> List[Dict]:
        """Fetch OHLCV candles from Binance live public REST API."""
        self._ensure_endpoint()
        path = "/fapi/v1/klines" if self.mode == "fapi" else "/api/v3/klines"
        params = {"symbol": symbol, "interval": interval, "limit": limit}
        if start_time_ms is not None:
            params["startTime"] = start_time_ms
        if end_time_ms is not None:
            params["endTime"] = end_time_ms

        url = f"{self.base_url}{path}?{urllib.parse.urlencode(params)}"
        rows = json.loads(_http_get(url).decode("utf-8"))
        return [
            {
                "open_time": int(r[0]),
                "open": float(r[1]),
                "high": float(r[2]),
                "low": float(r[3]),
                "close": float(r[4]),
                "volume": float(r[5]),
                "close_time": int(r[6]),
                "quote_volume": float(r[7]),
                "trades": int(r[8]),
                "taker_buy_base": float(r[9]),
                "taker_buy_quote": float(r[10]),
            }
            for r in rows
        ]

    def get_ticker_24h(self, symbol: Optional[str] = None) -> List[Dict]:
        self._ensure_endpoint()
        path = "/fapi/v1/ticker/24hr" if self.mode == "fapi" else "/api/v3/ticker/24hr"
        url = self.base_url + path
        if symbol:
            url += f"?symbol={symbol}"
        raw = json.loads(_http_get(url).decode("utf-8"))
        if isinstance(raw, dict):
            return [raw]
        return raw

    def get_dynamic_usdt_universe(
        self,
        core_symbols: List[str],
        max_symbols: int = 36,
        min_quote_vol_usd: Optional[float] = None,
        max_24h_range_pct: float = 30.0,
    ) -> List[str]:
        """
        Dynamic breadth pool aligned with user's PDF rules:
        - USDT pairs with 24h quoteVolume >= $30M on Futures (fapi) or >= $5M on Spot (data-api)
        - 24h range <= 30%
        - Excludes all USD stablecoins, $1-pegged coins, fiat/gold-pegged tokens,
          leveraged tokens, and Binance tokenized US stock/ETF pairs (*BUSDT)
        - Always retains core_symbols (so BTCUSDT leader is guaranteed)
        """
        excluded_bases = {
            "DAI", "EUR", "EURI", "AEUR", "GBP", "AUD", "BRL", "TRY", "BIDR",
            "PAXG", "XAUT", "WBTC", "BETH", "WBETH", "STETH", "USTC", "U",
            # Exclude tokenized US equities/ETFs so Track 1 Crypto doesn't duplicate US Sleeve
            "NVDA", "AAPL", "MSFT", "TSLA", "META", "AMZN", "GOOGL", "AMD",
            "PLTR", "COIN", "QQQ", "SPY", "AVGO", "NFLX", "ORCL", "CRM",
            "UBER", "TSM", "ARM", "MSTR", "HOOD", "MU", "CRWD", "SHOP",
            "IWM", "INTC", "BABA", "PDD", "JPM",
        }
        selected = list(core_symbols)
        seen = set(selected)
        try:
            self._ensure_endpoint()
            if min_quote_vol_usd is None:
                min_quote_vol_usd = 30_000_000.0 if self.mode == "fapi" else 5_000_000.0
            tickers = self.get_ticker_24h()
        except Exception:
            return selected

        candidates = []
        for t in tickers:
            sym = t.get("symbol", "")
            if not sym.endswith("USDT") or sym in seen:
                continue
            base = sym[:-4]
            if (
                "USD" in base
                or base in excluded_bases
                or base.endswith(("UP", "DOWN", "BULL", "BEAR"))
            ):
                continue
            # Exclude Binance tokenized stock/ETF pairs (*BUSDT like MUB, NVDAB, SOXLB, KORUB)
            if len(base) >= 3 and base.endswith("B") and base not in {"BNB", "ARB", "CKB", "SHIB", "BGB"}:
                continue
            try:
                qvol = float(t.get("quoteVolume", 0.0))
                hi = float(t.get("highPrice", 0.0))
                lo = float(t.get("lowPrice", 0.0))
                last_px = float(t.get("lastPrice", 0.0))
                chg_pct = abs(float(t.get("priceChangePercent", 0.0) or 0.0))
            except (TypeError, ValueError):
                continue
            if qvol < min_quote_vol_usd or lo <= 0 or chg_pct > 150.0:
                continue
            rng_pct = (hi - lo) / lo * 100.0
            if rng_pct > max_24h_range_pct:
                continue
            if 0.985 <= last_px <= 1.015 and rng_pct < 1.0:
                continue
            candidates.append((qvol, sym))

        candidates.sort(reverse=True)
        for _, sym in candidates:
            if len(selected) >= max_symbols:
                break
            selected.append(sym)
            seen.add(sym)
        return selected

    def get_mark_or_last_price(self, symbol: str) -> Tuple[float, int]:
        """Return (price, timestamp_ms). Uses mark price on fapi, last price on data-api."""
        self._ensure_endpoint()
        if self.mode == "fapi":
            raw = json.loads(
                _http_get(f"{self.base_url}/fapi/v1/premiumIndex?symbol={symbol}").decode("utf-8")
            )
            return float(raw["markPrice"]), int(raw["time"])
        raw = json.loads(
            _http_get(f"{self.base_url}/api/v3/ticker/price?symbol={symbol}").decode("utf-8")
        )
        return float(raw["price"]), int(time.time() * 1000)

    def fetch_klines_range_rest(
        self,
        symbol: str,
        interval: str,
        start_dt: datetime,
        end_dt: datetime,
        sleep_sec: float = 0.08,
    ) -> List[Dict]:
        """Paginate Binance REST klines across a multi-year window with local cache."""
        cache_name = (
            f"{symbol}_{interval}_{start_dt.strftime('%Y%m%d')}_{end_dt.strftime('%Y%m%d')}.json"
        )
        cache_path = os.path.join(self.cache_dir, cache_name)
        if os.path.exists(cache_path):
            with open(cache_path, "r", encoding="utf-8") as f:
                return json.load(f)

        self._ensure_endpoint()
        start_ms = int(start_dt.timestamp() * 1000)
        end_ms = int(end_dt.timestamp() * 1000)
        limit = 1000
        out: List[Dict] = []
        cursor = start_ms

        while cursor < end_ms:
            batch = self.get_klines(
                symbol=symbol,
                interval=interval,
                limit=limit,
                start_time_ms=cursor,
                end_time_ms=end_ms,
            )
            if not batch:
                break
            out.extend(batch)
            last_open = batch[-1]["open_time"]
            if last_open < cursor or len(batch) < limit:
                break
            cursor = batch[-1]["close_time"] + 1
            if sleep_sec > 0:
                time.sleep(sleep_sec)

        # Deduplicate & sort
        dedup = {c["open_time"]: c for c in out}
        candles = [dedup[k] for k in sorted(dedup.keys())]
        with open(cache_path, "w", encoding="utf-8") as f:
            json.dump(candles, f)
        return candles

    def fetch_futures_archive_monthly(
        self,
        symbol: str,
        interval: str,
        year_months: List[Tuple[int, int]],
    ) -> List[Dict]:
        """Download official Binance Futures USDT-M monthly kline ZIPs from data.binance.vision."""
        if not year_months:
            return []
        y0, m0 = year_months[0]
        y1, m1 = year_months[-1]
        cache_path = os.path.join(
            self.cache_dir, f"um_{symbol}_{interval}_{y0}{m0:02d}_{y1}{m1:02d}.json"
        )
        if os.path.exists(cache_path):
            with open(cache_path, "r", encoding="utf-8") as f:
                return json.load(f)

        candles: Dict[int, Dict] = {}
        for y, m in year_months:
            fname = f"{symbol}-{interval}-{y}-{m:02d}.zip"
            url = f"{ARCHIVE_UM_BASE}/monthly/klines/{symbol}/{interval}/{fname}"
            try:
                raw_zip = _http_get(url, timeout=15)
            except BinanceAPIError:
                continue
            with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
                for member in zf.namelist():
                    if not member.endswith(".csv"):
                        continue
                    text = zf.read(member).decode("utf-8")
                    reader = csv.reader(io.StringIO(text))
                    for row in reader:
                        if not row or not row[0].isdigit():
                            continue
                        ot = int(row[0])
                        candles[ot] = {
                            "open_time": ot,
                            "open": float(row[1]),
                            "high": float(row[2]),
                            "low": float(row[3]),
                            "close": float(row[4]),
                            "volume": float(row[5]),
                            "close_time": int(row[6]),
                            "quote_volume": float(row[7]),
                            "trades": int(row[8]),
                            "taker_buy_base": float(row[9]),
                            "taker_buy_quote": float(row[10]),
                        }

        ordered = [candles[k] for k in sorted(candles.keys())]
        if ordered:
            with open(cache_path, "w", encoding="utf-8") as f:
                json.dump(ordered, f)
        return ordered


def check_data_freeze(candles: List[Dict], now_ms: int, max_stale_sec: int = 7200) -> Tuple[bool, str]:
    """
    #26 Data Freeze Safety Check:
    Returns (is_frozen, reason).
    Flags freeze if the most recent candle's close_time is older than max_stale_sec
    beyond current server time, or if the last 3 closed candles have identical OHLC.
    """
    if len(candles) < 4:
        return True, "Insufficient candles (<4)"
    latest = candles[-1]
    # Latest candle is usually still forming; check second-to-last (last closed)
    last_closed = candles[-2]
    age_sec = (now_ms - last_closed["close_time"]) / 1000.0
    interval_sec = max(60.0, (latest["open_time"] - last_closed["open_time"]) / 1000.0)
    if age_sec > interval_sec + max_stale_sec:
        return True, f"Data stale: last closed bar is {age_sec:.0f}s old (limit {interval_sec + max_stale_sec:.0f}s)"

    recent = candles[-4:-1]
    if all(
        c["open"] == recent[0]["open"]
        and c["high"] == recent[0]["high"]
        and c["low"] == recent[0]["low"]
        and c["close"] == recent[0]["close"]
        for c in recent
    ):
        return True, "Last 3 closed candles have identical OHLC (feed frozen)"

    return False, "OK"
