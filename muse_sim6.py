"""
Muse #6 Counter-Limit Paper Trading Engine (Exact Spec Replication, Frozen 2026-12-29).

Architecture (strictly isolated from Track 1 Daily Exp #46C):
- Track 2 Signal Source (#4): 1h momentum |>=1.2%| + 15m same-direction confirm +
  BTC 4h trend gate (48h Pearson corr >= 0.5) + 14-bar 1h ATR cost gate (>= 3.0x),
  SL -2% / TP +4%, $250 standard / $125 wild, max 4 pos, max 20/day, -3% daily halt, 1h cooldown.
- Track 2 Target (#6): Counter-limit order on EVERY #4 entry:
  * #4 LONG @ P  -> #6 SHORT limit @ P * 1.01
  * #4 SHORT @ P -> #6 LONG  limit @ P * 0.99
  * Valid 30 minutes; fills at limit on 15m high/low touch; expires if untouched.
  * Filled TP +1.5% / SL -2% from limit price; same-bar dual touch -> SL first (conservative).
  * Independent $1,400 virtual cash for #4 and #6; limit_fill: true tracked strictly for #6 stats.
- Safety boundary: Public Binance USD-M Futures API ONLY (https://www.binance.com/fapi/v1),
  no API keys, no signing, no real orders. Respects HTTP 418/429 by skipping cycle without retry storms.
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
SIM46_TRADES_JSONL = os.path.join(STATE_DIR, "sim46_trades.jsonl")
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

# Frozen spec constants (Section 3.1, 3.4, 4.1-4.3)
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
EVAL_TARGET_TRADES = 30
EVAL_DEADLINE_CST = "2027-01-04"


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


# ==============================================================================
# Pure Spec Logic Functions (independently unit-tested against Section 4.4)
# ==============================================================================

def build_sim6_pending_order(
    sim4_side: str,
    sim4_entry: float,
    symbol: str,
    notional: float,
    risk: float,
    tier: str,
    placed_epoch: int,
    entry_ctx: Dict,
) -> Dict:
    """Section 4.1: #4 LONG @ P -> #6 SHORT @ P*1.01; #4 SHORT @ P -> #6 LONG @ P*0.99; valid 30m."""
    if sim4_side == "LONG":
        side = "SHORT"
        limit_px = round(sim4_entry * 1.01, 10)
    else:
        side = "LONG"
        limit_px = round(sim4_entry * 0.99, 10)
    return {
        "symbol": symbol,
        "side": side,
        "limit": limit_px,
        "signal_entry": sim4_entry,
        "notional": notional,
        "risk": risk,
        "tier": tier,
        "placed_at": cst_str(placed_epoch),
        "placed_epoch": int(placed_epoch),
        "expires_epoch": int(placed_epoch) + 1800,
        "entry_ctx": entry_ctx,
    }


def compute_sim6_tp_sl(side: str, limit_price: float) -> Tuple[float, float]:
    """Section 4.3: LONG TP=+1.5%, SL=-2%; SHORT TP=-1.5%, SL=+2%."""
    if side == "LONG":
        return round(limit_price * 1.015, 10), round(limit_price * 0.98, 10)
    return round(limit_price * 0.985, 10), round(limit_price * 1.02, 10)


