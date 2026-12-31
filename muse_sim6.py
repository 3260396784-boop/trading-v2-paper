"""
Muse #4 / #6 Dual-Book Paper Trading Engine (v3.7 Aligned Spec).

Architecture (strictly isolated from Track 1 Daily Exp #46C):
- Dynamic Universe (Section 1): Top 40 USDT perpetuals by 24h quoteVolume (>=30M,
  24h amplitude <=30%, status=TRADING, BLACKLIST={}), extras allow TRADIFI_PERPETUAL
  & HK_EQUITY (never plain EQUITY). Full ordered 40-symbol snapshot persisted every cycle.
- Track 2 Signal Source (#4, Section 2): Closed 1h |chg| >= 1.2% + closed 15m same-direction
  confirm + BTC 4h trend gate (48h Pearson corr < 0.5 passes counter-trend; extras exempt)
  + 14-bar 1h ATR cost gate (>= 3.0x; extras exempt). SL -2% / TP +4%, $250 standard /
  $125 wild, max 4 pos, max 20/day, -3% daily halt, 1h cooldown.
  * CRITICAL v3.7 fix: When #4 is halted / full (>=4) / at daily cap (>=20), #4 keeps
    scanning in signal_only mode (signal_only_熔断 / signal_only_满仓 / signal_only_达日上限):
    #4 does NOT open, deduct fee, or increment entries_today, STILL emits the counter-limit
    signal to both #6 books, and places that symbol on 1h cooldown.
- Track 2 Target (#6, Section 3): Strict mirror of EVERY #4 signal (no independent scan).
  * #4 LONG @ P  -> #6 SHORT limit @ P * 1.01
  * #4 SHORT @ P -> #6 LONG  limit @ P * 0.99
  * Valid 30 minutes; TP +1.5% / SL -2.0%; duplicate skip if symbol already pending or open.
  * TWO isolated books driven by the exact same #4 signal_id stream:
      1) sim6_15m  (v3.7-aligned-15m, fill_model="15m_touch"): Muse primary parity book
         (15m touch fill skipping candle_start+900 <= placed_epoch, 15m exit).
      2) sim6_1m   (v3.7-audit-1m, fill_model="strict_1m"): Strict executable audit book
         (1m fill strictly open_time >= placed_epoch, paginated 1m exit strictly open_time > filled_epoch).
  * Dual-fee accounting: net_pnl_after_all_fees = gross_pnl - fee_in - fee_out.
  * Evaluation target: 100 closed limit-fill trades per book (never mix books).
- Safety boundary: Public Binance USD-M Futures API ONLY (https://www.binance.com/fapi/v1),
  no API keys, no signing, no real orders. Respects HTTP 418/429 cleanly.
"""

import argparse
import json
import math
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_DIR = os.path.join(BASE_DIR, "state")
SIM46_STATE_FILE = os.path.join(STATE_DIR, "sim46_state.json")
SIM46_TRADES_JSONL = os.path.join(STATE_DIR, "sim46_trades.jsonl")  # legacy v3.6 untouched
SIM46_TRADES_V37_JSONL = os.path.join(STATE_DIR, "sim46_trades_v37.jsonl")
SIM46_LEGACY_V36_STATE = os.path.join(STATE_DIR, "sim46_legacy_v36.json")
SIM46_LEGACY_V36_TRADES = os.path.join(STATE_DIR, "sim46_trades_legacy_v36.jsonl")
SIM46_REPORT_MD = os.path.join(STATE_DIR, "MUSE_SIM6_REPORT.md")
SIM46_LOG_FILE = os.path.join(STATE_DIR, "sim46.log")
PAPER_STATE_FILE = os.path.join(STATE_DIR, "paper_state.json")
EQUITY_CSV = os.path.join(STATE_DIR, "equity.csv")
TRADES_CSV = os.path.join(STATE_DIR, "trades.csv")
WEB_CONSOLE_HTML = os.path.join(BASE_DIR, "docs", "index.html")
STOP_FILE = os.path.join(BASE_DIR, "STOP")
KILL_FILE = os.path.join(BASE_DIR, "KILL")

CST = timezone(timedelta(hours=8))
FAPI_BASE = "https://www.binance.com/fapi/v1"
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"

# Version & Evaluation Constants (v3.7)
LEDGER_VERSION = "v3.7"
BOOK_VERSION_15M = "v3.7-aligned-15m"
BOOK_VERSION_1M = "v3.7-audit-1m"
EVAL_TARGET_TRADES = 100

# Frozen Universe & Spec Constants (Sections 1.1 - 1.5)
BLACKLIST = set()

EXTRA_EXEMPT_NAMES = {
    "XAUUSDT", "XAGUSDT", "PAXGUSDT", "XAUTUSDT", "KORUUSDT", "SKHYUSDT",
}

WILD_SYMBOLS = {
    "EVAAUSDT", "FIGHTUSDT", "MEMEUSDT", "PUMPUSDT", "TRUMPUSDT", "ASTERUSDT", "BLESSUSDT", "APEUSDT",
    "1000PEPEUSDT", "1000BONKUSDT", "1000SHIBUSDT", "PENGUUSDT", "WIFUSDT", "FARTCOINUSDT", "BTWUSDT",
    "LITUSDT", "LITEUSDT", "MARSCOINUSDT", "USELESSUSDT", "AKEUSDT", "VVVUSDT", "WLFIUSDT",
    "MINIMAXUSDT", "BULLAUSDT", "PONSUSDT",
}

MAJOR_COST_SYMBOLS = {"BTCUSDT", "ETHUSDT", "SOLUSDT"}
THIN_COST_SYMBOLS = WILD_SYMBOLS | {"HYPEUSDT"}

FEE_RATE_PER_SIDE = 0.0005  # 0.05% per side


class RateLimitError(RuntimeError):
    pass


def cst_now() -> datetime:
    return datetime.now(CST)


def cst_str(epoch_sec: Optional[float] = None) -> str:
    dt = datetime.fromtimestamp(epoch_sec, tz=CST) if epoch_sec is not None else cst_now()
    return dt.strftime("%Y-%m-%d %H:%M:%S CST")


def log_line(msg: str) -> None:
    os.makedirs(STATE_DIR, exist_ok=True)
    line = f"[{cst_str()}] {msg}"
    print(line, flush=True)
    with open(SIM46_LOG_FILE, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def _get_json(path: str, params: Optional[Dict] = None, timeout: int = 12):
    url = FAPI_BASE + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code in (418, 429):
            raise RateLimitError(f"Binance rate limit HTTP {e.code} on {path}") from e
        raise RuntimeError(f"HTTP {e.code} on {url}: {e.reason}") from e


def fetch_klines(symbol: str, interval: str, limit: int = 100, start_time_ms: Optional[int] = None) -> List[Dict]:
    params = {"symbol": symbol, "interval": interval, "limit": limit}
    if start_time_ms is not None:
        params["startTime"] = int(start_time_ms)
    rows = _get_json("/klines", params)
    return [
        {
            "open_time": int(r[0]),
            "open": float(r[1]),
            "high": float(r[2]),
            "low": float(r[3]),
            "close": float(r[4]),
            "volume": float(r[5]),
            "close_time": int(r[6]),
        }
        for r in rows
    ]


def fetch_klines_paginated(
    symbol: str,
    interval: str,
    start_time_ms: int,
    limit_per_page: int = 1000,
    max_pages: int = 12,
) -> List[Dict]:
    """Fetch klines forward in pages of up to 1000 bars so 1m exits never truncate past 16.6h."""
    by_open: Dict[int, Dict] = {}
    cur_start = int(start_time_ms)
    for _ in range(max_pages):
        batch = fetch_klines(symbol, interval, limit=limit_per_page, start_time_ms=cur_start)
        if not batch:
            break
        for bar in batch:
            by_open[bar["open_time"]] = bar
        if len(batch) < limit_per_page:
            break
        next_start = int(batch[-1]["open_time"]) + 1
        if next_start <= cur_start:
            break
        cur_start = next_start
    return [by_open[k] for k in sorted(by_open.keys())]


# ==============================================================================
# Pure Spec Logic Functions (independently unit-tested against Section 6)
# ==============================================================================

def get_symbol_tier(symbol: str) -> str:
    """Section 1.5: wild -> 'wild', BTC/ETH/SOL -> 'major', all others (incl. HYPEUSDT) -> 'mid'."""
    if symbol in WILD_SYMBOLS:
        return "wild"
    if symbol in MAJOR_COST_SYMBOLS:
        return "major"
    return "mid"


def get_rt_cost_pct(symbol: str) -> float:
    """Section 1.5 round-trip cost model for #4 cost gate only."""
    if symbol in MAJOR_COST_SYMBOLS:
        return 0.25
    if symbol in THIN_COST_SYMBOLS:
        return 1.25
    return 0.45


def determine_sim4_mode(s4: Dict) -> str:
    """Section 2.2 step 5: #4 keeps scanning in signal_only_* mode when halted/full/at daily cap."""
    if s4.get("halted_day"):
        return "signal_only_熔断"
    if len(s4.get("positions") or {}) >= 4:
        return "signal_only_满仓"
    if int(s4.get("entries_today", 0)) >= 20:
        return "signal_only_达日上限"
    return "normal"


def has_active_sim6_symbol(book: Dict, symbol: str) -> Optional[str]:
    """Section 3.2 duplicate check: skip if #6 already has pending order or open position on symbol."""
    for ord6 in book.get("pending_orders") or []:
        if ord6.get("symbol") == symbol:
            return "pending"
    for pos in (book.get("positions") or {}).values():
        if pos.get("symbol") == symbol:
            return "position"
    return None


def compute_and_validate_offset(sim4_side: str, signal_entry: float, limit_price: float) -> Tuple[float, bool]:
    """
    Checklist Item 1: Compute signed limit offset % = (limit / signal_entry - 1) * 100%.
    Valid iff within +/-0.01 percentage points of +1.0% (#4 LONG -> #6 SHORT) or -1.0% (#4 SHORT -> #6 LONG).
    """
    if signal_entry <= 0:
        return 0.0, False
    off_pct = round((limit_price / signal_entry - 1.0) * 100.0, 4)
    expected = 1.0 if sim4_side == "LONG" else -1.0
    return off_pct, abs(off_pct - expected) <= 0.01


def build_sim6_pending_order(
    sim4_side: str,
    sim4_entry: float,
    symbol: str,
    notional: float,
    risk: float,
    tier: str,
    placed_epoch: int,
    entry_ctx: Dict,
    signal_id: str = "",
    fill_model: str = "15m_touch",
    mode: str = "normal",
) -> Dict:
    """Section 3.2: #4 LONG @ P -> #6 SHORT @ P*1.01; #4 SHORT @ P -> #6 LONG @ P*0.99; valid 30m."""
    if sim4_side == "LONG":
        side = "SHORT"
        limit_px = round(sim4_entry * 1.01, 10)
    else:
        side = "LONG"
        limit_px = round(sim4_entry * 0.99, 10)
    expires_epoch = int(placed_epoch) + 1800
    offset_pct, offset_valid = compute_and_validate_offset(sim4_side, sim4_entry, limit_px)
    return {
        "signal_id": signal_id,
        "symbol": symbol,
        "side": side,
        "limit": limit_px,
        "signal_entry": sim4_entry,
        "offset_pct": offset_pct,
        "offset_valid": offset_valid,
        "notional": notional,
        "risk": risk,
        "tier": tier,
        "placed_at": cst_str(placed_epoch),
        "placed_epoch": int(placed_epoch),
        "expires_at": cst_str(expires_epoch),
        "expires_epoch": expires_epoch,
        "fill_model": fill_model,
        "mode": mode,
        "entry_ctx": entry_ctx,
    }


def compute_sim6_tp_sl(side: str, limit_price: float) -> Tuple[float, float]:
    """Section 3.4: LONG TP=+1.5%, SL=-2.0%; SHORT TP=-1.5%, SL=+2.0% (frozen)."""
    if side == "LONG":
        return round(limit_price * 1.015, 10), round(limit_price * 0.98, 10)
    return round(limit_price * 0.985, 10), round(limit_price * 1.02, 10)


def check_limit_fill_15m_muse(
    order: Dict,
    klines_15m: List[Dict],
    now_epoch: int,
) -> Tuple[str, Optional[int]]:
    """
    Section 3.3A (Muse primary parity book, v3.7-aligned-15m):
    - Skip 15m candles where candle_start + 900 <= placed_epoch.
    - Stop checking when candle_start > expires_epoch.
    - SHORT fills if high >= limit; LONG fills if low <= limit.
    - Records opened_at = candle_start of the touching 15m bar.
    """
    placed_ep = int(order["placed_epoch"])
    expires_ep = int(order["expires_epoch"])
    limit_px = float(order["limit"])
    side = order["side"]

    for bar in klines_15m:
        candle_start = int(bar["open_time"] // 1000)
        if candle_start + 900 <= placed_ep:
            continue
        if candle_start > expires_ep:
            break
        if side == "SHORT" and bar["high"] >= limit_px:
            return "FILLED", candle_start
        if side == "LONG" and bar["low"] <= limit_px:
            return "FILLED", candle_start

    if now_epoch > expires_ep:
        return "EXPIRED", None
    return "PENDING", None


def check_limit_fill_strict_1m(
    order: Dict,
    klines_1m: List[Dict],
    now_epoch: int,
) -> Tuple[str, Optional[int]]:
    """
    Section 3.3B & Acceptance Case 5 (strict audit book, v3.7-audit-1m):
    - ONLY inspect 1m bars with open_time >= placed_epoch * 1000 and <= expires_epoch * 1000.
    - Guarantees filled_at >= placed_at (strictly zero pre-signal lookahead).
    """
    placed_ms = int(order["placed_epoch"]) * 1000
    expires_ms = int(order["expires_epoch"]) * 1000
    limit_px = float(order["limit"])
    side = order["side"]

    for bar in klines_1m:
        if bar["open_time"] < placed_ms:
            continue
        if bar["open_time"] > expires_ms:
            break
        bar_open_ep = int(bar["open_time"] // 1000)
        if side == "SHORT" and bar["high"] >= limit_px:
            return "FILLED", bar_open_ep
        if side == "LONG" and bar["low"] <= limit_px:
            return "FILLED", bar_open_ep

    if now_epoch > int(order["expires_epoch"]):
        return "EXPIRED", None
    return "PENDING", None


def check_limit_fill(
    order: Dict,
    klines: List[Dict],
    now_epoch: int,
    strict_after_signal: bool = True,
) -> Tuple[str, Optional[int]]:
    """Backward-compatible wrapper dispatching to strict_1m or 15m_touch fill check."""
    if strict_after_signal:
        return check_limit_fill_strict_1m(order, klines, now_epoch)
    return check_limit_fill_15m_muse(order, klines, now_epoch)


def check_position_exit(pos: Dict, klines: List[Dict]) -> Optional[Dict]:
    """
    Sections 2.8, 3.3B & 3.5:
    - Works identically for 15m bars (sim4, sim6_15m) and 1m bars (sim6_1m).
    - Skips any bar with open_time <= opened_epoch * 1000 (strictly post-fill).
    - Same-bar dual touch of TP and SL -> SL wins (conservative).
    - Computes MFE%, MAE%, first_bar_pct, and first_adverse_1pct_min for review.
    """
    opened_ep = int(pos["opened_epoch"])
    opened_ms = opened_ep * 1000
    side = pos["side"]
    entry = float(pos["entry"])
    tp = float(pos["tp"])
    sl = float(pos["sl"])

    post_bars = [b for b in klines if b["open_time"] > opened_ms]
    if not post_bars:
        return None

    mfe_pct = 0.0
    mae_pct = 0.0
    first_15m_pct = (
        (post_bars[0]["close"] - post_bars[0]["open"]) / post_bars[0]["open"] * 100.0
        if post_bars[0]["open"] > 0
        else 0.0
    )
    first_adverse_1pct_min: Optional[int] = None

    for bar in post_bars:
        if side == "LONG":
            fav = (bar["high"] - entry) / entry * 100.0
            adv = (bar["low"] - entry) / entry * 100.0
            hit_sl = bar["low"] <= sl
            hit_tp = bar["high"] >= tp
        else:
            fav = (entry - bar["low"]) / entry * 100.0
            adv = (entry - bar["high"]) / entry * 100.0
            hit_sl = bar["high"] >= sl
            hit_tp = bar["low"] <= tp

        mfe_pct = max(mfe_pct, fav)
        mae_pct = min(mae_pct, adv)
        if first_adverse_1pct_min is None and adv <= -1.0:
            first_adverse_1pct_min = max(1, int((bar["open_time"] - opened_ms) // 60_000))

        if hit_sl or hit_tp:
            reason = "SL" if hit_sl else "TP"
            exit_px = sl if hit_sl else tp
            exit_epoch = max(opened_ep + 1, int(bar["close_time"] // 1000))
            hold_min = max(1, int((exit_epoch - opened_ep) // 60))
            exit_kline_open_ep = int(bar["open_time"] // 1000)
            return {
                "reason": reason,
                "exit_price": exit_px,
                "exit_epoch": exit_epoch,
                "exit_kline_open_epoch": exit_kline_open_ep,
                "exit_kline_open_time": cst_str(exit_kline_open_ep),
                "hold_min": hold_min,
                "mfe_pct": round(mfe_pct, 2),
                "mae_pct": round(mae_pct, 2),
                "first_15m_pct": round(first_15m_pct, 2),
                "first_adverse_1pct_min": first_adverse_1pct_min,
            }
    return None


def calc_close_pnl_full(
    side: str,
    entry: float,
    exit_price: float,
    notional: float,
    fee_in: Optional[float] = None,
) -> Dict[str, float]:
    """
    Section 4.2 & Acceptance Case 2 exact dual-fee accounting:
    - $250 notional, 0.05%/side: fee_in=0.125, fee_out=0.125.
    - TP +1.5%: gross=+3.75, pnl_after_exit_fee=+3.62/+3.63, net_pnl_after_all_fees=+3.50.
    - SL -2.0%: gross=-5.00, pnl_after_exit_fee=-5.12/-5.13, net_pnl_after_all_fees=-5.25.
    """
    if side == "LONG":
        gross_raw = (exit_price - entry) / entry * notional
    else:
        gross_raw = (entry - exit_price) / entry * notional
    fee_in_raw = notional * FEE_RATE_PER_SIDE if fee_in is None else float(fee_in)
    fee_out_raw = notional * FEE_RATE_PER_SIDE
    return {
        "gross_pnl": round(gross_raw, 4),
        "fee_in": round(fee_in_raw, 4),
        "fee_out": round(fee_out_raw, 4),
        "pnl_after_exit_fee": round(gross_raw - fee_out_raw, 2),
        "net_pnl_after_all_fees": round(gross_raw - fee_in_raw - fee_out_raw, 4),
        "_gross_raw": gross_raw,
        "_fee_out_raw": fee_out_raw,
    }


def calc_close_pnl(side: str, entry: float, exit_price: float, notional: float) -> Tuple[float, float, float]:
    """Backward-compatible wrapper returning (gross_raw, fee_out_raw, pnl_after_exit_fee)."""
    res = calc_close_pnl_full(side, entry, exit_price, notional)
    return res["_gross_raw"], res["_fee_out_raw"], res["pnl_after_exit_fee"]


def pearson_corr(xs: List[float], ys: List[float]) -> Optional[float]:
    n = min(len(xs), len(ys))
    if n < 20:
        return None
    xs, ys = xs[-n:], ys[-n:]
    mx = sum(xs) / n
    my = sum(ys) / n
    vx = sum((x - mx) ** 2 for x in xs)
    vy = sum((y - my) ** 2 for y in ys)
    if vx <= 0 or vy <= 0:
        return None
    cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    return cov / math.sqrt(vx * vy)


def calc_1h_atr_pct(closed_1h: List[Dict], period: int = 14) -> Optional[float]:
    """Section 2.6: Mean of last 14 closed 1h True Ranges divided by last closed close (%)."""
    if len(closed_1h) < period + 1:
        return None
    trs = []
    for i in range(len(closed_1h) - period, len(closed_1h)):
        h = closed_1h[i]["high"]
        l = closed_1h[i]["low"]
        pc = closed_1h[i - 1]["close"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    last_c = closed_1h[-1]["close"]
    if last_c <= 0:
        return None
    return (sum(trs) / period) / last_c * 100.0


# ==============================================================================
# State Management & Signal Dispatch
# ==============================================================================

def _new_book(
    initial_cash: float = 1400.0,
    with_pending: bool = False,
    fill_model: str = "",
    ledger_version: str = "",
) -> Dict:
    today = cst_now().strftime("%Y-%m-%d")
    book = {
        "ledger_version": ledger_version,
        "fill_model": fill_model,
        "initial_equity": initial_cash,
        "cash": initial_cash,
        "day": today,
        "day_start_equity": initial_cash,
        "day_realized": 0.0,
        "entries_today": 0,
        "halted_day": False,
        "positions": {},
        "cooldowns": {},
        "equity_curve": [],
        "stats": {
            "orders_placed": 0,
            "orders_filled": 0,
            "orders_expired": 0,
            "orders_skipped_dup": 0,
            "closed_trades": 0,
            "wins": 0,
            "losses": 0,
            "net_pnl": 0.0,  # dual-fee net_pnl_after_all_fees sum
            "pnl_after_exit_fee": 0.0,
            "gross_win": 0.0,
            "gross_loss": 0.0,
        },
    }
    if with_pending:
        book["pending_orders"] = []
    return book


def _empty_book_ledger_entry(fill_model: str) -> Dict:
    return {
        "fill_model": fill_model,
        "fill_status": "pending",
        "skip_reason": "",
        "filled_at": "",
        "filled_epoch": None,
        "fill_kline_open_time": "",
        "detected_fill_time": "",
        "fill_minus_signal_min": None,
        "expired_at": "",
        "entry_price": None,
        "tp": None,
        "sl": None,
        "exit_at": "",
        "exit_epoch": None,
        "exit_kline_open_time": "",
        "exit_price": None,
        "exit_reason": "",
        "is_closed": False,
        "fee_in": None,
        "fee_out": None,
        "gross_pnl": None,
        "pnl_after_exit_fee": None,
        "net_pnl_after_all_fees": None,
        "hold_min": None,
        "mfe_pct": None,
        "mae_pct": None,
    }


def init_state() -> Dict:
    started = cst_str()
    return {
        "ledger_version": LEDGER_VERSION,
        "book_versions": {
            "sim6_15m": BOOK_VERSION_15M,
            "sim6_1m": BOOK_VERSION_1M,
        },
        "v37_started_at": started,
        "spec_version": "v3.7 Aligned Dual-Book Spec (#4/#6 Parity + 1m Audit)",
        "eval_target_trades": EVAL_TARGET_TRADES,
        "created_at": started,
        "last_updated": started,
        "last_updated_epoch": int(time.time()),
        "cycles": 0,
        "last_digest_day": None,
        "btc_ctx": {},
        "sim4_mode": "normal",
        "pool_size": 0,
        "pool_top10": [],
        "pool_snapshot": [],
        "pool_snapshot_meta": [],
        "pool_snapshot_time": "",
        "sim4": _new_book(1400.0, with_pending=False, fill_model="15m_exit", ledger_version="v3.7-sim4"),
        "sim6_15m": _new_book(1400.0, with_pending=True, fill_model="15m_touch", ledger_version=BOOK_VERSION_15M),
        "sim6_1m": _new_book(1400.0, with_pending=True, fill_model="strict_1m", ledger_version=BOOK_VERSION_1M),
        "recent_events": [],
        "recent_reviews": [],
        "signal_ledger": [],
        "param_changelog": [
            {
                "at": started,
                "version": LEDGER_VERSION,
                "summary": "升级至 v3.7 双账本对齐版（核心 #6 参数冻结不变）",
                "details": [
                    "旧 v3.6 账本完整归档至 state/sim46_legacy_v36.json 与 state/sim46_trades_legacy_v36.jsonl（未删改历史或隔离前视单）",
                    "#4 熔断/满仓/达日上限时继续按动态前 40 成交额降序扫描并输出 signal_only_* 信号给 #6（触发 1h 冷却）",
                    "#6 取消任何独立扫描，仅镜像 #4 信号，新增同 symbol pending/持仓 skipped_duplicate 去重记录",
                    "拆分为并列双账本：v3.7-aligned-15m（Muse 15m 触价主账本）与 v3.7-audit-1m（严格信号后 1m 成交+1m 分页出场审计账本）",
                    "统一改用扣双边费后 net_pnl_after_all_fees 统计净盈亏/期望/PF；评判线调整为 100 笔限价成交平仓",
                    "冻结参数未改：1% 限价偏移、30m 有效、TP +1.5% / SL -2.0%、风险 $5/$2.5（名义 $250/$125）、单边费率 0.05%",
                ],
            }
        ],
    }


def load_state() -> Dict:
    os.makedirs(STATE_DIR, exist_ok=True)
    if os.path.exists(SIM46_STATE_FILE):
        with open(SIM46_STATE_FILE, "r", encoding="utf-8") as f:
            st = json.load(f)
        if st.get("ledger_version") == LEDGER_VERSION and "sim6_15m" in st and "sim6_1m" in st:
            st.setdefault("signal_ledger", [])
            st.setdefault("param_changelog", [])
            st.setdefault("pool_snapshot", [])
            st.setdefault("pool_snapshot_meta", [])
            return st
        # Preserve legacy state if accidentally loaded without --reset
        if not os.path.exists(SIM46_LEGACY_V36_STATE):
            with open(SIM46_LEGACY_V36_STATE, "w", encoding="utf-8") as lf:
                json.dump(st, lf, indent=2, ensure_ascii=False)
        log_line("[MIGRATE] Legacy pre-v3.7 sim46_state.json detected; archived & initializing clean v3.7 state.")
    st = init_state()
    save_state(st)
    return st


def save_state(state: Dict) -> None:
    os.makedirs(STATE_DIR, exist_ok=True)
    state["last_updated"] = cst_str()
    state["last_updated_epoch"] = int(time.time())
    tmp = SIM46_STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)
    os.replace(tmp, SIM46_STATE_FILE)


def mark_to_market_equity(book: Dict) -> float:
    upnl = 0.0
    for p in (book.get("positions") or {}).values():
        lp = float(p.get("last_price", p["entry"]))
        ent = float(p["entry"])
        notional = float(p["notional"])
        if ent > 0:
            upnl += ((lp - ent) / ent if p["side"] == "LONG" else (ent - lp) / ent) * notional
    return float(book.get("cash", 1400.0)) + upnl


def rollover_day_if_needed(book: Dict, today_cst: str) -> None:
    if book.get("day") != today_cst:
        eq = mark_to_market_equity(book)
        book["day"] = today_cst
        book["day_start_equity"] = round(eq, 4)
        book["day_realized"] = 0.0
        book["entries_today"] = 0
        book["halted_day"] = False


def append_trade_jsonl(record: Dict, path: str = SIM46_TRADES_V37_JSONL) -> None:
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def load_v37_trades(book_filter: Optional[str] = None, path: str = SIM46_TRADES_V37_JSONL) -> List[Dict]:
    if not os.path.exists(path):
        return []
    out = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except Exception:
                continue
            if book_filter and rec.get("book") != book_filter:
                continue
            out.append(rec)
    return out


def dispatch_signal_to_sim6_books(
    state: Dict,
    sig: Dict,
    mode: str,
    now_epoch: int,
) -> Tuple[Dict, List[Tuple[str, str]]]:
    """
    Reusable pure-state dispatcher for Section 2.2 (signal_only_*) & Section 3.2 (duplicate skip).
    Accepts #4 signal dict and updates sim4 (only in normal mode), both #6 books, and signal_ledger.
    """
    sym = sig["symbol"]
    sig_side = sig["side"]
    entry_px = float(sig["entry_px"])
    tier = sig["tier"]
    notional = 125.0 if tier == "wild" else 250.0
    risk = 2.5 if tier == "wild" else 5.0
    entry_ctx = sig["entry_ctx"]
    signal_id = sig.get("signal_id") or f"{sym}_{now_epoch}"
    sig_ts_str = cst_str(now_epoch)
    expires_ep = int(now_epoch) + 1800
    events: List[Tuple[str, str]] = []

    s4 = state["sim4"]
    sim4_opened = False
    if mode == "normal":
        sl4 = entry_px * (0.98 if sig_side == "LONG" else 1.02)
        tp4 = entry_px * (1.04 if sig_side == "LONG" else 0.96)
        fee_in4 = notional * FEE_RATE_PER_SIDE
        s4["cash"] -= fee_in4
        s4["entries_today"] = int(s4.get("entries_today", 0)) + 1
        s4["positions"][sym] = {
            "signal_id": signal_id,
            "symbol": sym,
            "side": sig_side,
            "entry": entry_px,
            "last_price": entry_px,
            "price_updated_at": sig_ts_str,
            "notional": notional,
            "sl": sl4,
            "tp": tp4,
            "risk": risk,
            "tier": tier,
            "is_extra": bool(sig.get("is_extra")),
            "is_wild": bool(sig.get("is_wild")),
            "fee_in": round(fee_in4, 4),
            "opened_at": sig_ts_str,
            "opened_epoch": int(now_epoch),
            "mode": mode,
            "entry_ctx": entry_ctx,
        }
        sim4_opened = True
    else:
        # Section 2.2 step 9: signal_only_* does NOT open #4, deduct fee, or bump entries_today,
        # but MUST put symbol on 1h cooldown.
        s4.setdefault("cooldowns", {})[sym] = int(now_epoch) + 3600

    sim6_side = "SHORT" if sig_side == "LONG" else "LONG"
    sim6_limit = round(entry_px * (1.01 if sig_side == "LONG" else 0.99), 10)
    offset_pct, offset_valid = compute_and_validate_offset(sig_side, entry_px, sim6_limit)

    ledger_row = {
        "signal_id": signal_id,
        "signal_time": sig_ts_str,
        "signal_epoch": int(now_epoch),
        "symbol": sym,
        "universe_rank": sig.get("universe_rank") or entry_ctx.get("universe_rank"),
        "sim4_side": sig_side,
        "sim4_entry": entry_px,
        "sim4_opened": sim4_opened,
        "sim6_side": sim6_side,
        "sim6_limit": sim6_limit,
        "offset_pct": offset_pct,
        "offset_valid": offset_valid,
        "placed_at": sig_ts_str,
        "expires_at": cst_str(expires_ep),
        "expires_epoch": expires_ep,
        "notional": notional,
        "risk": risk,
        "tier": tier,
        "is_extra": bool(sig.get("is_extra")),
        "is_wild": bool(sig.get("is_wild")),
        "chg_1h_pct": entry_ctx.get("chg_1h_pct"),
        "chg_15m_pct": entry_ctx.get("chg_15m_pct"),
        "kline_1h_open_time": entry_ctx.get("kline_1h_open_time", ""),
        "kline_15m_open_time": entry_ctx.get("kline_15m_open_time", ""),
        "btc_4h_pct": entry_ctx.get("btc_4h_pct"),
        "btc_trend": entry_ctx.get("btc_trend"),
        "corr_48h": entry_ctx.get("corr_48h"),
        "corr_note": entry_ctx.get("corr_note", ""),
        "cost_ratio": entry_ctx.get("cost_ratio"),
        "atr_pct": entry_ctx.get("atr_pct"),
        "cost_pct": entry_ctx.get("cost_pct"),
        "mode": mode,
        "entry_ctx": entry_ctx,
        "book_15m": _empty_book_ledger_entry("15m_touch"),
        "book_1m": _empty_book_ledger_entry("strict_1m"),
    }

    dispatch_summary = []
    for book_key, fill_model, ledger_sub_key in (
        ("sim6_15m", "15m_touch", "book_15m"),
        ("sim6_1m", "strict_1m", "book_1m"),
    ):
        book = state[book_key]
        tag = "15m主" if book_key == "sim6_15m" else "1m审"
        dup = has_active_sim6_symbol(book, sym)
        if dup:
            reason = f"#6已有同币{'挂单' if dup == 'pending' else '持仓'}"
            book["stats"]["orders_skipped_dup"] = int(book["stats"].get("orders_skipped_dup", 0)) + 1
            ledger_row[ledger_sub_key]["fill_status"] = "skipped_duplicate"
            ledger_row[ledger_sub_key]["skip_reason"] = reason
            dispatch_summary.append(f"{tag}:去重跳过({dup})")
        else:
            pend = build_sim6_pending_order(
                sig_side, entry_px, sym, notional, risk, tier, int(now_epoch), entry_ctx,
                signal_id=signal_id, fill_model=fill_model, mode=mode,
            )
            pend["last_price"] = entry_px
            book.setdefault("pending_orders", []).append(pend)
            book["stats"]["orders_placed"] = int(book["stats"].get("orders_placed", 0)) + 1
            ledger_row[ledger_sub_key]["fill_status"] = "pending"
            dispatch_summary.append(f"{tag}:挂{sim6_side}@{sim6_limit:.4f}")

    state["signal_ledger"] = (state.get("signal_ledger", []) + [ledger_row])[-500:]
    mode_tag = "开仓" if mode == "normal" else f"仅信号({mode})"
    events.append((
        sig_ts_str[:16],
        f"#4 {mode_tag} {sym} {sig_side}@{entry_px:.4f} -> #6 [{', '.join(dispatch_summary)}] (30m有效)",
    ))
    return ledger_row, events


def compute_dual_book_divergence(signal_ledger: List[Dict]) -> Dict:
    """
    Checklist Item 6: Explicitly audit differences between v3.7-aligned-15m and v3.7-audit-1m
    operating on the exact same #4 signal_id stream.
    """
    filled_15m_not_1m = []
    filled_1m_not_15m = []
    both_filled_diff_exit = []
    divergent_rows = []
    net_15m = 0.0
    net_1m = 0.0

    for row in signal_ledger or []:
        b15 = row.get("book_15m") or {}
        b1 = row.get("book_1m") or {}
        st15 = b15.get("fill_status", "pending")
        st1 = b1.get("fill_status", "pending")
        sid = row.get("signal_id", "")
        sym = row.get("symbol", "")
        if b15.get("is_closed") and b15.get("net_pnl_after_all_fees") is not None:
            net_15m += float(b15["net_pnl_after_all_fees"])
        if b1.get("is_closed") and b1.get("net_pnl_after_all_fees") is not None:
            net_1m += float(b1["net_pnl_after_all_fees"])

        reason = None
        if st15 == "filled" and st1 != "filled":
            filled_15m_not_1m.append(sid)
            reason = f"15m成交但1m为{st1}"
        elif st1 == "filled" and st15 != "filled":
            filled_1m_not_15m.append(sid)
            reason = f"1m成交但15m为{st15}"
        elif st15 == "filled" and st1 == "filled" and b15.get("is_closed") and b1.get("is_closed"):
            if b15.get("exit_reason") != b1.get("exit_reason"):
                both_filled_diff_exit.append(sid)
                reason = f"双成但出场不同(15m:{b15.get('exit_reason')} vs 1m:{b1.get('exit_reason')})"

        if reason:
            divergent_rows.append({
                "signal_id": sid,
                "signal_time": row.get("signal_time", ""),
                "symbol": sym,
                "reason": reason,
                "st_15m": st15,
                "st_1m": st1,
                "pnl_15m": b15.get("net_pnl_after_all_fees"),
                "pnl_1m": b1.get("net_pnl_after_all_fees"),
            })

    return {
        "filled_15m_not_1m_count": len(filled_15m_not_1m),
        "filled_1m_not_15m_count": len(filled_1m_not_15m),
        "both_filled_diff_exit_count": len(both_filled_diff_exit),
        "total_divergent_count": len(divergent_rows),
        "net_pnl_15m": round(net_15m, 2),
        "net_pnl_1m": round(net_1m, 2),
        "net_pnl_diff_15m_minus_1m": round(net_15m - net_1m, 2),
        "divergent_rows": divergent_rows[:50],
    }


def compute_sim6_book_metrics(
    book_state: Dict,
    trades: List[Dict],
    book_key: str,
    fill_model: str,
    ledger_version: str,
    data_updated_epoch: Optional[int] = None,
) -> Dict:
    """
    Section 4.2 + Checklist Items 1, 2, 4 exact dual-fee metrics for ONE isolated #6 book.
    Excludes any invalid_offset trade from clean sample and exposes full cash reconciliation.
    """
    all_book_trades = [t for t in trades if t.get("book") == book_key and t.get("limit_fill") is True]
    invalid_offset_trades = [t for t in all_book_trades if t.get("offset_valid") is False or t.get("fill_status") == "invalid_offset"]
    book_trades = [t for t in all_book_trades if t.get("offset_valid") is not False and t.get("fill_status") != "invalid_offset"]
    n = len(book_trades)

    def _dual_pnl(t: Dict) -> float:
        if t.get("net_pnl_after_all_fees") is not None:
            return float(t["net_pnl_after_all_fees"])
        fee_in = float(t.get("fee_in") or 0.0)
        if t.get("pnl_after_exit_fee") is not None:
            return float(t["pnl_after_exit_fee"]) - fee_in
        return float(t.get("pnl") or 0.0) - fee_in

    pnls = [_dual_pnl(t) for t in book_trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    net_pnl = round(sum(pnls), 2)
    pnl_exit_fee_sum = round(
        sum(float(t.get("pnl_after_exit_fee", t.get("pnl", 0.0))) for t in book_trades), 2
    )
    gross_pnl_closed = round(sum(float(t.get("gross_pnl") or 0.0) for t in all_book_trades), 4)
    fee_in_closed = round(sum(float(t.get("fee_in") or 0.0) for t in all_book_trades), 4)
    fee_out_closed = round(sum(float(t.get("fee_out") or 0.0) for t in all_book_trades), 4)
    funding_closed = 0.0
    gross_w = sum(wins)
    gross_l = abs(sum(losses))
    avg_w = gross_w / len(wins) if wins else 0.0
    avg_l = gross_l / len(losses) if losses else 0.0
    rr = round(avg_w / avg_l, 2) if avg_l > 0 else 0.0
    pf = round(gross_w / gross_l, 2) if gross_l > 0 else (99.0 if gross_w > 0 else 0.0)
    exp_u = round(net_pnl / n, 2) if n > 0 else 0.0
    wr = round(len(wins) / n * 100.0, 1) if n > 0 else 0.0

    # Realized cumulative max drawdown (dual-fee)
    init_eq = float(book_state.get("initial_equity", 1400.0))
    eq_walk = init_eq
    peak = init_eq
    max_dd_u = 0.0
    max_dd_pct = 0.0
    for p in pnls:
        eq_walk += p
        if eq_walk > peak:
            peak = eq_walk
        dd_u = eq_walk - peak
        dd_pct = (dd_u / peak * 100.0) if peak > 0 else 0.0
        if dd_u < max_dd_u:
            max_dd_u = dd_u
        if dd_pct < max_dd_pct:
            max_dd_pct = dd_pct

    # Rough 95% CI for expectancy when n >= 2
    ci95_low = None
    ci95_high = None
    if n >= 2:
        mean = sum(pnls) / n
        var = sum((x - mean) ** 2 for x in pnls) / (n - 1)
        half = 1.96 * math.sqrt(var) / math.sqrt(n)
        ci95_low = round(mean - half, 2)
        ci95_high = round(mean + half, 2)

    st = book_state.get("stats") or {}
    placed = int(st.get("orders_placed", 0))
    filled = int(st.get("orders_filled", 0))
    expired = int(st.get("orders_expired", 0))
    skipped_dup = int(st.get("orders_skipped_dup", 0))
    fill_rate = round(filled / placed * 100.0, 1) if placed > 0 else 0.0
    expired_rate = round(expired / placed * 100.0, 1) if placed > 0 else 0.0

    pends = book_state.get("pending_orders") or []
    ref_ep = int(data_updated_epoch) if data_updated_epoch else int(time.time())
    stale_pending_count = sum(1 for o in pends if int(o.get("expires_epoch") or 0) <= ref_ep)

    cash = float(book_state.get("cash", init_eq))
    mtm_eq = round(mark_to_market_equity(book_state), 2)
    open_upnl = round(mtm_eq - cash, 2)
    fee_in_open = round(sum(float(p.get("fee_in") or 0.0) for p in (book_state.get("positions") or {}).values()), 4)
    total_fee_in = round(fee_in_closed + fee_in_open, 4)
    # Exact 7-item cash equation: init_eq + gross_pnl_closed - fee_in_closed - fee_out_closed - fee_in_open + open_upnl - funding == mtm_eq
    all_net_closed = sum(_dual_pnl(t) for t in all_book_trades)
    reconcile_diff = round((init_eq + all_net_closed - fee_in_open + open_upnl - funding_closed) - mtm_eq, 2)

    # Lookahead / time-order audit
    pre_signal_15m_bars = 0
    exit_before_fill_violations = 0
    lookahead_violations = 0
    for t in book_trades:
        sig_ep = t.get("signal_epoch")
        fil_ep = t.get("filled_epoch")
        ext_ep = t.get("exit_epoch")
        if sig_ep is not None and fil_ep is not None and int(fil_ep) < int(sig_ep):
            if fill_model == "15m_touch":
                pre_signal_15m_bars += 1
            else:
                lookahead_violations += 1
        if fil_ep is not None and ext_ep is not None and int(ext_ep) <= int(fil_ep):
            exit_before_fill_violations += 1
            lookahead_violations += 1
    for p in (book_state.get("positions") or {}).values():
        sig_ep = p.get("signal_epoch")
        fil_ep = p.get("opened_epoch")
        if sig_ep is not None and fil_ep is not None and int(fil_ep) < int(sig_ep):
            if fill_model == "15m_touch":
                pre_signal_15m_bars += 1
            else:
                lookahead_violations += 1

    return {
        "book_key": book_key,
        "ledger_version": ledger_version,
        "fill_model": fill_model,
        "orders_placed": placed,
        "orders_filled": filled,
        "orders_expired": expired,
        "orders_skipped_dup": skipped_dup,
        "invalid_offset_count": len(invalid_offset_trades),
        "stale_pending_count": stale_pending_count,
        "fill_rate_pct": fill_rate,
        "expired_rate_pct": expired_rate,
        "pending_now": len(pends),
        "open_now": len(book_state.get("positions") or {}),
        "closed_sample": n,
        "closed_progress_pct": round(min(100.0, n / EVAL_TARGET_TRADES * 100.0), 1),
        "target_trades": EVAL_TARGET_TRADES,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": wr,
        "breakeven_wr_pct": 58.6,
        "net_pnl": net_pnl,  # dual-fee net_pnl_after_all_fees
        "net_pnl_exact": round(sum(pnls), 4),
        "gross_pnl_closed": gross_pnl_closed,
        "pnl_after_exit_fee": pnl_exit_fee_sum,
        "expectancy_u": exp_u,
        "ci95_low": ci95_low,
        "ci95_high": ci95_high,
        "rr_ratio": rr,
        "profit_factor": pf,
        "max_drawdown_u": round(max_dd_u, 2),
        "max_drawdown_pct": round(max_dd_pct, 2),
        "init_eq": init_eq,
        "cash": round(cash, 2),
        "open_upnl": open_upnl,
        "mtm_eq": mtm_eq,
        "fee_in_closed": fee_in_closed,
        "fee_out_closed": fee_out_closed,
        "funding_closed": funding_closed,
        "fee_in_open": fee_in_open,
        "total_fee_in": total_fee_in,
        "reconcile_diff": reconcile_diff,
        "pre_signal_15m_bars": pre_signal_15m_bars,
        "exit_before_fill_violations": exit_before_fill_violations,
        "lookahead_violations": lookahead_violations,
    }


def build_chinese_review(
    book_label: str,
    pos: Dict,
    exit_info: Dict,
    pnl_info: Dict[str, float],
    btc_exit_ctx: Dict,
) -> str:
    ctx = pos.get("entry_ctx") or {}
    side_cn = "做多" if pos["side"] == "LONG" else "做空"
    tier_map = {"wild": "妖币档", "major": "主流档", "mid": "中盘档"}
    tier_cn = tier_map.get(pos.get("tier", "mid"), "中盘档")
    corr = ctx.get("corr_48h")
    corr_s = f"{corr:.2f}" if isinstance(corr, (int, float)) else "未知"
    tr_map = {"UP": "上升", "DOWN": "下降", "NONE": "无趋势"}
    btc_tr_in = tr_map.get(ctx.get("btc_trend", "NONE"), "无趋势")
    btc_tr_out = tr_map.get(btc_exit_ctx.get("trend", "NONE"), "无趋势")

    btc_in_px = float(ctx.get("btc_price") or 0.0)
    btc_out_px = float(btc_exit_ctx.get("price") or 0.0)
    btc_hold_chg = ((btc_out_px - btc_in_px) / btc_in_px * 100.0) if btc_in_px > 0 and btc_out_px > 0 else 0.0

    fbar = exit_info["first_15m_pct"]
    same_bar = (fbar >= 0 and pos["side"] == "LONG") or (fbar <= 0 and pos["side"] == "SHORT")
    fbar_dir = "延续" if same_bar else "反转"
    adv1 = (
        f"开仓 {exit_info['first_adverse_1pct_min']} 分钟后首次反向超 1%"
        if exit_info["first_adverse_1pct_min"]
        else "全程未反向超 1%"
    )
    is_sim6 = book_label != "sim4"
    if exit_info["reason"] == "TP":
        cause = "动量衰减反转吃满止盈" if is_sim6 else "动量延续顺畅止盈"
    else:
        cause = "动量延续打穿止损" if (is_sim6 and not same_bar) else "震荡反向磨破止损"

    tag_map = {
        "sim4": "#4信号源",
        "sim6_15m": "#6·15m主账本",
        "sim6_1m": "#6·1m审计账本",
    }
    tag = tag_map.get(book_label, book_label)
    bar_label = "第一根 1m" if book_label == "sim6_1m" else "第一根 15m"
    net_all = pnl_info["net_pnl_after_all_fees"]
    return (
        f"[{tag}] 进场：{pos['symbol']}{side_cn} @ {pos['entry']:.4f}（{tier_cn}，风险 ${pos['risk']:.1f}，模式 {pos.get('mode','normal')}），"
        f"信号 1h {ctx.get('chg_1h_pct', 0.0):+.2f}%、15m {ctx.get('chg_15m_pct', 0.0):+.2f}%；"
        f"BTC 4h {ctx.get('btc_4h_pct', 0.0):+.2f}%趋势{btc_tr_in}，48h 相关 {corr_s}；"
        f"成本门 ATR {ctx.get('atr_pct', 0.0):.2f}% / 成本 {ctx.get('cost_pct', 0.0):.2f}%，比率 {ctx.get('cost_ratio', 0.0):.2f}。\n"
        f"持仓 {exit_info['hold_min']} 分钟：成交后{bar_label}{fbar_dir}（{fbar:+.2f}%），"
        f"最大有利 +{exit_info['mfe_pct']:.2f}%、最大不利 {exit_info['mae_pct']:.2f}%，{adv1}；"
        f"BTC 持仓期间 {btc_hold_chg:+.2f}%，出场时趋势{btc_tr_out}。\n"
        f"结论：{'止盈' if exit_info['reason']=='TP' else '止损'}（毛利 ${pnl_info['gross_pnl']:+.2f}，双边费 ${pnl_info['fee_in']+pnl_info['fee_out']:.3f}，扣双费净盈亏 ${net_all:+.2f}）。{cause}。"
    )


def write_sim6_report_md(state: Dict) -> None:
    trades = load_v37_trades()
    m15 = compute_sim6_book_metrics(state["sim6_15m"], trades, "sim6_15m", "15m_touch", BOOK_VERSION_15M)
    m1 = compute_sim6_book_metrics(state["sim6_1m"], trades, "sim6_1m", "strict_1m", BOOK_VERSION_1M)
    eq4 = mark_to_market_equity(state["sim4"])
    bctx = state.get("btc_ctx") or {}
    lines = [
        f"# ⚡ Muse #4 / #6 双账本对齐报告（`{state.get('ledger_version', LEDGER_VERSION)}`）",
        "",
        f"> **最后更新**：`{state['last_updated']}` ｜ **v3.7 启用时间**：`{state.get('v37_started_at', '-')}` ｜ **轮次**：`#{state['cycles']}` ｜ **评判线**：每本账本 **{EVAL_TARGET_TRADES} 笔限价成交平仓**",
        "",
        "## 1. 双账本并列对照（绝不混算，统一扣双边手续费）",
        "",
        "| 账本口径 | 挂/成/过/去重 | 成交率 | 已平/100 (胜/负) | 胜率 (平衡58.6%) | 扣双费净盈亏 | 期望/笔 | PF | 最大回撤 | 账户净值 |",
        "| :--- | :---: | :---: | :---: | :---: | ---: | ---: | :---: | :---: | ---: |",
        f"| `{BOOK_VERSION_15M}` (15m触价主账本) | {m15['orders_placed']}/{m15['orders_filled']}/{m15['orders_expired']}/{m15['orders_skipped_dup']} | {m15['fill_rate_pct']}% | {m15['closed_sample']}/100 ({m15['wins']}W/{m15['losses']}L) | **{m15['win_rate_pct']}%** | **${m15['net_pnl']:+.2f}** | ${m15['expectancy_u']:+.2f} | {m15['profit_factor']} | {m15['max_drawdown_pct']:.2f}% | ${m15['mtm_eq']:.2f} |",
        f"| `{BOOK_VERSION_1M}` (严格1m审计账本) | {m1['orders_placed']}/{m1['orders_filled']}/{m1['orders_expired']}/{m1['orders_skipped_dup']} | {m1['fill_rate_pct']}% | {m1['closed_sample']}/100 ({m1['wins']}W/{m1['losses']}L) | **{m1['win_rate_pct']}%** | **${m1['net_pnl']:+.2f}** | ${m1['expectancy_u']:+.2f} | {m1['profit_factor']} | {m1['max_drawdown_pct']:.2f}% | ${m1['mtm_eq']:.2f} |",
        "",
        "## 2. #4 信号源 & 动态币池",
        "",
        f"- **#4 权益**：**${eq4:.2f}** ｜ 当前模式：`{state.get('sim4_mode', 'normal')}` ｜ 持仓：`{len(state['sim4']['positions'])}`/4 ｜ 今日开仓：`{state['sim4']['entries_today']}`/20 ｜ 熔断：`{state['sim4']['halted_day']}`",
        f"- **BTC 4h 趋势门**：`{bctx.get('trend', '-')}`（4h `{bctx.get('chg_4h', 0.0):+.2f}%`，现价 `{bctx.get('price', 0.0):.2f}`）",
        f"- **动态币池快照**（`{state.get('pool_size', 0)}` 标的，成交额降序前 10）：`{', '.join(state.get('pool_top10', []))}`",
        "",
        "## 3. 旧版账本归档",
        "- v3.6 历史样本已只读归档至 `state/sim46_legacy_v36.json` 与 `state/sim46_trades_legacy_v36.jsonl`（未删除或改写历史/前视单）。",
    ]
    if state.get("recent_reviews"):
        lines.append("\n## 4. 最近平仓复盘（最新 5 条）\n")
        for r in reversed(state["recent_reviews"][-5:]):
            lines.append("```text\n" + r + "\n```")
    with open(SIM46_REPORT_MD, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


# ==============================================================================
# Live Cycle Execution
# ==============================================================================

def _send_tg_safe(title: str, body: str, html_body: Optional[str] = None) -> None:
    try:
        from paper_trader import send_notification
        send_notification(title, body, html_body=html_body)
    except Exception as exc:
        log_line(f"[WARN] TG notify skipped: {exc}")


def rebuild_universe() -> Tuple[List[Dict], Dict[str, Dict]]:
    """Section 1.1 - 1.4 exact dynamic universe rebuild."""
    ex_info = _get_json("/exchangeInfo")
    tickers = _get_json("/ticker/24hr")
    ticker_map = {t["symbol"]: t for t in tickers if "symbol" in t}

    pool = []
    for s in ex_info.get("symbols", []):
        sym = s.get("symbol", "")
        if not sym.endswith("USDT") or s.get("status") != "TRADING" or sym in BLACKLIST:
            continue
        u_type = s.get("underlyingType", "")
        c_type = s.get("contractType", "")
        is_extra = (sym in EXTRA_EXEMPT_NAMES) or (u_type == "HK_EQUITY")

        if is_extra:
            if c_type not in ("PERPETUAL", "TRADIFI_PERPETUAL"):
                continue
        else:
            if c_type != "PERPETUAL" or u_type != "COIN":
                continue

        tk = ticker_map.get(sym)
        if not tk:
            continue
        try:
            qvol = float(tk.get("quoteVolume", 0.0))
            hi = float(tk.get("highPrice", 0.0))
            lo = float(tk.get("lowPrice", 0.0))
            op = float(tk.get("openPrice", 0.0))
            lp = float(tk.get("lastPrice", 0.0))
        except (TypeError, ValueError):
            continue
        if qvol < 30_000_000.0 or op <= 0 or lp <= 0:
            continue
        if (hi - lo) / op > 0.30:
            continue

        pool.append({
            "symbol": sym,
            "quote_volume": qvol,
            "last_price": lp,
            "is_extra": is_extra,
            "is_wild": sym in WILD_SYMBOLS,
            "tier": get_symbol_tier(sym),
            "underlying_type": u_type,
            "contract_type": c_type,
        })

    pool.sort(key=lambda x: x["quote_volume"], reverse=True)
    return pool[:40], ticker_map


def run_cycle(state: Dict, notify_now: bool = False) -> Dict:
    if os.path.exists(KILL_FILE):
        log_line("KILL file detected -> skipping Muse #4/#6 v3.7 cycle.")
        return state
    stop_new = os.path.exists(STOP_FILE)

    now_dt = cst_now()
    today_cst = now_dt.strftime("%Y-%m-%d")
    now_epoch = int(time.time())
    now_ms = now_epoch * 1000
    state["cycles"] = int(state.get("cycles", 0)) + 1

    # Section 2.2 Step 1: Rebuild dynamic universe & fetch ticker snapshot first
    try:
        pool, ticker_map = rebuild_universe()
        btc_1h_all = fetch_klines("BTCUSDT", "1h", limit=55)
    except RateLimitError as e:
        log_line(f"[RATE LIMIT] {e} -> skipping cycle cleanly.")
        return state

    # Refresh mark prices across all 3 books BEFORE day rollover
    px_ts = cst_str(now_epoch)
    for book_key in ("sim4", "sim6_15m", "sim6_1m"):
        book = state[book_key]
        for pos in (book.get("positions") or {}).values():
            sym_p = pos["symbol"]
            if sym_p in ticker_map:
                pos["last_price"] = float(ticker_map[sym_p]["lastPrice"])
                pos["price_updated_at"] = px_ts
        for ord6 in book.get("pending_orders") or []:
            sym_o = ord6["symbol"]
            if sym_o in ticker_map:
                ord6["last_price"] = float(ticker_map[sym_o]["lastPrice"])

    # Section 2.2 Step 2: Rollover Asia/Shanghai day using fresh ticker MTM
    rollover_day_if_needed(state["sim4"], today_cst)
    rollover_day_if_needed(state["sim6_15m"], today_cst)
    rollover_day_if_needed(state["sim6_1m"], today_cst)

    btc_closed = [b for b in btc_1h_all if b["close_time"] < now_ms]
    if len(btc_closed) < 6:
        log_line("[WARN] Insufficient closed BTC 1h candles -> skipping cycle.")
        return state

    btc_4h_chg = (btc_closed[-1]["close"] - btc_closed[-5]["close"]) / btc_closed[-5]["close"] * 100.0
    btc_trend = "UP" if btc_4h_chg >= 1.0 else ("DOWN" if btc_4h_chg <= -1.0 else "NONE")
    btc_price = float(ticker_map.get("BTCUSDT", {}).get("lastPrice", btc_closed[-1]["close"]))
    btc_ctx = {"trend": btc_trend, "chg_4h": round(btc_4h_chg, 2), "price": btc_price}
    state["btc_ctx"] = btc_ctx
    state["pool_snapshot"] = [p["symbol"] for p in pool]
    state["pool_snapshot_meta"] = [
        {
            "symbol": p["symbol"],
            "tier": p["tier"],
            "is_extra": p["is_extra"],
            "is_wild": p["is_wild"],
            "quote_volume": round(p["quote_volume"], 0),
        }
        for p in pool
    ]
    state["pool_snapshot_time"] = px_ts
    state["pool_size"] = len(pool)
    state["pool_top10"] = state["pool_snapshot"][:10]

    # Precompute BTC 48h hourly returns keyed by open_time
    btc_ret_map: Dict[int, float] = {}
    for i in range(1, len(btc_closed)):
        pc = btc_closed[i - 1]["close"]
        if pc > 0:
            btc_ret_map[btc_closed[i]["open_time"]] = (btc_closed[i]["close"] - pc) / pc

    events: List[Tuple[str, str]] = []
    ts_short = now_dt.strftime("%Y-%m-%d %H:%M")
    state.setdefault("signal_ledger", [])

    def _update_ledger_sub(signal_id: Optional[str], sub_key: str, **fields) -> None:
        if not signal_id:
            return
        for row in reversed(state["signal_ledger"]):
            if row.get("signal_id") == signal_id:
                row.setdefault(sub_key, {}).update(fields)
                return

    # ==========================================================================
    # Helper for BOTH #6 Books (used BEFORE #4 scan to expire/fill stale orders first,
    # and AFTER #4 scan to process newly placed orders!)
    # ==========================================================================
    def _process_sim6_book(
        book_key: str,
        fill_model: str,
        ledger_sub_key: str,
        book_version: str,
    ) -> None:
        book = state[book_key]
        book_tag = "15m主" if book_key == "sim6_15m" else "1m审"

        def _try_close_pos(pkey: str, pos: Dict) -> bool:
            sym_p = pos["symbol"]
            try:
                if fill_model == "strict_1m":
                    klines = fetch_klines_paginated(sym_p, "1m", start_time_ms=int(pos["opened_epoch"]) * 1000, max_pages=12)
                else:
                    klines = fetch_klines(sym_p, "15m", limit=1000, start_time_ms=int(pos["opened_epoch"]) * 1000)
            except RateLimitError as e:
                log_line(f"[RATE LIMIT] #6({book_tag}) exit check {sym_p}: {e}")
                return False
            except Exception as exc:
                log_line(f"[WARN] #6({book_tag}) exit fetch failed {sym_p}: {exc}")
                return False

            ex = check_position_exit(pos, klines)
            if not ex:
                return False

            pinfo = calc_close_pnl_full(pos["side"], pos["entry"], ex["exit_price"], pos["notional"], fee_in=pos.get("fee_in"))
            book["cash"] += pinfo["_gross_raw"] - pinfo["_fee_out_raw"]
            net_all = pinfo["net_pnl_after_all_fees"]
            book["day_realized"] = round(float(book.get("day_realized", 0.0)) + net_all, 4)
            book["stats"]["closed_trades"] += 1
            book["stats"]["net_pnl"] = round(float(book["stats"].get("net_pnl", 0.0)) + net_all, 4)
            book["stats"]["pnl_after_exit_fee"] = round(float(book["stats"].get("pnl_after_exit_fee", 0.0)) + pinfo["pnl_after_exit_fee"], 2)
            if net_all > 0:
                book["stats"]["wins"] += 1
                book["stats"]["gross_win"] = round(float(book["stats"].get("gross_win", 0.0)) + net_all, 4)
            else:
                book["stats"]["losses"] += 1
                book["stats"]["gross_loss"] = round(float(book["stats"].get("gross_loss", 0.0)) + abs(net_all), 4)

            review = build_chinese_review(book_key, pos, ex, pinfo, btc_ctx)
            close_ts_str = cst_str(ex["exit_epoch"])
            append_trade_jsonl({
                "ledger_version": book_version,
                "book": book_key,
                "limit_fill": True,
                "fill_model": fill_model,
                "signal_id": pos.get("signal_id", ""),
                "symbol": sym_p,
                "side": pos["side"],
                "tier": pos["tier"],
                "mode": pos.get("mode", "normal"),
                "offset_pct": pos.get("offset_pct"),
                "offset_valid": pos.get("offset_valid", True),
                "notional": pos["notional"],
                "risk": pos["risk"],
                "limit_price": pos["entry"],
                "entry": pos["entry"],
                "entry_price": pos["entry"],
                "tp": pos["tp"],
                "sl": pos["sl"],
                "exit": ex["exit_price"],
                "exit_price": ex["exit_price"],
                "exit_reason": ex["reason"],
                "reason": ex["reason"],
                "fee_in": pinfo["fee_in"],
                "fee_out": pinfo["fee_out"],
                "gross_pnl": pinfo["gross_pnl"],
                "pnl_after_exit_fee": pinfo["pnl_after_exit_fee"],
                "net_pnl_after_all_fees": net_all,
                "pnl": net_all,
                "placed_at": pos.get("placed_at", ""),
                "signal_epoch": pos.get("signal_epoch"),
                "opened_at": pos["opened_at"],
                "filled_at": pos["opened_at"],
                "filled_epoch": pos["opened_epoch"],
                "fill_kline_open_time": pos.get("fill_kline_open_time", pos["opened_at"]),
                "fill_minus_signal_min": pos.get("fill_minus_signal_min"),
                "closed_at": close_ts_str,
                "exit_at": close_ts_str,
                "exit_epoch": ex["exit_epoch"],
                "exit_kline_open_time": ex.get("exit_kline_open_time", ""),
                "hold_min": ex["hold_min"],
                "mfe_pct": ex["mfe_pct"],
                "mae_pct": ex["mae_pct"],
                "entry_ctx": pos.get("entry_ctx", {}),
                "review": review,
            })
            _update_ledger_sub(
                pos.get("signal_id"),
                ledger_sub_key,
                exit_at=close_ts_str,
                exit_epoch=ex["exit_epoch"],
                exit_kline_open_time=ex.get("exit_kline_open_time", ""),
                exit_price=ex["exit_price"],
                exit_reason=ex["reason"],
                is_closed=True,
                fee_out=pinfo["fee_out"],
                gross_pnl=pinfo["gross_pnl"],
                pnl_after_exit_fee=pinfo["pnl_after_exit_fee"],
                net_pnl_after_all_fees=net_all,
                hold_min=ex["hold_min"],
                mfe_pct=ex["mfe_pct"],
                mae_pct=ex["mae_pct"],
            )
            state["recent_reviews"] = (state.get("recent_reviews", []) + [review])[-40:]
            events.append((close_ts_str[:16], f"#6({book_tag}) 平仓 {sym_p} {pos['side']} {ex['reason']} 净=${net_all:+.2f}"))
            del book["positions"][pkey]
            return True

        # 1. Check exits for open positions
        for pkey in list((book.get("positions") or {}).keys()):
            _try_close_pos(pkey, book["positions"][pkey])

        # 2. Check pending orders (with offset validation & guaranteed 30m expiry)
        still_pending = []
        for order in book.get("pending_orders") or []:
            sym = order["symbol"]
            if order.get("offset_valid") is False:
                _update_ledger_sub(
                    order.get("signal_id"),
                    ledger_sub_key,
                    fill_status="invalid_offset",
                    skip_reason=f"偏移异常({order.get('offset_pct')}%!=±1%)",
                )
                continue
            try:
                if fill_model == "strict_1m":
                    k_fill = fetch_klines(sym, "1m", limit=45, start_time_ms=int(order["placed_epoch"]) * 1000)
                    status, fill_epoch = check_limit_fill_strict_1m(order, k_fill, now_epoch)
                else:
                    start_15m_ms = ((int(order["placed_epoch"]) // 900) - 1) * 900 * 1000
                    k_fill = fetch_klines(sym, "15m", limit=10, start_time_ms=start_15m_ms)
                    status, fill_epoch = check_limit_fill_15m_muse(order, k_fill, now_epoch)
            except RateLimitError as e:
                log_line(f"[RATE LIMIT] #6({book_tag}) pending check {sym}: {e}")
                still_pending.append(order)
                continue
            except Exception:
                still_pending.append(order)
                continue

            if status == "FILLED" and fill_epoch is not None:
                limit_px = float(order["limit"])
                tp6, sl6 = compute_sim6_tp_sl(order["side"], limit_px)
                fee_in = float(order["notional"]) * FEE_RATE_PER_SIDE
                book["cash"] -= fee_in
                book["stats"]["orders_filled"] += 1
                pkey = f"{sym}#{fill_epoch}"
                while pkey in book["positions"]:
                    pkey += "_2"
                last_px = float(ticker_map.get(sym, {}).get("lastPrice", limit_px))
                fill_ts_str = cst_str(fill_epoch)
                detect_ts_str = cst_str(now_epoch)
                delta_min = round((fill_epoch - int(order["placed_epoch"])) / 60.0, 1)
                new_pos = {
                    "signal_id": order.get("signal_id", ""),
                    "symbol": sym,
                    "side": order["side"],
                    "entry": limit_px,
                    "last_price": last_px,
                    "price_updated_at": detect_ts_str,
                    "notional": order["notional"],
                    "sl": sl6,
                    "tp": tp6,
                    "risk": order["risk"],
                    "tier": order["tier"],
                    "mode": order.get("mode", "normal"),
                    "offset_pct": order.get("offset_pct"),
                    "offset_valid": order.get("offset_valid", True),
                    "fill_model": fill_model,
                    "fee_in": round(fee_in, 4),
                    "placed_at": order.get("placed_at", ""),
                    "signal_epoch": int(order["placed_epoch"]),
                    "opened_at": fill_ts_str,
                    "opened_epoch": int(fill_epoch),
                    "fill_kline_open_time": fill_ts_str,
                    "detected_at": detect_ts_str,
                    "fill_minus_signal_min": delta_min,
                    "entry_ctx": order.get("entry_ctx", {}),
                    "limit_fill": True,
                }
                book["positions"][pkey] = new_pos
                _update_ledger_sub(
                    order.get("signal_id"),
                    ledger_sub_key,
                    fill_status="filled",
                    filled_at=fill_ts_str,
                    filled_epoch=int(fill_epoch),
                    fill_kline_open_time=fill_ts_str,
                    detected_fill_time=detect_ts_str,
                    fill_minus_signal_min=delta_min,
                    entry_price=limit_px,
                    tp=tp6,
                    sl=sl6,
                    fee_in=round(fee_in, 4),
                )
                events.append((
                    fill_ts_str[:16],
                    f"#6({book_tag}) 成交 {sym} {order['side']}@{limit_px:.4f} (TP:{tp6:.4f} SL:{sl6:.4f}｜时差{delta_min:+.1f}m)",
                ))
                min_wait = 60 if fill_model == "strict_1m" else 900
                if now_epoch - int(fill_epoch) >= min_wait:
                    _try_close_pos(pkey, new_pos)
            elif status == "EXPIRED":
                book["stats"]["orders_expired"] += 1
                _update_ledger_sub(
                    order.get("signal_id"),
                    ledger_sub_key,
                    fill_status="expired",
                    expired_at=order.get("expires_at") or cst_str(order["expires_epoch"]),
                )
                events.append((ts_short, f"#6({book_tag}) 过期跳过 {sym} {order['side']}@{order['limit']:.4f}"))
            else:
                still_pending.append(order)
        book["pending_orders"] = still_pending

    # Checklist Item 2: Expire/fill existing #6 pending orders BEFORE scanning new #4 signals
    _process_sim6_book("sim6_15m", "15m_touch", "book_15m", BOOK_VERSION_15M)
    _process_sim6_book("sim6_1m", "strict_1m", "book_1m", BOOK_VERSION_1M)

    # ==========================================================================
    # PHASE A: #4 Signal Source (Exits -> Circuit Breaker -> Mode -> ALWAYS Scan)
    # ==========================================================================
    s4 = state["sim4"]
    for sym in list(s4["positions"].keys()):
        pos = s4["positions"][sym]
        try:
            k15 = fetch_klines(sym, "15m", limit=1000, start_time_ms=int(pos["opened_epoch"]) * 1000)
        except RateLimitError as e:
            log_line(f"[RATE LIMIT] #4 exit check {sym}: {e}")
            break
        ex = check_position_exit(pos, k15)
        if ex:
            pinfo = calc_close_pnl_full(pos["side"], pos["entry"], ex["exit_price"], pos["notional"], fee_in=pos.get("fee_in"))
            s4["cash"] += pinfo["_gross_raw"] - pinfo["_fee_out_raw"]
            net_all = pinfo["net_pnl_after_all_fees"]
            s4["day_realized"] = round(float(s4.get("day_realized", 0.0)) + pinfo["pnl_after_exit_fee"], 4)
            s4["stats"]["closed_trades"] += 1
            s4["stats"]["net_pnl"] = round(float(s4["stats"].get("net_pnl", 0.0)) + net_all, 4)
            s4["stats"]["pnl_after_exit_fee"] = round(float(s4["stats"].get("pnl_after_exit_fee", 0.0)) + pinfo["pnl_after_exit_fee"], 2)
            if net_all > 0:
                s4["stats"]["wins"] += 1
                s4["stats"]["gross_win"] = round(float(s4["stats"].get("gross_win", 0.0)) + net_all, 4)
            else:
                s4["stats"]["losses"] += 1
                s4["stats"]["gross_loss"] = round(float(s4["stats"].get("gross_loss", 0.0)) + abs(net_all), 4)
            s4.setdefault("cooldowns", {})[sym] = now_epoch + 3600
            review = build_chinese_review("sim4", pos, ex, pinfo, btc_ctx)
            close_ts_str = cst_str(ex["exit_epoch"])
            append_trade_jsonl({
                "ledger_version": LEDGER_VERSION,
                "book": "sim4",
                "limit_fill": False,
                "fill_model": "15m_exit",
                "signal_id": pos.get("signal_id", ""),
                "symbol": sym,
                "side": pos["side"],
                "tier": pos["tier"],
                "is_extra": bool(pos.get("is_extra")),
                "is_wild": bool(pos.get("is_wild")),
                "mode": pos.get("mode", "normal"),
                "notional": pos["notional"],
                "risk": pos["risk"],
                "entry": pos["entry"],
                "exit": ex["exit_price"],
                "exit_reason": ex["reason"],
                "reason": ex["reason"],
                "fee_in": pinfo["fee_in"],
                "fee_out": pinfo["fee_out"],
                "gross_pnl": pinfo["gross_pnl"],
                "pnl_after_exit_fee": pinfo["pnl_after_exit_fee"],
                "net_pnl_after_all_fees": net_all,
                "pnl": pinfo["pnl_after_exit_fee"],
                "opened_at": pos["opened_at"],
                "filled_epoch": pos["opened_epoch"],
                "closed_at": close_ts_str,
                "exit_epoch": ex["exit_epoch"],
                "hold_min": ex["hold_min"],
                "mfe_pct": ex["mfe_pct"],
                "mae_pct": ex["mae_pct"],
                "entry_ctx": pos.get("entry_ctx", {}),
                "review": review,
            })
            state["recent_reviews"] = (state.get("recent_reviews", []) + [review])[-40:]
            events.append((close_ts_str[:16], f"#4 平仓 {sym} {pos['side']} {ex['reason']} 净=${net_all:+.2f}"))
            del s4["positions"][sym]

    # Section 2.2 Step 4: #4 Circuit Breaker (-3% daily realized)
    if s4["day_start_equity"] > 0 and s4["day_realized"] <= -0.03 * s4["day_start_equity"]:
        if not s4["halted_day"]:
            events.append((ts_short, f"#4 触发日亏 -3% 熔断 (当日已实现 ${s4['day_realized']:+.2f}) -> 转入 signal_only_熔断 继续为 #6 扫信号"))
        s4["halted_day"] = True

    # Section 2.2 Steps 5-6: ALWAYS determine mode and ALWAYS scan regardless of mode!
    mode = determine_sim4_mode(s4)
    state["sim4_mode"] = mode

    if not stop_new:
        for rank_idx, item in enumerate(pool, start=1):
            sym = item["symbol"]
            if sym in s4["positions"]:
                continue
            if now_epoch < int(s4.get("cooldowns", {}).get(sym, 0)):
                continue
            try:
                k1h_all = fetch_klines(sym, "1h", limit=55)
            except RateLimitError as e:
                log_line(f"[RATE LIMIT] #4 scan {sym}: {e}")
                break
            except Exception:
                continue

            k1h = [b for b in k1h_all if b["close_time"] < now_ms]
            if len(k1h) < 2:
                continue
            last_1h = k1h[-1]
            if last_1h["open"] <= 0:
                continue
            chg_1h = (last_1h["close"] - last_1h["open"]) / last_1h["open"] * 100.0
            if abs(chg_1h) < 1.2:
                continue

            try:
                k15_all = fetch_klines(sym, "15m", limit=5)
            except RateLimitError as e:
                log_line(f"[RATE LIMIT] #4 15m {sym}: {e}")
                break
            except Exception:
                continue
            k15 = [b for b in k15_all if b["close_time"] < now_ms]
            if not k15 or k15[-1]["open"] <= 0:
                continue
            chg_15m = (k15[-1]["close"] - k15[-1]["open"]) / k15[-1]["open"] * 100.0

            if chg_1h >= 1.2 and chg_15m > 0:
                sig_side = "LONG"
            elif chg_1h <= -1.2 and chg_15m < 0:
                sig_side = "SHORT"
            else:
                continue

            # Section 2.5 BTC Trend Gate + 48h Pearson Corr
            corr_val: Optional[float] = 1.0 if sym == "BTCUSDT" else None
            if sym != "BTCUSDT":
                xs, ys = [], []
                for i in range(1, len(k1h)):
                    ot = k1h[i]["open_time"]
                    pc = k1h[i - 1]["close"]
                    if ot in btc_ret_map and pc > 0:
                        xs.append((k1h[i]["close"] - pc) / pc)
                        ys.append(btc_ret_map[ot])
                corr_val = pearson_corr(xs[-48:], ys[-48:])

            counter_btc = (btc_trend == "UP" and sig_side == "SHORT") or (btc_trend == "DOWN" and sig_side == "LONG")
            if item["is_extra"]:
                corr_note = "额外标的免BTC趋势门"
            elif sym == "BTCUSDT":
                corr_note = "BTC自身固定1.0"
                if counter_btc:
                    continue
            elif counter_btc:
                if corr_val is None:
                    continue  # fail-safe block
                if corr_val >= 0.5:
                    continue
                corr_note = "逆BTC趋势但相关性<0.5放行"
            else:
                corr_note = "顺BTC趋势或无趋势放行"

            # Section 2.6 Cost Gate (extras exempt)
            atr_pct = calc_1h_atr_pct(k1h, period=14)
            rt_cost = get_rt_cost_pct(sym)
            cost_ratio = (atr_pct / rt_cost) if (atr_pct is not None and rt_cost > 0) else 0.0
            if not item["is_extra"]:
                if atr_pct is None or cost_ratio < 3.0:
                    continue

            entry_ctx = {
                "universe_rank": rank_idx,
                "chg_1h_pct": round(chg_1h, 2),
                "chg_15m_pct": round(chg_15m, 2),
                "kline_1h_open_time": cst_str(last_1h["open_time"] // 1000),
                "kline_15m_open_time": cst_str(k15[-1]["open_time"] // 1000),
                "btc_4h_pct": round(btc_4h_chg, 2),
                "btc_trend": btc_trend,
                "btc_price": btc_price,
                "corr_48h": round(corr_val, 3) if isinstance(corr_val, float) else None,
                "corr_note": corr_note,
                "atr_pct": round(atr_pct, 2) if atr_pct is not None else 0.0,
                "cost_pct": rt_cost,
                "cost_ratio": round(cost_ratio, 2),
                "is_extra": item["is_extra"],
                "is_wild": item["is_wild"],
            }

            sig = {
                "signal_id": f"{sym}_{now_epoch}",
                "symbol": sym,
                "universe_rank": rank_idx,
                "side": sig_side,
                "entry_px": item["last_price"],
                "tier": item["tier"],
                "is_extra": item["is_extra"],
                "is_wild": item["is_wild"],
                "entry_ctx": entry_ctx,
            }
            _, disp_evs = dispatch_signal_to_sim6_books(state, sig, mode, now_epoch)
            state["sim4_mode"] = determine_sim4_mode(s4)
            events.extend(disp_evs)
            break  # Section 2.2 step 7: max 1 signal per cycle!

    # ==========================================================================
    # PHASE B2: Re-check BOTH #6 Books for any newly placed orders in this cycle
    # ==========================================================================
    _process_sim6_book("sim6_15m", "15m_touch", "book_15m", BOOK_VERSION_15M)
    _process_sim6_book("sim6_1m", "strict_1m", "book_1m", BOOK_VERSION_1M)

    # Record equity curves across all 3 books (keep last 400 pts)
    eq4 = round(mark_to_market_equity(state["sim4"]), 2)
    eq15 = round(mark_to_market_equity(state["sim6_15m"]), 2)
    eq1 = round(mark_to_market_equity(state["sim6_1m"]), 2)
    state["sim4"]["equity_curve"] = (state["sim4"].get("equity_curve", []) + [{"ts": ts_short, "eq": eq4}])[-400:]
    state["sim6_15m"]["equity_curve"] = (state["sim6_15m"].get("equity_curve", []) + [{"ts": ts_short, "eq": eq15}])[-400:]
    state["sim6_1m"]["equity_curve"] = (state["sim6_1m"].get("equity_curve", []) + [{"ts": ts_short, "eq": eq1}])[-400:]

    if events:
        for ev_ts, ev_msg in events:
            log_line(ev_msg)
        state["recent_events"] = (state.get("recent_events", []) + [f"[{ev_ts}] {ev_msg}" for ev_ts, ev_msg in events])[-80:]
    else:
        log_line(
            f"[HEARTBEAT v3.7] #4({mode}) eq=${eq4:.2f} pos={len(s4['positions'])} | "
            f"#6-15m eq=${eq15:.2f} pos={len(state['sim6_15m']['positions'])} pend={len(state['sim6_15m']['pending_orders'])} | "
            f"#6-1m eq=${eq1:.2f} pos={len(state['sim6_1m']['positions'])} pend={len(state['sim6_1m']['pending_orders'])} | "
            f"BTC4h={btc_4h_chg:+.2f}%({btc_trend}) pool={len(pool)}"
        )

    # Notify on events or daily CST 08:00+ digest
    if notify_now or (now_dt.hour >= 8 and state.get("last_digest_day") != today_cst):
        trades = load_v37_trades()
        m15 = compute_sim6_book_metrics(state["sim6_15m"], trades, "sim6_15m", "15m_touch", BOOK_VERSION_15M)
        m1 = compute_sim6_book_metrics(state["sim6_1m"], trades, "sim6_1m", "strict_1m", BOOK_VERSION_1M)
        msg = (
            f"⚡ <b>Muse #6 v3.7 双账本汇总</b>（评判线 {EVAL_TARGET_TRADES} 笔平仓）\n"
            f"• <b>{BOOK_VERSION_15M}</b>：{m15['closed_sample']}/100 ({m15['wins']}W/{m15['losses']}L, {m15['win_rate_pct']}%) ｜ 双费净 <b>${m15['net_pnl']:+.2f}</b> ｜ PF {m15['profit_factor']}\n"
            f"• <b>{BOOK_VERSION_1M}</b>：{m1['closed_sample']}/100 ({m1['wins']}W/{m1['losses']}L, {m1['win_rate_pct']}%) ｜ 双费净 <b>${m1['net_pnl']:+.2f}</b> ｜ PF {m1['profit_factor']}\n"
            f"• <b>#4 信号源</b>（{mode}）：权益 <code>${eq4:.2f}</code> ｜ 持仓 {len(s4['positions'])}/4 ｜ 池 {len(pool)} 币"
        )
        _send_tg_safe("⚡ Muse #6 v3.7 双账本每日汇总", msg, html_body=msg)
        if not notify_now:
            state["last_digest_day"] = today_cst

    save_state(state)
    write_sim6_report_md(state)

    # Refresh WallstreetCN news, US macro calendar & earnings snapshot (fail-safe)
    try:
        from market_intel import refresh_market_intel_safe
        refresh_market_intel_safe()
    except Exception as exc:
        log_line(f"[WARN] Market intel refresh skipped: {exc}")

    # Refresh unified dual-engine web console (docs/index.html) without touching paper_state.json
    if os.path.exists(PAPER_STATE_FILE):
        try:
            from dashboard_gen import write_web_console_html
            with open(PAPER_STATE_FILE, "r", encoding="utf-8") as f:
                p_state = json.load(f)
            write_web_console_html(p_state, EQUITY_CSV, TRADES_CSV, WEB_CONSOLE_HTML)
        except Exception as exc:
            log_line(f"[WARN] Web console refresh skipped: {exc}")

    return state


def main():
    p = argparse.ArgumentParser(description="Muse #4/#6 v3.7 Aligned Dual-Book Paper Trader")
    p.add_argument("--once", action="store_true")
    p.add_argument("--reset", action="store_true", help="Reset ONLY v3.7 sim46_state.json (never touches legacy v3.6 archive)")
    p.add_argument("--notify-now", action="store_true")
    args = p.parse_args()

    if args.reset and os.path.exists(SIM46_STATE_FILE):
        os.remove(SIM46_STATE_FILE)
        log_line("Reset v3.7 sim46_state.json (legacy v3.6 archive untouched).")

    state = load_state()
    run_cycle(state, notify_now=args.notify_now)


if __name__ == "__main__":
    main()