def check_limit_fill(
    order: Dict,
    klines: List[Dict],
    now_epoch: int,
    strict_after_signal: bool = True,
) -> Tuple[str, Optional[int]]:
    """
    Section 4.2 (Round 2 lookahead fix): Check post-signal candles for counter-limit touch.
    - Fetches 1m bars starting at placed_epoch in live runs (zero pre-signal lookahead).
    - Skips any bar ending before placed_epoch (close_time < placed_ms) or starting after expires_epoch.
    - When strict_after_signal=True, also skips multi-minute bars (span > 90s) that opened BEFORE placed_epoch,
      so pre-signal 15m bar extremes can NEVER back-fill a pending limit order.
    - Clamps fill_epoch >= placed_epoch so (fill_time - signal_time) is ALWAYS >= 0.
    """
    placed_ep = int(order["placed_epoch"])
    placed_ms = placed_ep * 1000
    expires_ms = int(order["expires_epoch"]) * 1000
    limit_px = float(order["limit"])
    side = order["side"]

    for bar in klines:
        if bar["close_time"] < placed_ms:
            continue
        if bar["open_time"] > expires_ms:
            continue
        if strict_after_signal and bar["open_time"] < placed_ms and (bar["close_time"] - bar["open_time"]) > 90_000:
            continue
        bar_open_ep = int(bar["open_time"] // 1000)
        fill_ep = max(placed_ep, bar_open_ep)
        if side == "SHORT" and bar["high"] >= limit_px:
            return "FILLED", fill_ep
        if side == "LONG" and bar["low"] <= limit_px:
            return "FILLED", fill_ep

    if now_epoch > int(order["expires_epoch"]):
        return "EXPIRED", None
    return "PENDING", None


def check_position_exit(pos: Dict, klines_15m: List[Dict]) -> Optional[Dict]:
    """
    Sections 3.6 & 4.3:
    - Evaluate 15m klines strictly AFTER the candle containing opened_epoch
      (i.e. skip any bar with open_time <= opened_epoch_ms).
    - Same-bar dual touch of TP and SL -> SL wins (conservative).
    - Computes MFE%, MAE%, first_15m_pct, and first_adverse_1pct_min for review.
    """
    opened_ms = int(pos["opened_epoch"]) * 1000
    side = pos["side"]
    entry = float(pos["entry"])
    tp = float(pos["tp"])
    sl = float(pos["sl"])

    post_bars = [b for b in klines_15m if b["open_time"] > opened_ms]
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
            # Conservative: SL wins if both touched in the same 15m bar
            reason = "SL" if hit_sl else "TP"
            exit_px = sl if hit_sl else tp
            exit_epoch = int(bar["close_time"] // 1000)
            hold_min = max(1, int((exit_epoch - int(pos["opened_epoch"])) // 60))
            return {
                "reason": reason,
                "exit_price": exit_px,
                "exit_epoch": exit_epoch,
                "hold_min": hold_min,
                "mfe_pct": round(mfe_pct, 2),
                "mae_pct": round(mae_pct, 2),
                "first_15m_pct": round(first_15m_pct, 2),
                "first_adverse_1pct_min": first_adverse_1pct_min,
            }
    return None


def calc_close_pnl(side: str, entry: float, exit_price: float, notional: float) -> Tuple[float, float, float]:
    """
    Sections 3.6 & 4.3 exact fee accounting:
    - fee_in was deducted from cash on open.
    - fee_out = notional * 0.0005.
    - recorded pnl = round(gross - fee_out, 2) (excludes fee_in; equity impact adds gross - fee_out).
    Returns (gross, fee_out, recorded_pnl).
    """
    if side == "LONG":
        gross = (exit_price - entry) / entry * notional
    else:
        gross = (entry - exit_price) / entry * notional
    fee_out = notional * FEE_RATE_PER_SIDE
    recorded_pnl = round(gross - fee_out, 2)
    return gross, fee_out, recorded_pnl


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
    """Section 3.4: Mean of last 14 closed 1h True Ranges divided by last closed close (%)."""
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


def get_rt_cost_pct(symbol: str) -> float:
    if symbol in MAJOR_COST_SYMBOLS:
        return 0.25
    if symbol in THIN_COST_SYMBOLS:
        return 1.25
    return 0.45


# ==============================================================================
# State Management & Reporting
# ==============================================================================

def _new_book(initial_cash: float = 1400.0, with_pending: bool = False) -> Dict:
    today = cst_now().strftime("%Y-%m-%d")
    book = {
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
            "closed_trades": 0,
            "wins": 0,
            "losses": 0,
            "net_pnl": 0.0,
            "gross_win": 0.0,
            "gross_loss": 0.0,
        },
    }
    if with_pending:
        book["pending_orders"] = []
    return book


def init_state() -> Dict:
    return {
        "spec_version": "Muse #6 Frozen Spec 2026-12-29",
        "created_at": cst_str(),
        "last_updated": cst_str(),
        "cycles": 0,
        "last_digest_day": None,
        "btc_ctx": {},
        "pool_size": 0,
        "pool_top10": [],
        "sim4": _new_book(1400.0, with_pending=False),
        "sim6": _new_book(1400.0, with_pending=True),
        "recent_events": [],
        "recent_reviews": [],
        "signal_ledger": [],
        "param_changelog": [],
    }


def load_state() -> Dict:
    os.makedirs(STATE_DIR, exist_ok=True)
    if os.path.exists(SIM46_STATE_FILE):
        with open(SIM46_STATE_FILE, "r", encoding="utf-8") as f:
            st = json.load(f)
        st.setdefault("signal_ledger", [])
        st.setdefault("param_changelog", [])
        return st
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
    for p in book["positions"].values():
        lp = float(p.get("last_price", p["entry"]))
        ent = float(p["entry"])
        notional = float(p["notional"])
        if ent > 0:
            upnl += ((lp - ent) / ent if p["side"] == "LONG" else (ent - lp) / ent) * notional
    return book["cash"] + upnl


def rollover_day_if_needed(book: Dict, today_cst: str) -> None:
    if book.get("day") != today_cst:
        eq = mark_to_market_equity(book)
        book["day"] = today_cst
        book["day_start_equity"] = round(eq, 4)
        book["day_realized"] = 0.0
        book["entries_today"] = 0
        book["halted_day"] = False


def append_trade_jsonl(record: Dict) -> None:
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(SIM46_TRADES_JSONL, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def load_sim6_limit_fill_trades() -> List[Dict]:
    if not os.path.exists(SIM46_TRADES_JSONL):
        return []
    out = []
    with open(SIM46_TRADES_JSONL, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except Exception:
                continue
            if rec.get("book") == "sim6" and rec.get("limit_fill") is True:
                out.append(rec)
    return out


def compute_sim6_section7_metrics(state: Dict) -> Dict:
    """Section 7 exact reporting metrics (ONLY limit_fill == true closed #6 trades)."""
    s6 = state["sim6"]
    st = s6["stats"]
    trades = load_sim6_limit_fill_trades()
    n = len(trades)
    wins = [t for t in trades if float(t["pnl"]) > 0]
    losses = [t for t in trades if float(t["pnl"]) <= 0]
    net_pnl = round(sum(float(t["pnl"]) for t in trades), 2)
    gross_w = sum(float(t["pnl"]) for t in wins)
    gross_l = abs(sum(float(t["pnl"]) for t in losses))
    avg_w = gross_w / len(wins) if wins else 0.0
    avg_l = gross_l / len(losses) if losses else 0.0
    rr = round(avg_w / avg_l, 2) if avg_l > 0 else 0.0
    pf = round(gross_w / gross_l, 2) if gross_l > 0 else (99.0 if gross_w > 0 else 0.0)
    exp_u = round(net_pnl / n, 2) if n > 0 else 0.0
    wr = round(len(wins) / n * 100.0, 1) if n > 0 else 0.0

    placed = int(st.get("orders_placed", 0))
    filled = int(st.get("orders_filled", 0))
    expired = int(st.get("orders_expired", 0))
    fill_rate = round(filled / placed * 100.0, 1) if placed > 0 else 0.0
    expired_rate = round(expired / placed * 100.0, 1) if placed > 0 else 0.0
    filled_prog_pct = round(min(100.0, filled / EVAL_TARGET_TRADES * 100.0), 1)
    init_eq = float(s6.get("initial_equity", 1400.0))
    cash = float(s6.get("cash", init_eq))
    mtm_eq = round(mark_to_market_equity(s6), 2)
    open_upnl = round(mtm_eq - cash, 2)
    total_fee_in = round(init_eq + net_pnl - cash, 4)
    reconcile_diff = round((init_eq - total_fee_in + net_pnl + open_upnl) - mtm_eq, 2)

    return {
        "orders_placed": placed,
        "orders_filled": filled,
        "orders_expired": expired,
        "fill_rate_pct": fill_rate,
        "expired_rate_pct": expired_rate,
        "filled_progress_pct": filled_prog_pct,
        "pending_now": len(s6.get("pending_orders", [])),
        "open_now": len(s6.get("positions", {})),
        "closed_sample": n,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": wr,
        "net_pnl": net_pnl,
        "expectancy_u": exp_u,
        "rr_ratio": rr,
        "profit_factor": pf,
        "total_fee_in": total_fee_in,
        "open_upnl": open_upnl,
        "reconcile_diff": reconcile_diff,
        "breakeven_wr_pct": 58.6,
        "target_trades": EVAL_TARGET_TRADES,
        "deadline_cst": EVAL_DEADLINE_CST,
    }


def build_chinese_review(book_name: str, pos: Dict, exit_info: Dict, pnl: float, btc_exit_ctx: Dict) -> str:
    """Section 5 exact 3-line Chinese trade post-mortem review."""
    ctx = pos.get("entry_ctx") or {}
    side_cn = "做多" if pos["side"] == "LONG" else "做空"
    tier_cn = "妖币档" if pos.get("tier") == "wild" else "标准档"
    corr = ctx.get("btc_corr")
    corr_s = f"{corr:.2f}" if isinstance(corr, (int, float)) else "未知"
    tr_map = {"UP": "上升", "DOWN": "下降", "NONE": "无趋势"}
    btc_tr_in = tr_map.get(ctx.get("btc_trend", "NONE"), "无趋势")
    btc_tr_out = tr_map.get(btc_exit_ctx.get("trend", "NONE"), "无趋势")

    btc_in_px = ctx.get("btc_price", 0.0)
    btc_out_px = btc_exit_ctx.get("price", 0.0)
    btc_hold_chg = ((btc_out_px - btc_in_px) / btc_in_px * 100.0) if btc_in_px > 0 and btc_out_px > 0 else 0.0

    f15 = exit_info["first_15m_pct"]
    same_15m = (f15 >= 0 and pos["side"] == "LONG") or (f15 <= 0 and pos["side"] == "SHORT")
    f15_dir = "延续" if same_15m else "反转"
    adv1 = f"开仓 {exit_info['first_adverse_1pct_min']} 分钟后首次反向超 1%" if exit_info["first_adverse_1pct_min"] else "全程未反向超 1%"

    if exit_info["reason"] == "TP":
        cause = "动量衰减反转吃满止盈" if book_name == "sim6" else "动量延续顺畅止盈"
    else:
        cause = "动量延续打穿止损" if (book_name == "sim6" and not same_15m) else "震荡反向磨破止损"

    tag = "#6反向限价" if book_name == "sim6" else "#4信号源"
    return (
        f"[{tag}] 进场：{pos['symbol']}{side_cn} @ {pos['entry']:.4f}（{tier_cn}，风险 ${pos['risk']:.1f}），"
        f"信号 1h {ctx.get('chg_1h', 0.0):+.2f}%、15m {ctx.get('chg_15m', 0.0):+.2f}%确认；"
        f"BTC 4h {ctx.get('btc_4h', 0.0):+.2f}%趋势{btc_tr_in}，与 BTC 相关系数 {corr_s}；"
        f"成本门 ATR {ctx.get('atr_pct', 0.0):.2f}%，比率 {ctx.get('cost_ratio', 0.0):.2f}。\n"
        f"持仓 {exit_info['hold_min']} 分钟：开仓后第一根 15m {f15_dir}（{f15:+.2f}%），"
        f"最大有利 +{exit_info['mfe_pct']:.2f}%、最大不利 {exit_info['mae_pct']:.2f}%，{adv1}；"
        f"BTC 持仓期间 {btc_hold_chg:+.2f}%，出场时趋势{btc_tr_out}。\n"
        f"结论：{'止盈' if exit_info['reason']=='TP' else '止损'}（记账 pnl ${pnl:+.2f}）。{cause}。"
    )


def write_sim6_report_md(state: Dict) -> None:
    m = compute_sim6_section7_metrics(state)
    eq4 = mark_to_market_equity(state["sim4"])
    eq6 = mark_to_market_equity(state["sim6"])
    bctx = state.get("btc_ctx") or {}
    lines = [
        "# ⚡ Muse #6 反向限价虚拟盘对照报告（参数冻结版）",
        "",
        f"> **最后更新**：`{state['last_updated']}` ｜ **运行轮次**：`#{state['cycles']}` ｜ **评判进度**：`{m['orders_filled']} / {m['target_trades']} 笔成交`（已平仓 `{m['closed_sample']}` 笔｜或至 `{m['deadline_cst']}`）",
        "",
        "## 1. #6 样本统计（评判线：30 笔成交；收益统计仅计 `limit_fill == true` 平仓单）",
        "",
        "| 挂单数 | 成交数 | 过期数 | 成交率 | 过期率 | 已平仓(胜/负) | 胜率(平衡线58.6%) | 样本净盈亏 | 期望(U/笔) | 盈亏比 | PF |",
        "| :---: | :---: | :---: | :---: | :---: | :---: | :---: | ---: | ---: | :---: | :---: |",
        f"| {m['orders_placed']} | {m['orders_filled']} | {m['orders_expired']} | {m['fill_rate_pct']}% | {m['expired_rate_pct']}% | "
        f"{m['closed_sample']} ({m['wins']}W/{m['losses']}L) | **{m['win_rate_pct']}%** | **${m['net_pnl']:+.2f}** | "
        f"**${m['expectancy_u']:+.2f}** | {m['rr_ratio']} | **{m['profit_factor']}** |",
        "",
        "## 2. 双账本权益对照（起始各 $1,400，独立记账）",
        "",
        f"- **#6 反向限价**：权益 **${eq6:.2f}**（勾稽：`$1400 - 开仓费 ${m['total_fee_in']:.2f} + 已实现记账 ${m['net_pnl']:+.2f} + 浮盈 ${m['open_upnl']:+.2f}`，差额 `${m['reconcile_diff']:+.2f}`；待成交挂单 `{len(state['sim6']['pending_orders'])}`，持仓 `{len(state['sim6']['positions'])}`）",
        f"- **#4 动量信号源（对照）**：权益 **${eq4:.2f}**（当日已实现 `${state['sim4']['day_realized']:+.2f}`，持仓 `{len(state['sim4']['positions'])}`/4，当日开仓 `{state['sim4']['entries_today']}`/20，熔断 `{state['sim4']['halted_day']}`）",
        f"- **BTC 4h 趋势门**：`{bctx.get('trend', '-')}`（4h 累计 `{bctx.get('chg_4h', 0.0):+.2f}%`，现价 `{bctx.get('price', 0.0):.2f}`）｜ 当轮池子 `{state.get('pool_size', 0)}` 标的",
        "",
        "## 3. 已知乐观偏差（按第 7 节如实注明）",
        "1. 触及即按挂单价全额成交，未模拟真实限价单排队/部分成交；",
        "2. 止盈止损按触发价精确成交，无跳空/滑点（薄币真实滑点更大）；",
        "3. 成交判定用 15m K 线整根高低价，包含挂单时刻那根可能用到挂单前价格；",
        "4. `#4` 进场价用 `ticker/24hr` 最新价近似市价；`#6` 挂单不受自身持仓/熔断上限限制（与 Muse 现行实现一致）。",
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
    """Section 3.1 exact universe rebuild."""
    ex_info = _get_json("/exchangeInfo")
    tickers = _get_json("/ticker/24hr")
    ticker_map = {t["symbol"]: t for t in tickers if "symbol" in t}

    pool = []
    for s in ex_info.get("symbols", []):
        sym = s.get("symbol", "")
        if not sym.endswith("USDT") or s.get("status") != "TRADING":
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
            "tier": "wild" if sym in WILD_SYMBOLS else "standard",
        })

    pool.sort(key=lambda x: x["quote_volume"], reverse=True)
    return pool[:40], ticker_map


def run_cycle(state: Dict, notify_now: bool = False) -> Dict:
    if os.path.exists(KILL_FILE):
        log_line("KILL file detected -> skipping Muse #6 cycle.")
        return state
    stop_new = os.path.exists(STOP_FILE)

    now_dt = cst_now()
    today_cst = now_dt.strftime("%Y-%m-%d")
    now_epoch = int(time.time())
    now_ms = now_epoch * 1000
    state["cycles"] += 1

    # 0. Rollover Asia/Shanghai day for both books
    rollover_day_if_needed(state["sim4"], today_cst)
    rollover_day_if_needed(state["sim6"], today_cst)

    try:
        pool, ticker_map = rebuild_universe()
        btc_1h_all = fetch_klines("BTCUSDT", "1h", limit=55)
    except RateLimitError as e:
        log_line(f"[RATE LIMIT] {e} -> skipping cycle cleanly.")
        return state

    btc_closed = [b for b in btc_1h_all if b["close_time"] < now_ms]
    if len(btc_closed) < 6:
        log_line("[WARN] Insufficient closed BTC 1h candles -> skipping cycle.")
        return state

    btc_4h_chg = (btc_closed[-1]["close"] - btc_closed[-5]["close"]) / btc_closed[-5]["close"] * 100.0
    btc_trend = "UP" if btc_4h_chg >= 1.0 else ("DOWN" if btc_4h_chg <= -1.0 else "NONE")
    btc_price = float(ticker_map.get("BTCUSDT", {}).get("lastPrice", btc_closed[-1]["close"]))
    btc_ctx = {"trend": btc_trend, "chg_4h": round(btc_4h_chg, 2), "price": btc_price}
    state["btc_ctx"] = btc_ctx
    state["pool_size"] = len(pool)
    state["pool_top10"] = [p["symbol"] for p in pool[:10]]

    # Precompute BTC 48h hourly returns keyed by open_time
    btc_ret_map = {}
    for i in range(1, len(btc_closed)):
        pc = btc_closed[i - 1]["close"]
        if pc > 0:
            btc_ret_map[btc_closed[i]["open_time"]] = (btc_closed[i]["close"] - pc) / pc

    events: List[Tuple[str, str]] = []
    ts_short = cst_now().strftime("%Y-%m-%d %H:%M")
    state.setdefault("signal_ledger", [])
    state.setdefault("param_changelog", [])

    def _update_ledger(signal_id: Optional[str], **fields) -> None:
        if not signal_id:
            return
        for row in reversed(state["signal_ledger"]):
            if row.get("signal_id") == signal_id:
                row.update(fields)
                return

    # ==========================================================================
    # PHASE A: Run #4 Signal Source (1. Exits -> 2. Circuit Breaker -> 3. Scan & Open)
    # ==========================================================================
    s4 = state["sim4"]
    for sym in list(s4["positions"].keys()):
        pos = s4["positions"][sym]
        if sym in ticker_map:
            pos["last_price"] = float(ticker_map[sym]["lastPrice"])
            pos["price_updated_at"] = cst_str(now_epoch)
        try:
            k15 = fetch_klines(sym, "15m", limit=1000, start_time_ms=int(pos["opened_epoch"]) * 1000)
        except RateLimitError as e:
            log_line(f"[RATE LIMIT] #4 exit check {sym}: {e}")
            break
        ex = check_position_exit(pos, k15)
        if ex:
            gross, fee_out, pnl = calc_close_pnl(pos["side"], pos["entry"], ex["exit_price"], pos["notional"])
            s4["cash"] += gross - fee_out
            s4["day_realized"] = round(s4["day_realized"] + pnl, 4)
            s4["stats"]["closed_trades"] += 1
            s4["stats"]["net_pnl"] = round(s4["stats"]["net_pnl"] + pnl, 2)
            if pnl > 0:
                s4["stats"]["wins"] += 1
                s4["stats"]["gross_win"] = round(s4["stats"]["gross_win"] + pnl, 2)
            else:
                s4["stats"]["losses"] += 1
                s4["stats"]["gross_loss"] = round(s4["stats"]["gross_loss"] + abs(pnl), 2)
            s4["cooldowns"][sym] = now_epoch + 3600  # 1h cooldown
            review = build_chinese_review("sim4", pos, ex, pnl, btc_ctx)
            close_ts_str = cst_str(ex["exit_epoch"])
            append_trade_jsonl({
                "book": "sim4", "limit_fill": False, "signal_id": pos.get("signal_id", ""),
                "symbol": sym, "side": pos["side"],
                "tier": pos["tier"], "notional": pos["notional"], "risk": pos["risk"],
                "entry": pos["entry"],
                "exit": ex["exit_price"], "reason": ex["reason"], "pnl": pnl,
                "fee_in": pos["fee_in"], "fee_out": round(fee_out, 4),
                "opened_at": pos["opened_at"], "closed_at": close_ts_str,
                "hold_min": ex["hold_min"], "mfe_pct": ex["mfe_pct"], "mae_pct": ex["mae_pct"],
                "entry_ctx": pos.get("entry_ctx", {}), "review": review,
            })
            state["recent_reviews"] = (state.get("recent_reviews", []) + [review])[-30:]
            events.append((close_ts_str[:16], f"#4 平仓 {sym} {pos['side']} {ex['reason']} pnl=${pnl:+.2f}"))
            del s4["positions"][sym]

    # #4 Circuit Breaker (-3% daily realized)
    if s4["day_start_equity"] > 0 and s4["day_realized"] <= -0.03 * s4["day_start_equity"]:
        if not s4["halted_day"]:
            events.append((ts_short, f"#4 触发日亏 -3% 熔断 (当日已实现 ${s4['day_realized']:+.2f})"))
        s4["halted_day"] = True

    # #4 Scan signals (max 1 entry per cycle in volume-descending order)
    if not stop_new and not s4["halted_day"] and len(s4["positions"]) < 4 and s4["entries_today"] < 20:
        for item in pool:
            sym = item["symbol"]
            if sym in s4["positions"]:
                continue
            if now_epoch < int(s4["cooldowns"].get(sym, 0)):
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

            # Fetch 15m only if 1h threshold passed (saves API quota!)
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

            # Section 3.3 BTC Trend Gate
            corr_val: Optional[float] = 1.0 if sym == "BTCUSDT" else None
            if not item["is_extra"]:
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
                if counter_btc:
                    if corr_val is None or corr_val >= 0.5:
                        continue  # fail-safe block

            # Section 3.4 Cost Gate
            atr_pct = calc_1h_atr_pct(k1h, period=14)
            rt_cost = get_rt_cost_pct(sym)
            cost_ratio = (atr_pct / rt_cost) if (atr_pct is not None and rt_cost > 0) else 0.0
            if not item["is_extra"]:
                if atr_pct is None or cost_ratio < 3.0:
                    continue

            # All filters passed -> Open #4 position IMMEDIATELY & place #6 counter-limit!
            entry_px = item["last_price"]
            tier = item["tier"]
            notional = 125.0 if tier == "wild" else 250.0
            risk = 2.5 if tier == "wild" else 5.0
            sl4 = entry_px * (0.98 if sig_side == "LONG" else 1.02)
            tp4 = entry_px * (1.04 if sig_side == "LONG" else 0.96)
            fee_in = notional * FEE_RATE_PER_SIDE

            entry_ctx = {
                "chg_1h": round(chg_1h, 2),
                "chg_15m": round(chg_15m, 2),
                "btc_4h": round(btc_4h_chg, 2),
                "btc_trend": btc_trend,
                "btc_price": btc_price,
                "btc_corr": round(corr_val, 3) if isinstance(corr_val, float) else None,
                "atr_pct": round(atr_pct, 2) if atr_pct is not None else 0.0,
                "cost_ratio": round(cost_ratio, 2),
                "is_extra": item["is_extra"],
            }

            signal_id = f"{sym}_{now_epoch}"
            s4["cash"] -= fee_in
            s4["entries_today"] += 1
            s4["positions"][sym] = {
                "signal_id": signal_id,
                "symbol": sym, "side": sig_side, "entry": entry_px, "last_price": entry_px,
                "price_updated_at": cst_str(now_epoch),
                "notional": notional, "sl": sl4, "tp": tp4, "risk": risk, "tier": tier,
                "fee_in": round(fee_in, 4), "opened_at": cst_str(now_epoch),
                "opened_epoch": now_epoch, "entry_ctx": entry_ctx,
            }

            # Section 4.1: Immediately give #6 a counter-limit order (unrestricted by #6 own caps)
            pend = build_sim6_pending_order(sig_side, entry_px, sym, notional, risk, tier, now_epoch, entry_ctx)
            pend["signal_id"] = signal_id
            pend["last_price"] = entry_px
            state["sim6"]["pending_orders"].append(pend)
            state["sim6"]["stats"]["orders_placed"] += 1
            state["signal_ledger"] = (state["signal_ledger"] + [{
                "signal_id": signal_id,
                "signal_time": cst_str(now_epoch),
                "signal_epoch": now_epoch,
                "symbol": sym,
                "sim4_side": sig_side,
                "sim4_entry": entry_px,
                "sim6_side": pend["side"],
                "sim6_limit": pend["limit"],
                "notional": notional,
                "risk": risk,
                "tier": tier,
                "status": "PENDING",
                "fill_time": "",
                "fill_epoch": None,
                "detected_fill_time": "",
                "fill_price": None,
                "tp": None,
                "sl": None,
                "close_time": "",
                "exit_price": None,
                "exit_reason": "",
                "pnl": None,
                "fee_in": None,
                "fee_out": None,
                "hold_min": None,
                "mfe_pct": None,
                "mae_pct": None,
                "entry_ctx": entry_ctx,
            }])[-200:]

            events.append((
                cst_str(now_epoch)[:16],
                f"#4 开仓 {sym} {sig_side}@{entry_px:.4f} -> #6 挂反向{pend['side']}限价@{pend['limit']:.4f} (30m有效)",
            ))
            break  # Max 1 #4 open per cycle!

    # ==========================================================================
    # PHASE B: Run #6 Counter-Limit (1. Exits -> 2. Pending Fills/Expiries + Immediate Exit Check)
    # ==========================================================================
    s6 = state["sim6"]

    def _try_close_sim6_position(pkey: str, pos: Dict) -> bool:
        sym_p = pos["symbol"]
        try:
            k15_ex = fetch_klines(sym_p, "15m", limit=1000, start_time_ms=int(pos["opened_epoch"]) * 1000)
        except RateLimitError as e:
            log_line(f"[RATE LIMIT] #6 exit check {sym_p}: {e}")
            return False
        ex = check_position_exit(pos, k15_ex)
        if not ex:
            return False
        gross, fee_out, pnl = calc_close_pnl(pos["side"], pos["entry"], ex["exit_price"], pos["notional"])
        s6["cash"] += gross - fee_out
        s6["day_realized"] = round(s6["day_realized"] + pnl, 4)
        s6["stats"]["closed_trades"] += 1
        s6["stats"]["net_pnl"] = round(s6["stats"]["net_pnl"] + pnl, 2)
        if pnl > 0:
            s6["stats"]["wins"] += 1
            s6["stats"]["gross_win"] = round(s6["stats"]["gross_win"] + pnl, 2)
        else:
            s6["stats"]["losses"] += 1
            s6["stats"]["gross_loss"] = round(s6["stats"]["gross_loss"] + abs(pnl), 2)
        review = build_chinese_review("sim6", pos, ex, pnl, btc_ctx)
        close_ts_str = cst_str(ex["exit_epoch"])
        append_trade_jsonl({
            "book": "sim6", "limit_fill": True, "signal_id": pos.get("signal_id", ""),
            "symbol": sym_p, "side": pos["side"],
            "tier": pos["tier"], "notional": pos["notional"], "risk": pos["risk"],
            "entry": pos["entry"],
            "exit": ex["exit_price"], "reason": ex["reason"], "pnl": pnl,
            "fee_in": pos["fee_in"], "fee_out": round(fee_out, 4),
            "opened_at": pos["opened_at"], "closed_at": close_ts_str,
            "hold_min": ex["hold_min"], "mfe_pct": ex["mfe_pct"], "mae_pct": ex["mae_pct"],
            "fill_window": pos.get("fill_window", "15m_legacy"),
            "entry_ctx": pos.get("entry_ctx", {}), "review": review,
        })
        _update_ledger(
            pos.get("signal_id"),
            status="CLOSED",
            close_time=close_ts_str,
            exit_price=ex["exit_price"],
            exit_reason=ex["reason"],
            pnl=pnl,
            fee_out=round(fee_out, 4),
            hold_min=ex["hold_min"],
            mfe_pct=ex["mfe_pct"],
            mae_pct=ex["mae_pct"],
        )
        state["recent_reviews"] = (state.get("recent_reviews", []) + [review])[-30:]
        events.append((close_ts_str[:16], f"#6 平仓 {sym_p} {pos['side']} {ex['reason']} pnl=${pnl:+.2f}"))
        m7 = compute_sim6_section7_metrics(state)
        _send_tg_safe(
            f"⚡ Muse #6 反向限价平仓 | {sym_p} {pos['side']} {'止盈' if ex['reason']=='TP' else '止损'} ${pnl:+.2f}",
            review + f"\n样本进度: {m7['orders_filled']}/30成交 (已平{m7['closed_sample']}笔: {m7['wins']}胜{m7['losses']}负, 净${m7['net_pnl']:+.2f}, PF {m7['profit_factor']})",
        )
        del s6["positions"][pkey]
        return True

    for pkey in list(s6["positions"].keys()):
        pos = s6["positions"][pkey]
        sym = pos["symbol"]
        if sym in ticker_map:
            pos["last_price"] = float(ticker_map[sym]["lastPrice"])
            pos["price_updated_at"] = cst_str(now_epoch)
        _try_close_sim6_position(pkey, pos)

    # Check #6 pending orders using STRICT POST-SIGNAL 1m klines (zero lookahead!)
    still_pending = []
    for order in s6.get("pending_orders", []):
        sym = order["symbol"]
        if sym in ticker_map:
            order["last_price"] = float(ticker_map[sym]["lastPrice"])
        try:
            k_1m = fetch_klines(sym, "1m", limit=45, start_time_ms=int(order["placed_epoch"]) * 1000)
        except RateLimitError as e:
            log_line(f"[RATE LIMIT] #6 pending check {sym}: {e}")
            still_pending.append(order)
            continue
        except Exception:
            still_pending.append(order)
            continue

        status, fill_epoch = check_limit_fill(order, k_1m, now_epoch, strict_after_signal=True)
        if status == "FILLED" and fill_epoch is not None:
            limit_px = float(order["limit"])
            tp6, sl6 = compute_sim6_tp_sl(order["side"], limit_px)
            fee_in = float(order["notional"]) * FEE_RATE_PER_SIDE
            s6["cash"] -= fee_in
            s6["stats"]["orders_filled"] += 1
            pkey = f"{sym}#{fill_epoch}"
            while pkey in s6["positions"]:
                pkey += "_2"
            last_px = float(ticker_map.get(sym, {}).get("lastPrice", limit_px))
            fill_ts_str = cst_str(fill_epoch)
            detect_ts_str = cst_str(now_epoch)
            delta_min = round((fill_epoch - int(order["placed_epoch"])) / 60.0, 1)
            new_pos = {
                "signal_id": order.get("signal_id", ""),
                "symbol": sym, "side": order["side"], "entry": limit_px, "last_price": last_px,
                "price_updated_at": detect_ts_str,
                "notional": order["notional"], "sl": sl6, "tp": tp6, "risk": order["risk"],
                "tier": order["tier"], "fee_in": round(fee_in, 4),
                "opened_at": fill_ts_str, "opened_epoch": fill_epoch,
                "detected_at": detect_ts_str,
                "fill_window": "1m_post_signal",
                "fill_minus_signal_min": delta_min,
                "entry_ctx": order.get("entry_ctx", {}), "limit_fill": True,
            }
            s6["positions"][pkey] = new_pos
            _update_ledger(
                order.get("signal_id"),
                status="FILLED",
                fill_time=fill_ts_str,
                fill_epoch=fill_epoch,
                detected_fill_time=detect_ts_str,
                fill_window="1m_post_signal",
                fill_minus_signal_min=delta_min,
                fill_price=limit_px,
                tp=tp6,
                sl=sl6,
                fee_in=round(fee_in, 4),
            )
            events.append((
                fill_ts_str[:16],
                f"#6 限价成交 {sym} {order['side']}@{limit_px:.4f} (TP:{tp6:.4f} SL:{sl6:.4f}｜+{delta_min}m｜巡检 {detect_ts_str[11:16]})",
            ))
            _send_tg_safe(
                f"⚡ Muse #6 反向限价成交 | {sym} {order['side']}",
                f"挂单成交价: {limit_px:.4f} (原#4进场 {order['signal_entry']:.4f})\n成交时间: {fill_ts_str} (信号+{delta_min}m, 1m路径)\nTP(+1.5%): {tp6:.4f} | SL(-2%): {sl6:.4f} | 名义: ${order['notional']:.0f}",
            )
            # P1 #9: If cron was delayed >=15m after fill, immediately check exit in same cycle
            if now_epoch - fill_epoch >= 900:
                _try_close_sim6_position(pkey, new_pos)
        elif status == "EXPIRED":
            s6["stats"]["orders_expired"] += 1
            _update_ledger(order.get("signal_id"), status="EXPIRED")
            events.append((ts_short, f"#6 挂单过期跳过 {sym} {order['side']}@{order['limit']:.4f}"))
        else:
            still_pending.append(order)
    s6["pending_orders"] = still_pending

    # Record equity snapshots (keep last 400 points)
    eq4 = round(mark_to_market_equity(s4), 2)
    eq6 = round(mark_to_market_equity(s6), 2)
    s4["equity_curve"] = (s4.get("equity_curve", []) + [{"ts": ts_short, "eq": eq4}])[-400:]
    s6["equity_curve"] = (s6.get("equity_curve", []) + [{"ts": ts_short, "eq": eq6}])[-400:]

    if events:
        for ev_ts, ev_msg in events:
            log_line(ev_msg)
        state["recent_events"] = (state.get("recent_events", []) + [f"[{ev_ts}] {ev_msg}" for ev_ts, ev_msg in events])[-60:]
    else:
        log_line(
            f"[HEARTBEAT] #4 eq=${eq4:.2f} pos={len(s4['positions'])} | "
            f"#6 eq=${eq6:.2f} pos={len(s6['positions'])} pend={len(s6['pending_orders'])} | "
            f"BTC4h={btc_4h_chg:+.2f}%({btc_trend}) pool={len(pool)}"
        )

    # Daily CST 08:00+ summary digest for #4 & #6
    if notify_now or (now_dt.hour >= 8 and state.get("last_digest_day") != today_cst):
        m7 = compute_sim6_section7_metrics(state)
        msg = (
            f"⚡ <b>Muse #6 反向限价</b> (进度 {m7['closed_sample']}/30，截止 {EVAL_DEADLINE_CST})\n"
            f"• 权益 <code>${eq6:.2f}</code> ｜ 当日 <code>${s6['day_realized']:+.2f}</code> ｜ 持仓 {len(s6['positions'])} ｜ 挂单 {len(s6['pending_orders'])}\n"
            f"• 挂/成/过: {m7['orders_placed']}/{m7['orders_filled']}/{m7['orders_expired']} (成交率 {m7['fill_rate_pct']}%)\n"
            f"• 样本: {m7['closed_sample']}笔 ({m7['wins']}胜{m7['losses']}负, 胜率 {m7['win_rate_pct']}%) ｜ 净 <b>${m7['net_pnl']:+.2f}</b> ｜ 期望 ${m7['expectancy_u']:+.2f} ｜ PF {m7['profit_factor']}\n\n"
            f"📌 <b>#4 动量信号源(对照)</b>：权益 <code>${eq4:.2f}</code> ｜ 当日 <code>${s4['day_realized']:+.2f}</code> ｜ 持仓 {len(s4['positions'])}/4"
        )
        _send_tg_safe("⚡ Muse #6 vs #4 每日对照汇总", msg, html_body=msg)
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
    p = argparse.ArgumentParser(description="Muse #6 Counter-Limit Paper Trader (Exact Frozen Spec)")
    p.add_argument("--once", action="store_true")
    p.add_argument("--reset", action="store_true")
    p.add_argument("--notify-now", action="store_true")
    args = p.parse_args()

    if args.reset and os.path.exists(SIM46_STATE_FILE):
        os.remove(SIM46_STATE_FILE)
        log_line("Reset Muse #4/#6 virtual state.")

    state = load_state()
    run_cycle(state, notify_now=args.notify_now)


if __name__ == "__main__":
    main()
