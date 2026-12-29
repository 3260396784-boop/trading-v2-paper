"""
Multi-Market Live Virtual Paper Trading Engine (模拟盘 #6: 币安合约 + 美股 + 港股).

Runs 3 independent virtual sleeves simultaneously using live public market data:
1. crypto (Binance):  $1,400 virtual USDT, 5x isolated cap, taker 0.05%/side, tiered SL slip, Long+Short
2. us     (US Stock): $1,400 virtual USD,  1x cash, comm+spread 0.02%/side, SL slip 0.10%, Long-only
3. hk     (HK Stock): $1,400 virtual USD-eq, 1x cash, stamp+comm 0.13%/side, SL slip 0.15%, Long-only

Strategy: Pre-Registered Experiment #43 (20-bar Donchian breakout + ATR(14) volatility-normalized
sizing "以损定仓" + 3x ATR Chandelier trailing stop, NO fixed TP cap).

Safety rails:
- #26 Data Freeze protection per symbol
- Daily -3% sleeve circuit breaker
- Physical STOP / KILL file brakes
- Persistent JSON state (state/paper_state.json), trade journal (state/trades.csv), equity log (state/equity.csv)

Usage:
    python -u paper_trader.py --once                # Run one live scan/update across Crypto+US+HK
    python -u paper_trader.py --daemon --poll 300   # Run continuously every 5 minutes
    python -u paper_trader.py --status              # Display saved virtual account dashboard
    python -u paper_trader.py --reset --once        # Reset all sleeves to $1,400 and scan
"""

import argparse
import concurrent.futures
import csv
import json
import os
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

from backtest_43 import make_market_config
from binance_client import BinancePublicClient, check_data_freeze
from dashboard_gen import write_rich_dashboard_md, write_web_console_html
from risk_guard import compute_sleeve_open_risk, pre_trade_risk_check
from equity_client import (
    DEFAULT_HK_UNIVERSE,
    DEFAULT_US_UNIVERSE,
    HK_NAMES,
    YahooEquityClient,
    check_equity_data_freeze,
)
from strategy_43 import (
    DEFAULT_UNIVERSE,
    StrategyConfig,
    compute_atr,
    compute_ema,
    compute_position_size,
    evaluate_entry_signal,
    get_sl_slippage,
    update_trailing_stop,
)


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_DIR = os.path.join(BASE_DIR, "state")
STATE_FILE = os.path.join(STATE_DIR, "paper_state.json")
TRADES_CSV = os.path.join(STATE_DIR, "trades.csv")
EQUITY_CSV = os.path.join(STATE_DIR, "equity.csv")
DASHBOARD_MD = os.path.join(STATE_DIR, "DASHBOARD.md")
WEB_CONSOLE_HTML = os.path.join(BASE_DIR, "docs", "index.html")
TRADE_REVIEWS_MD = os.path.join(STATE_DIR, "TRADE_REVIEWS.md")
LOG_FILE = os.path.join(STATE_DIR, "paper.log")
STOP_FILE = os.path.join(BASE_DIR, "STOP")
KILL_FILE = os.path.join(BASE_DIR, "KILL")


def _esc_html(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def send_notification(title: str, body: str, html_body: Optional[str] = None) -> None:
    """Phone notification via Telegram (HTML rich formatting) or generic JSON Webhook."""
    import urllib.request

    tg_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    tg_chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if tg_token and tg_chat:
        try:
            url = f"https://api.telegram.org/bot{tg_token}/sendMessage"
            if html_body:
                text = f"<b>{_esc_html(title)}</b>\n\n{html_body}"
                data_obj = {
                    "chat_id": tg_chat,
                    "text": text,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                }
            else:
                text = f"<b>{_esc_html(title)}</b>\n\n{_esc_html(body)}"
                data_obj = {
                    "chat_id": tg_chat,
                    "text": text,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                }
            payload = json.dumps(data_obj).encode("utf-8")
            req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=10).read()
        except Exception as exc:
            log_line(f"[WARN] Telegram notify failed: {exc}")

    webhook = os.environ.get("WEBHOOK_URL", "").strip()
    if webhook:
        try:
            if "feishu" in webhook or "larksuite" in webhook:
                data = {"msg_type": "text", "content": {"text": f"{title}\n{body}"}}
            elif "dingtalk" in webhook:
                data = {"msgtype": "text", "text": {"content": f"{title}\n{body}"}}
            else:
                data = {"content": f"**{title}**\n{body}"}
            payload = json.dumps(data).encode("utf-8")
            req = urllib.request.Request(webhook, data=payload, headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=10).read()
        except Exception as exc:
            log_line(f"[WARN] Webhook notify failed: {exc}")


def write_dashboard_md(state: Dict) -> None:
    """Render both rich Markdown (state/DASHBOARD.md) and dark-mode Web Console (docs/index.html)."""
    write_rich_dashboard_md(state, DASHBOARD_MD)
    write_web_console_html(state, EQUITY_CSV, TRADES_CSV, WEB_CONSOLE_HTML)


def append_trade_review(
    state: Dict,
    market: str,
    sleeve: Dict,
    pos: Dict,
    exit_price: float,
    gross_pnl: float,
    total_fees: float,
    net_pnl: float,
    r_mult: float,
    reason_tag: str,
    now_ms: int,
) -> str:
    """Write a structured Chinese post-mortem summary for every completed trade."""
    os.makedirs(STATE_DIR, exist_ok=True)
    trade_no = sum(s["closed_trades"] for s in state["sleeves"].values())
    hold_hours = max(0.0, (now_ms - pos.get("entry_bar_ts", now_ms)) / 3_600_000.0)
    hold_days = hold_hours / 24.0
    total_cost = total_fees + pos.get("funding_paid", 0.0)

    # Diagnostic tags
    tags = []
    if r_mult >= 2.0:
        tags.append("右尾趋势吃肉 (+2R以上)")
    elif net_pnl > 0 and reason_tag == "TRAIL_STOP":
        tags.append("ATR移动止损锁利退出")
    elif net_pnl > 0:
        tags.append("小幅盈利")
    elif reason_tag == "INIT_STOP" and hold_days <= 2.5:
        tags.append("假突破快速打损（持仓<=2.5天）")
    elif reason_tag == "TRAIL_STOP" and net_pnl <= 0:
        tags.append("跟踪止损减亏离场")
    else:
        tags.append("常规初始止损")

    if gross_pnl > 0 and total_cost > gross_pnl * 0.30:
        tags.append("成本占比偏高(>毛利30%)")

    # Max favorable excursion (MFE) in R
    stop_dist_unit = abs(pos["entry_price"] - pos["init_stop"])
    if stop_dist_unit > 0:
        if pos["side"] == "LONG":
            mfe_r = (pos.get("highest", pos["entry_price"]) - pos["entry_price"]) / stop_dist_unit
        else:
            mfe_r = (pos["entry_price"] - pos.get("lowest", pos["entry_price"])) / stop_dist_unit
    else:
        mfe_r = 0.0

    wr = (sleeve["wins"] / sleeve["closed_trades"] * 100.0) if sleeve["closed_trades"] > 0 else 0.0
    sym_label = HK_NAMES.get(pos["symbol"], pos["symbol"])
    sym_disp = f"{pos['symbol']}({sym_label})" if sym_label != pos["symbol"] else pos["symbol"]
    result_emoji = "盈利" if net_pnl > 0 else "亏损"

    summary = (
        f"### 第 #{trade_no} 笔平仓复盘 | [{market.upper()}] {sym_disp} {pos['side']} — {result_emoji} ${net_pnl:+.2f} ({r_mult:+.2f}R)\n"
        f"- **时间**：入场 `{pos['entry_time_str']}` → 平仓 `{utc_now_str()}`（约 {hold_days:.1f} 天）\n"
        f"- **价格与止损**：入场 `{pos['entry_price']:.4f}` → 出场 `{exit_price:.4f}` | 初始止损 `{pos['init_stop']:.4f}` → 触发止损 `{pos['stop_price']:.4f}`（原因：`{reason_tag}`）\n"
        f"- **盈亏拆解**：毛盈亏 `${gross_pnl:+.2f}` | 手续费 `${total_fees:.2f}` | 资金费 `${pos.get('funding_paid', 0.0):.2f}` | **净盈亏 `${net_pnl:+.2f}` ({r_mult:+.2f}R)** | 盘中最大浮盈(MFE)：`+{mfe_r:.2f}R`\n"
        f"- **复盘诊断**：{'；'.join(tags)}\n"
        f"- **[{market.upper()}] 子账户最新统计**：累计 {sleeve['closed_trades']} 笔（{sleeve['wins']}胜 {sleeve['losses']}负，胜率 {wr:.1f}%）| 累计净盈亏 `${sleeve['realized_pnl']:+.2f}` | 当前可用现金 `${sleeve['cash_equity']:.2f}`"
    )

    header_needed = not os.path.exists(TRADE_REVIEWS_MD)
    with open(TRADE_REVIEWS_MD, "a", encoding="utf-8") as f:
        if header_needed:
            f.write("# 模拟盘 #6 逐笔交易复盘日志\n\n> 每笔平仓自动生成结构化复盘总结，规律攒满样本后再预登记回测，绝不凭单笔拍脑袋改策略。\n\n")
        f.write(summary + "\n\n---\n\n")

    recent = state.setdefault("recent_reviews", [])
    recent.append(summary)
    state["recent_reviews"] = recent[-20:]
    return summary


def utc_now_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def log_line(msg: str) -> None:
    os.makedirs(STATE_DIR, exist_ok=True)
    line = f"[{utc_now_str()}] {msg}"
    print(line, flush=True)
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def init_sleeve(market: str, interval: str, initial_equity: float = 1400.0) -> Dict:
    return {
        "market": market,
        "interval": interval,
        "initial_equity": initial_equity,
        "cash_equity": initial_equity,
        "day_id": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "day_start_equity": initial_equity,
        "halted_today": False,
        "last_funding_ts_ms": 0,
        "closed_trades": 0,
        "wins": 0,
        "losses": 0,
        "realized_pnl": 0.0,
        "total_fees": 0.0,
        "total_funding": 0.0,
        "positions": {},
        "last_processed_bar": {},
        "scan": [],
        "source": None,
    }


def init_state(crypto_interval: str = "1d") -> Dict:
    return {
        "paper_id": "Paper #6 (Multi-Market Virtual: Binance Crypto + US Stocks + HK Stocks)",
        "created_at": utc_now_str(),
        "cycles": 0,
        "sleeves": {
            "crypto": init_sleeve("crypto", crypto_interval, 1400.0),
            "us": init_sleeve("us", "1d", 1400.0),
            "hk": init_sleeve("hk", "1d", 1400.0),
        },
        "last_updated": utc_now_str(),
    }


def load_state(crypto_interval: str = "1d") -> Dict:
    os.makedirs(STATE_DIR, exist_ok=True)
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            st = json.load(f)
        if "sleeves" in st:
            return st
    st = init_state(crypto_interval)
    save_state(st)
    return st


def save_state(state: Dict) -> None:
    os.makedirs(STATE_DIR, exist_ok=True)
    state["last_updated"] = utc_now_str()
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)
    os.replace(tmp, STATE_FILE)


def append_trade_csv(row: Dict) -> None:
    exists = os.path.exists(TRADES_CSV)
    fields = [
        "closed_at",
        "market",
        "symbol",
        "side",
        "entry_time",
        "entry_price",
        "exit_price",
        "qty",
        "notional",
        "planned_risk",
        "gross_pnl",
        "fees",
        "funding",
        "net_pnl",
        "r_multiple",
        "exit_reason",
    ]
    with open(TRADES_CSV, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        if not exists:
            w.writeheader()
        w.writerow(row)


def append_equity_csv(ts_str: str, market: str, cash_eq: float, total_eq: float, open_cnt: int) -> None:
    exists = os.path.exists(EQUITY_CSV)
    with open(EQUITY_CSV, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if not exists:
            w.writerow(["timestamp_utc", "market", "cash_equity", "total_equity", "open_positions"])
        w.writerow([ts_str, market, f"{cash_eq:.4f}", f"{total_eq:.4f}", open_cnt])


def _fetch_crypto_live(client: BinancePublicClient, symbols: List[str], interval: str) -> Dict[str, Tuple[List[Dict], float]]:
    out = {}

    def _one(sym: str):
        candles = client.get_klines(sym, interval=interval, limit=120)
        px = candles[-1]["close"]
        return sym, candles, px

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        for f in concurrent.futures.as_completed([ex.submit(_one, s) for s in symbols]):
            try:
                sym, candles, px = f.result()
                if len(candles) >= 30:
                    out[sym] = (candles, px)
            except Exception as exc:
                log_line(f"[WARN] crypto live fetch err: {exc}")
    return out


def _fetch_equity_live(client: YahooEquityClient, symbols: List[str]) -> Dict[str, Tuple[List[Dict], float]]:
    out = {}

    def _one(sym: str):
        candles, meta = client.get_candles_and_meta(sym, interval="1d", range_str="6mo")
        px = float(meta.get("regularMarketPrice") or candles[-1]["close"])
        return sym, candles, px

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        for f in concurrent.futures.as_completed([ex.submit(_one, s) for s in symbols]):
            try:
                sym, candles, px = f.result()
                if len(candles) >= 30:
                    out[sym] = (candles, px)
            except Exception as exc:
                log_line(f"[WARN] equity live fetch err: {exc}")
    return out


LEADER_BY_MARKET = {
    "crypto": "BTCUSDT",
    "us": "SPY",
    "hk": "2800.HK",
}
EARNINGS_BLACKOUT_DAYS = 3  # Block new equity entries <= 3 days before earnings


def days_until_date(date_str: str, now_ms: int) -> Optional[int]:
    if not date_str:
        return None
    try:
        target = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        today = datetime.fromtimestamp(now_ms / 1000.0, tz=timezone.utc).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        return (target - today).days
    except Exception:
        return None


def compute_leader_regime(market: str, live_map: Dict[str, Tuple[List[Dict], float]], ema_period: int = 50) -> Dict:
    """#43b2 Macro Leader EMA(50) Regime Filter (strictly on latest closed daily bar)."""
    leader = LEADER_BY_MARKET.get(market)
    if not leader or leader not in live_map:
        return {"leader": leader or "-", "regime": None, "close": 0.0, "ema50": 0.0}
    candles, _ = live_map[leader]
    closed = candles[:-1]
    if len(closed) < ema_period + 2:
        return {"leader": leader, "regime": None, "close": 0.0, "ema50": 0.0}
    closes = [c["close"] for c in closed]
    emas = compute_ema(closes, ema_period)
    em = emas[-1]
    if em is None:
        return {"leader": leader, "regime": None, "close": 0.0, "ema50": 0.0}
    last_close = closes[-1]
    regime = "BULL" if last_close > em else "BEAR"
    return {"leader": leader, "regime": regime, "close": last_close, "ema50": em}


def process_sleeve(
    state: Dict,
    market: str,
    sleeve: Dict,
    cfg: StrategyConfig,
    live_map: Dict[str, Tuple[List[Dict], float]],
    now_ms: int,
    stop_new_entries: bool,
) -> None:
    today_str = datetime.fromtimestamp(now_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")
    if sleeve["day_id"] != today_str:
        sleeve["day_id"] = today_str
        sleeve["day_start_equity"] = sleeve["cash_equity"]
        sleeve["halted_today"] = False

    # #43b2 Macro Leader EMA(50) Regime Filter
    regime_info = compute_leader_regime(market, live_map, ema_period=50)
    sleeve["regime_info"] = regime_info
    leader_regime = regime_info.get("regime")
    log_line(
        f"[REGIME #43b2 {market.upper()}] {regime_info['leader']}={leader_regime} "
        f"(close={regime_info['close']:.2f}, EMA50={regime_info['ema50']:.2f})"
    )

    apply_funding = False
    if market == "crypto" and cfg.funding_per_8h > 0:
        bucket = now_ms // (8 * 3600 * 1000)
        prev_bucket = sleeve.get("last_funding_ts_ms", 0) // (8 * 3600 * 1000)
        apply_funding = sleeve.get("last_funding_ts_ms", 0) > 0 and bucket > prev_bucket
        sleeve["last_funding_ts_ms"] = now_ms

    scan_rows = []
    unrealized_total = 0.0

    for sym in sorted(live_map.keys()):
        candles, live_price = live_map[sym]
        if market == "crypto":
            frozen, reason = check_data_freeze(candles, now_ms, max_stale_sec=7200)
            closed_candles = candles[:-1]
            forming = candles[-1]
        else:
            frozen, reason = check_equity_data_freeze(candles, now_ms, max_stale_days=6)
            # For equities, if last bar is today's ongoing session vs completed day, use prior bar as closed for signal
            closed_candles = candles[:-1]
            forming = candles[-1]

        if frozen or len(closed_candles) < 25:
            log_line(f"[FREEZE #26] {market}/{sym}: {reason}")
            continue

        last_closed = closed_candles[-1]
        last_closed_ts = last_closed["open_time"]
        atrs = compute_atr(closed_candles, cfg.atr_period)
        closes = [c["close"] for c in closed_candles]
        emas = compute_ema(closes, cfg.ema_period) if cfg.use_ema_filter else None
        cur_atr = atrs[-1]
        if cur_atr is None or cur_atr <= 0:
            continue

        # 1. Manage existing open position
        if sym in sleeve["positions"]:
            pos = sleeve["positions"][sym]
            if apply_funding:
                f_cost = pos["notional"] * cfg.funding_per_8h
                pos["funding_paid"] += f_cost
                sleeve["cash_equity"] -= f_cost
                sleeve["total_funding"] += f_cost

            stop = pos["stop_price"]
            triggered = False
            trigger_ref = stop
            if pos["side"] == "LONG":
                if live_price <= stop or forming["low"] <= stop:
                    triggered = True
                    trigger_ref = min(live_price, stop)
            else:
                if live_price >= stop or forming["high"] >= stop:
                    triggered = True
                    trigger_ref = max(live_price, stop)

            if triggered:
                sl_slip = get_sl_slippage(sym, cfg)
                exit_price = (
                    trigger_ref * (1.0 - sl_slip)
                    if pos["side"] == "LONG"
                    else trigger_ref * (1.0 + sl_slip)
                )
                exit_notional = pos["qty"] * exit_price
                exit_fee = exit_notional * cfg.taker_fee_rate
                gross_pnl = (
                    (exit_price - pos["entry_price"]) * pos["qty"]
                    if pos["side"] == "LONG"
                    else (pos["entry_price"] - exit_price) * pos["qty"]
                )
                sleeve["cash_equity"] += gross_pnl - exit_fee
                total_fees = pos["entry_fee"] + exit_fee
                sleeve["total_fees"] += exit_fee
                net_pnl = gross_pnl - total_fees - pos["funding_paid"]
                sleeve["realized_pnl"] += net_pnl
                sleeve["closed_trades"] += 1
                if net_pnl > 0:
                    sleeve["wins"] += 1
                else:
                    sleeve["losses"] += 1
                r_mult = net_pnl / pos["planned_risk"] if pos["planned_risk"] > 0 else 0.0
                reason_tag = "TRAIL_STOP" if (
                    (pos["side"] == "LONG" and stop > pos["init_stop"])
                    or (pos["side"] == "SHORT" and stop < pos["init_stop"])
                ) else "INIT_STOP"

                append_trade_csv(
                    {
                        "closed_at": utc_now_str(),
                        "market": market,
                        "symbol": sym,
                        "side": pos["side"],
                        "entry_time": pos["entry_time_str"],
                        "entry_price": f"{pos['entry_price']:.6f}",
                        "exit_price": f"{exit_price:.6f}",
                        "qty": f"{pos['qty']:.6f}",
                        "notional": f"{pos['notional']:.2f}",
                        "planned_risk": f"{pos['planned_risk']:.2f}",
                        "gross_pnl": f"{gross_pnl:.4f}",
                        "fees": f"{total_fees:.4f}",
                        "funding": f"{pos['funding_paid']:.4f}",
                        "net_pnl": f"{net_pnl:.4f}",
                        "r_multiple": f"{r_mult:.3f}",
                        "exit_reason": reason_tag,
                    }
                )
                log_line(
                    f"[CLOSE {market.upper()}] {sym} {pos['side']} @ {exit_price:.4f} ({reason_tag}) | "
                    f"Net: ${net_pnl:+.2f} ({r_mult:+.2f}R)"
                )
                review_md = append_trade_review(
                    state, market, sleeve, pos, exit_price, gross_pnl, total_fees, net_pnl, r_mult, reason_tag, now_ms
                )
                log_line("\n" + review_md)
                send_notification(
                    f"[Paper #6 平仓总结] {market.upper()} {sym} {pos['side']} {net_pnl:+.2f}U ({r_mult:+.2f}R)",
                    review_md,
                )
                del sleeve["positions"][sym]
            else:
                if sleeve["last_processed_bar"].get(sym, 0) < last_closed_ts:
                    new_stop, new_h, new_l = update_trailing_stop(
                        pos["side"],
                        pos["stop_price"],
                        last_closed["high"],
                        last_closed["low"],
                        pos["highest"],
                        pos["lowest"],
                        cur_atr,
                        cfg,
                    )
                    if new_stop != pos["stop_price"]:
                        log_line(
                            f"[TRAIL {market.upper()}] {sym} {pos['side']} SL: "
                            f"{pos['stop_price']:.4f} -> {new_stop:.4f}"
                        )
                    pos["stop_price"] = new_stop
                    pos["highest"] = new_h
                    pos["lowest"] = new_l

                upnl = (
                    (live_price - pos["entry_price"]) * pos["qty"]
                    if pos["side"] == "LONG"
                    else (pos["entry_price"] - live_price) * pos["qty"]
                )
                pos["last_price"] = live_price
                pos["unrealized_pnl"] = upnl
                unrealized_total += upnl

        # 2. Check daily -3% circuit breaker
        cur_eq = sleeve["cash_equity"] + unrealized_total
        if (
            sleeve["day_start_equity"] > 0
            and (cur_eq - sleeve["day_start_equity"]) / sleeve["day_start_equity"] <= -cfg.daily_dd_limit_pct
        ):
            sleeve["halted_today"] = True

        # 3. Evaluate entry signal on latest closed bar + #43b2 Leader EMA50 Regime + Earnings Blackout gate
        idx = len(closed_candles) - 1
        raw_sig = evaluate_entry_signal(closed_candles, idx, atrs, emas, cfg)
        sig = raw_sig
        sig_label = "-"

        # Check upcoming earnings for US/HK stocks
        earnings_map = state.get("earnings_dates", {})
        ern_date = earnings_map.get(sym)
        ern_days = days_until_date(ern_date, now_ms) if ern_date else None
        in_earnings_blackout = ern_days is not None and 0 <= ern_days <= EARNINGS_BLACKOUT_DAYS
        if ern_date is not None and ern_days is not None and ern_days >= 0:
            ern_tag = f"⚠️{ern_date}(剩{ern_days}天)" if in_earnings_blackout else f"{ern_date}({ern_days}天)"
        else:
            ern_tag = "-"

        # Warn once via Telegram if an existing open equity position enters the <=3d earnings window
        if sym in sleeve["positions"] and in_earnings_blackout:
            pos = sleeve["positions"][sym]
            if pos.get("earnings_warned_date") != ern_date:
                pos["earnings_warned_date"] = ern_date
                warn_msg = (
                    f"{sym} ({market.upper()}) 距离财报日 {ern_date} 仅剩 {ern_days} 天！\n"
                    f"当前持仓 {pos['side']} 浮盈 ${pos.get('unrealized_pnl', 0.0):+.2f}，注意隔夜跳空风险。"
                )
                log_line(f"[EARNINGS WARN] {warn_msg}")
                send_notification(f"[Paper #6 财报跳空预警] {sym} 剩{ern_days}天", warn_msg)

        if raw_sig is not None:
            if in_earnings_blackout:
                sig = None
                sig_label = f"{raw_sig['side']}(财报避雷:{ern_days}d)"
            elif leader_regime is None:
                sig = None
                sig_label = f"{raw_sig['side']}(无大盘)"
            elif raw_sig["side"] == "LONG" and leader_regime != "BULL":
                sig = None
                sig_label = "LONG(逆大盘拦)"
            elif raw_sig["side"] == "SHORT" and leader_regime != "BEAR":
                sig = None
                sig_label = "SHORT(逆大盘拦)"
            else:
                sig_label = raw_sig["side"]

        lb_window = closed_candles[idx - cfg.entry_lookback : idx]
        hi_20 = max(b["high"] for b in lb_window)
        lo_20 = min(b["low"] for b in lb_window)

        prev_close = closed_candles[idx - 1]["close"] if idx >= 1 else closed_candles[idx]["close"]
        last_close = closed_candles[idx]["close"]
        bar_jump_pct = abs(last_close / prev_close - 1.0) * 100.0 if prev_close > 0 else 0.0
        atr_pct = round((cur_atr / live_price) * 100.0, 2) if live_price > 0 else 0.0
        live_vs_hi_pct = round((live_price / hi_20 - 1.0) * 100.0, 2) if hi_20 > 0 else 0.0
        live_vs_lo_pct = round((live_price / lo_20 - 1.0) * 100.0, 2) if lo_20 > 0 else 0.0
        close_vs_hi_pct = round((last_close / hi_20 - 1.0) * 100.0, 2) if hi_20 > 0 else 0.0
        close_vs_lo_pct = round((last_close / lo_20 - 1.0) * 100.0, 2) if lo_20 > 0 else 0.0

        # P0 #5: Extreme bad-data / split anomaly guard
        data_anomaly = (
            abs(live_vs_hi_pct) > 150.0
            or abs(live_vs_lo_pct) > 150.0
            or atr_pct > 45.0
            or bar_jump_pct > 100.0
        )
        if data_anomaly:
            sig = None
            sig_label = "⚠️数据异常(已拦截)"

        # #44 Dual-Speed 55-bar Donchian resonance indicator (pysystemtrade lesson)
        dual_55 = False
        if not data_anomaly and idx >= 56:
            w55 = closed_candles[idx - 55 : idx]
            hi_55 = max(b["high"] for b in w55)
            lo_55 = min(b["low"] for b in w55)
            if raw_sig is not None:
                if (raw_sig["side"] == "LONG" and last_close > hi_55) or (raw_sig["side"] == "SHORT" and last_close < lo_55):
                    dual_55 = True
                    if sig is not None:
                        sig_label = f"{raw_sig['side']}(20+55共振)"

        is_new_bar = sleeve["last_processed_bar"].get(sym, 0) < last_closed_ts

        # P0 #5: Signal vs live 20H/20L consistency self-check
        if not data_anomaly:
            bear_short_mode = (market == "crypto" and leader_regime == "BEAR")
            if sig_label.startswith("LONG") and live_vs_hi_pct < 0 and not is_new_bar:
                sig_label = "昨收LONG(今已回落)"
            elif sig_label.startswith("SHORT") and live_vs_lo_pct > 0 and not is_new_bar:
                sig_label = "昨收SHORT(今已反弹)"
            elif sig_label == "-":
                if bear_short_mode and live_vs_lo_pct < 0:
                    sig_label = "盘中破20L(待收盘)"
                elif not bear_short_mode and live_vs_hi_pct > 0:
                    sig_label = "盘中破20H(待收盘)"

        scan_rows.append(
            {
                "symbol": sym,
                "label": HK_NAMES.get(sym, sym),
                "price": live_price,
                "atr_pct": atr_pct,
                "hi_20": hi_20,
                "lo_20": lo_20,
                "vs_hi_pct": live_vs_hi_pct,
                "vs_lo_pct": live_vs_lo_pct,
                "close_vs_hi_pct": close_vs_hi_pct,
                "close_vs_lo_pct": close_vs_lo_pct,
                "data_anomaly": data_anomaly,
                "earnings_tag": ern_tag,
                "dual_55": dual_55,
                "signal": sig_label,
            }
        )

        sleeve["last_processed_bar"][sym] = last_closed_ts

        if (
            sig is not None
            and is_new_bar
            and sym not in sleeve["positions"]
            and not stop_new_entries
            and not sleeve["halted_today"]
            and len(sleeve["positions"]) < cfg.max_positions
        ):
            fill_price = (
                live_price * (1.0 + cfg.entry_slip_rate)
                if sig["side"] == "LONG"
                else live_price * (1.0 - cfg.entry_slip_rate)
            )
            # Exp #46 Combo C Dynamic Conviction Sizing (0.75% base 20d, 1.25% on 20d+55d dual-speed resonance)
            conv_risk_pct = 0.0125 if dual_55 else 0.0075
            sizing_cfg = StrategyConfig(**{**cfg.__dict__, "risk_pct_per_trade": conv_risk_pct})
            qty, notional, margin, planned_risk = compute_position_size(
                sleeve["cash_equity"], fill_price, sig["stop_dist"], sizing_cfg
            )
            # Engine-level RiskGuard (NautilusTrader / pysystemtrade):
            # 1) Pre-trade slippage/gap <= 3%  2) Sleeve total open-risk <= 3%
            ok_risk, risk_reason = pre_trade_risk_check(
                sleeve,
                sig["side"],
                sig["signal_close"],
                live_price,
                planned_risk,
                max_portfolio_open_risk_pct=3.0,
                max_entry_gap_pct=3.0,
            )
            if not ok_risk:
                log_line(f"[RISK GUARD {market.upper()}] {sym} {sig['side']} blocked: {risk_reason}")
                scan_rows[-1]["signal"] = f"{sig['side']}({risk_reason})"
                continue

            used_margin = sum(p["margin"] for p in sleeve["positions"].values())
            if qty > 0 and (used_margin + margin) <= sleeve["cash_equity"] * 0.95:
                entry_fee = notional * cfg.taker_fee_rate
                init_stop = (
                    fill_price - sig["stop_dist"]
                    if sig["side"] == "LONG"
                    else fill_price + sig["stop_dist"]
                )
                sleeve["cash_equity"] -= entry_fee
                sleeve["total_fees"] += entry_fee
                sleeve["positions"][sym] = {
                    "symbol": sym,
                    "side": sig["side"],
                    "entry_time_str": utc_now_str(),
                    "entry_bar_ts": last_closed_ts,
                    "entry_price": fill_price,
                    "last_price": live_price,
                    "qty": qty,
                    "notional": notional,
                    "margin": margin,
                    "planned_risk": planned_risk,
                    "entry_fee": entry_fee,
                    "init_stop": init_stop,
                    "stop_price": init_stop,
                    "highest": fill_price,
                    "lowest": fill_price,
                    "funding_paid": 0.0,
                    "unrealized_pnl": 0.0,
                    "dual_55": dual_55,
                }
                tag55 = " [20+55双速共振]" if dual_55 else ""
                log_line(
                    f"[OPEN {market.upper()}] {sym} {sig['side']}{tag55} @ {fill_price:.4f} | "
                    f"Notional:${notional:.2f} Risk:${planned_risk:.2f} InitSL:{init_stop:.4f}"
                )
                send_notification(
                    f"🟢 Paper #6 开仓 | {market.upper()} {sym} {sig['side']}{tag55}",
                    f"入场: {fill_price:.4f} | 名义: ${notional:.2f} | 计划风险: ${planned_risk:.2f} | 初始止损: {init_stop:.4f}",
                    html_body=(
                        f"标的：<b>{sym}</b> ({market.upper()}) · <b>{sig['side']}</b>{tag55}\n"
                        f"入场：<code>{fill_price:.4f}</code> ｜ 初始止损：<code>{init_stop:.4f}</code>\n"
                        f"名义仓位：<code>${notional:.2f}</code> ｜ 计划风险：<code>${planned_risk:.2f}</code>"
                    ),
                )

    sleeve["scan"] = scan_rows
    or_usd, or_pct = compute_sleeve_open_risk(sleeve)
    sleeve["open_risk_usd"] = round(or_usd, 2)
    sleeve["open_risk_pct"] = round(or_pct, 2)
    total_eq = sleeve["cash_equity"] + sum(
        p.get("unrealized_pnl", 0.0) for p in sleeve["positions"].values()
    )
    append_equity_csv(utc_now_str(), market, sleeve["cash_equity"], total_eq, len(sleeve["positions"]))


def run_all_markets_cycle(state: Dict, crypto_interval: str = "1d") -> Dict:
    if os.path.exists(KILL_FILE):
        log_line("KILL file detected -> aborting cycle.")
        return state
    stop_new = os.path.exists(STOP_FILE)
    state["cycles"] += 1
    now_ms = int(time.time() * 1000)

    # 1. Binance Crypto (dynamic 36-coin breadth pool + open position symbols)
    log_line("Fetching Binance Crypto live bars...")
    b_client = BinancePublicClient(prefer_futures=True, cache_dir=os.path.join(BASE_DIR, "data"))
    mode, b_url = b_client.detect_endpoint()
    b_now_ms = b_client.get_server_time_ms()
    state["sleeves"]["crypto"]["source"] = f"Binance {mode} ({b_url})"
    active_crypto_pool = b_client.get_dynamic_usdt_universe(DEFAULT_UNIVERSE, max_symbols=36)
    for open_sym in state["sleeves"]["crypto"].get("positions", {}).keys():
        if open_sym not in active_crypto_pool:
            active_crypto_pool.append(open_sym)
    state["sleeves"]["crypto"]["pool_size"] = len(active_crypto_pool)
    crypto_live = _fetch_crypto_live(b_client, active_crypto_pool, crypto_interval)
    log_line(f"Crypto fetched: {len(crypto_live)}/{len(active_crypto_pool)} symbols")
    process_sleeve(
        state,
        "crypto",
        state["sleeves"]["crypto"],
        make_market_config("crypto", crypto_interval),
        crypto_live,
        b_now_ms,
        stop_new,
    )

    # 2. US Stocks & 3. HK Stocks (refresh upcoming earnings calendar once per UTC day or on universe expansion)
    y_client = YahooEquityClient(cache_dir=os.path.join(BASE_DIR, "data"))
    today_utc = datetime.fromtimestamp(now_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")
    eq_univ_size = len(DEFAULT_US_UNIVERSE) + len(DEFAULT_HK_UNIVERSE)
    if state.get("earnings_cache_day") != today_utc or state.get("earnings_universe_size") != eq_univ_size:
        log_line("Refreshing upcoming earnings calendar (US + HK)...")
        ern_dates = y_client.fetch_upcoming_earnings(DEFAULT_US_UNIVERSE + DEFAULT_HK_UNIVERSE)
        if ern_dates:
            state["earnings_dates"] = ern_dates
            state["earnings_cache_day"] = today_utc
            state["earnings_universe_size"] = eq_univ_size
            log_line(f"Earnings calendar cached: {len(ern_dates)} equities with upcoming dates.")

    log_line("Fetching US Stocks live bars...")
    state["sleeves"]["us"]["source"] = "Yahoo Finance Live (US NYSE/NASDAQ)"
    state["sleeves"]["us"]["pool_size"] = len(DEFAULT_US_UNIVERSE)
    us_live = _fetch_equity_live(y_client, DEFAULT_US_UNIVERSE)
    log_line(f"US Stocks fetched: {len(us_live)}/{len(DEFAULT_US_UNIVERSE)} symbols")
    process_sleeve(
        state,
        "us",
        state["sleeves"]["us"],
        make_market_config("us", "1d"),
        us_live,
        now_ms,
        stop_new,
    )

    log_line("Fetching HK Stocks live bars...")
    state["sleeves"]["hk"]["source"] = "Yahoo Finance Live (HKEX)"
    state["sleeves"]["hk"]["pool_size"] = len(DEFAULT_HK_UNIVERSE)
    hk_live = _fetch_equity_live(y_client, DEFAULT_HK_UNIVERSE)
    log_line(f"HK Stocks fetched: {len(hk_live)}/{len(DEFAULT_HK_UNIVERSE)} symbols")
    process_sleeve(
        state,
        "hk",
        state["sleeves"]["hk"],
        make_market_config("hk", "1d"),
        hk_live,
        now_ms,
        stop_new,
    )

    state["last_updated_epoch"] = int(time.time())
    save_state(state)
    try:
        from market_intel import refresh_market_intel_safe
        refresh_market_intel_safe()
    except Exception as exc:
        log_line(f"[WARN] Market intel refresh skipped: {exc}")
    write_dashboard_md(state)
    return state


def print_dashboard(state: Dict) -> None:
    print("\n" + "=" * 82, flush=True)
    print(f"  {state['paper_id']} | Cycle #{state['cycles']} | {state['last_updated']}", flush=True)
    print("=" * 82, flush=True)

    grand_init = 0.0
    grand_total = 0.0
    for m_key, title in [
        ("crypto", "CRYPTO (Binance Futures 口径 — 5x 逐仓 / 多空双向)"),
        ("us", "US STOCKS (美股现汇口径 — 1x 无杠杆 / 做多)"),
        ("hk", "HK STOCKS (港股现汇口径 — 1x / 含印花税 0.13%/边 / 做多)"),
    ]:
        sl = state["sleeves"][m_key]
        upnl = sum(p.get("unrealized_pnl", 0.0) for p in sl["positions"].values())
        tot = sl["cash_equity"] + upnl
        ret = (tot / sl["initial_equity"] - 1.0) * 100.0
        grand_init += sl["initial_equity"]
        grand_total += tot

        print(f"\n>>> [{title}]  Source: {sl.get('source')}", flush=True)
        print(
            f"    Init: ${sl['initial_equity']:.2f} | Cash: ${sl['cash_equity']:.2f} | "
            f"uPnL: ${upnl:+.2f} | Total: ${tot:.2f} ({ret:+.2f}%) | "
            f"Closed: {sl['closed_trades']} (W:{sl['wins']} L:{sl['losses']}) | Fees: ${sl['total_fees']:.2f}",
            flush=True,
        )
        if sl["positions"]:
            print("    Open Positions:", flush=True)
            for sym, p in sl["positions"].items():
                print(
                    f"      {sym:10s} {p['side']:5s} Entry:{p['entry_price']:10.4f} Now:{p['last_price']:10.4f} "
                    f"SL:{p['stop_price']:10.4f} Notional:${p['notional']:6.1f} Risk:${p['planned_risk']:4.1f} "
                    f"uPnL:${p['unrealized_pnl']:+.2f}",
                    flush=True,
                )
        else:
            print("    Open Positions: (None — waiting for closed-bar breakout)", flush=True)

        # Show top 5 closest to 20-bar breakout or active signals
        rows = sorted(sl.get("scan", []), key=lambda r: abs(r["vs_hi_pct"]))
        active_or_near = [r for r in sl.get("scan", []) if r["signal"] != "-"]
        show = active_or_near if active_or_near else rows[:5]
        label = "Active Signals" if active_or_near else "Top 5 Closest to 20-Bar High Breakout"
        print(f"    {label}:", flush=True)
        for r in show:
            tag = f"{r['symbol']}({r['label']})" if r["label"] != r["symbol"] else r["symbol"]
            print(
                f"      {tag:16s} Px:{r['price']:10.4f} ATR:{r['atr_pct']:4.2f}% "
                f"20H:{r['hi_20']:10.4f} ({r['vs_hi_pct']:+5.2f}%) Sig:{r['signal']}",
                flush=True,
            )

    grand_ret = (grand_total / grand_init - 1.0) * 100.0 if grand_init > 0 else 0.0
    print("\n" + "-" * 82, flush=True)
    print(f"  COMBINED VIRTUAL PORTFOLIO: ${grand_total:.2f} / ${grand_init:.2f} ({grand_ret:+.2f}%)", flush=True)
    print("=" * 82, flush=True)


def format_status_digest_html(state: Dict) -> str:
    """Rich HTML Telegram digest with status lamps, monospace numbers, and clean hierarchy."""
    lines = [f"<code>策略 #43b2 · 轮次 #{state['cycles']} · {state['last_updated']}</code>", ""]
    grand_init = 0.0
    grand_tot = 0.0
    for m_key, icon, label in [("crypto", "🟡", "币安"), ("us", "🔵", "美股"), ("hk", "🟣", "港股")]:
        sl = state["sleeves"][m_key]
        upnl = sum(p.get("unrealized_pnl", 0.0) for p in sl["positions"].values())
        tot = sl["cash_equity"] + upnl
        ret = (tot / sl["initial_equity"] - 1.0) * 100.0
        grand_init += sl["initial_equity"]
        grand_tot += tot
        ri = sl.get("regime_info") or {}
        if ri.get("regime") == "BULL":
            reg_tag = f"🟢{ri.get('leader','')}多"
        elif ri.get("regime") == "BEAR":
            reg_tag = f"🔴{ri.get('leader','')}空"
        else:
            reg_tag = "⚪待刷"
        ret_str = f"{ret:+.2f}%"
        lines.append(
            f"{icon} <b>{label}</b> [{reg_tag}]  <code>${tot:.2f}</code> (<b>{ret_str}</b>) · 持仓{len(sl['positions'])} · 已平{sl['closed_trades']}"
        )
        for sym, p in sl["positions"].items():
            up = p.get("unrealized_pnl", 0.0)
            up_lamp = "🟢" if up >= 0 else "🔴"
            lines.append(
                f"   └ {up_lamp} <code>{sym}</code> {p['side']}  现<code>{p['last_price']:.2f}</code>  损<code>{p['stop_price']:.2f}</code>  <b>${up:+.2f}</b>"
            )
    grand_ret = (grand_tot / grand_init - 1.0) * 100.0 if grand_init > 0 else 0.0
    # Highlight real-money candidate portfolio (Crypto + US, 6y corr=0.10, MaxDD -12.65%)
    c_sl, u_sl = state["sleeves"]["crypto"], state["sleeves"]["us"]
    cand_tot = (
        c_sl["cash_equity"] + sum(p.get("unrealized_pnl", 0.0) for p in c_sl["positions"].values())
        + u_sl["cash_equity"] + sum(p.get("unrealized_pnl", 0.0) for p in u_sl["positions"].values())
    )
    cand_init = c_sl["initial_equity"] + u_sl["initial_equity"]
    cand_ret = (cand_tot / cand_init - 1.0) * 100.0 if cand_init > 0 else 0.0
    lines.append("")
    lines.append(f"⭐ <b>实盘候选组合 (币安+美股)</b>：<code>${cand_tot:.2f}</code> / ${cand_init:.0f} (<b>{cand_ret:+.2f}%</b>)")
    lines.append(f"💼 <b>三池总净值 (含港股对照)</b>：<code>${grand_tot:.2f}</code> / ${grand_init:.0f} (<b>{grand_ret:+.2f}%</b>)")

    near = []
    for m_key, label in [("crypto", "币安"), ("us", "美股"), ("hk", "港股")]:
        sl = state["sleeves"][m_key]
        is_bear_short = m_key == "crypto" and (sl.get("regime_info") or {}).get("regime") == "BEAR"
        scan = sl.get("scan", [])
        if is_bear_short:
            rows = sorted(scan, key=lambda r: r.get("vs_lo_pct", 999.0))
            if rows:
                r = rows[0]
                near.append(f"{label} <code>{r['symbol']}</code> 空头20L {r.get('vs_lo_pct', 0.0):+.1f}%")
        else:
            rows = sorted(scan, key=lambda r: abs(r["vs_hi_pct"]))
            if rows:
                r = rows[0]
                name = f"{r['symbol']}({r['label']})" if r["label"] != r["symbol"] else r["symbol"]
                near.append(f"{label} <code>{name}</code> 多头20H {r['vs_hi_pct']:+.1f}%")
    if near:
        lines.append("🎯 <b>最接近突破</b>：" + " ｜ ".join(near))

    now_ms = int(time.time() * 1000)
    soon_ern = []
    for sym, dt_str in sorted(state.get("earnings_dates", {}).items()):
        d = days_until_date(dt_str, now_ms)
        if d is not None and 0 <= d <= 7:
            soon_ern.append(f"<code>{sym}</code>({dt_str},剩{d}天)")
    if soon_ern:
        lines.append("⚠️ <b>近7日财报避雷</b>：" + ", ".join(soon_ern))
    return "\n".join(lines)


def format_status_digest(state: Dict) -> str:
    lines = [f"策略 #43b2 (龙头EMA50滤网) | Cycle #{state['cycles']} | {state['last_updated']}"]
    grand_init = 0.0
    grand_tot = 0.0
    for m_key, label in [("crypto", "币安"), ("us", "美股"), ("hk", "港股")]:
        sl = state["sleeves"][m_key]
        upnl = sum(p.get("unrealized_pnl", 0.0) for p in sl["positions"].values())
        tot = sl["cash_equity"] + upnl
        ret = (tot / sl["initial_equity"] - 1.0) * 100.0
        grand_init += sl["initial_equity"]
        grand_tot += tot
        pos_cnt = len(sl["positions"])
        ri = sl.get("regime_info") or {}
        reg_tag = f"[{ri.get('leader','')}:{ri.get('regime','-')}]" if ri.get("regime") else ""
        lines.append(
            f"• {label}{reg_tag}: ${tot:.2f} ({ret:+.2f}%) | 持仓:{pos_cnt} | 已平:{sl['closed_trades']}({sl['wins']}胜/{sl['losses']}负)"
        )
        for sym, p in sl["positions"].items():
            lines.append(
                f"   └ {sym} {p['side']} 现:{p['last_price']:.4f} 止损:{p['stop_price']:.4f} 浮盈:${p['unrealized_pnl']:+.2f}"
            )
    grand_ret = (grand_tot / grand_init - 1.0) * 100.0 if grand_init > 0 else 0.0
    lines.append(f"合计净值: ${grand_tot:.2f} / ${grand_init:.2f} ({grand_ret:+.2f}%)")

    # Top closest breakout candidate per market (regime-aware)
    near = []
    for m_key, label in [("crypto", "币安"), ("us", "美股"), ("hk", "港股")]:
        sl = state["sleeves"][m_key]
        is_bear_short = m_key == "crypto" and (sl.get("regime_info") or {}).get("regime") == "BEAR"
        scan = sl.get("scan", [])
        if is_bear_short:
            rows = sorted(scan, key=lambda r: r.get("vs_lo_pct", 999.0))
            if rows:
                r = rows[0]
                near.append(f"{label} {r['symbol']} 空头距20L {r.get('vs_lo_pct', 0.0):+.2f}%")
        else:
            rows = sorted(scan, key=lambda r: abs(r["vs_hi_pct"]))
            if rows:
                r = rows[0]
                name = f"{r['symbol']}({r['label']})" if r["label"] != r["symbol"] else r["symbol"]
                near.append(f"{label} {name} 多头距20H {r['vs_hi_pct']:+.2f}%")
    if near:
        lines.append("最接近突破: " + " | ".join(near))

    # Highlight any US/HK stocks with earnings in the next 7 days
    now_ms = int(time.time() * 1000)
    soon_ern = []
    for sym, dt_str in sorted(state.get("earnings_dates", {}).items()):
        d = days_until_date(dt_str, now_ms)
        if d is not None and 0 <= d <= 7:
            soon_ern.append(f"{sym}({dt_str},剩{d}天)")
    if soon_ern:
        lines.append("⚠️ 近7日财报避雷: " + ", ".join(soon_ern))
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description="Multi-Market Virtual Paper Trader (#6)")
    parser.add_argument("--crypto-interval", default="1d", choices=["1d", "4h"])
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--daemon", action="store_true")
    parser.add_argument("--poll", type=int, default=300)
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--reset", action="store_true")
    parser.add_argument("--notify-now", action="store_true", help="Send Telegram/Webhook status digest right away")
    args = parser.parse_args()

    if args.reset and os.path.exists(STATE_FILE):
        os.remove(STATE_FILE)
        log_line("Reset multi-market virtual account state.")

    state = load_state(args.crypto_interval)
    if args.status:
        print_dashboard(state)
        return

    if args.daemon:
        log_line(f"Starting Multi-Market Paper #6 daemon (crypto={args.crypto_interval}, poll={args.poll}s)...")
        while True:
            if os.path.exists(KILL_FILE):
                log_line("KILL file detected -> exiting daemon.")
                break
            try:
                state = run_all_markets_cycle(state, args.crypto_interval)
                print_dashboard(state)
            except Exception as exc:
                log_line(f"[ERROR] Cycle failed: {exc}")
            time.sleep(args.poll)
    else:
        state = run_all_markets_cycle(state, args.crypto_interval)
        print_dashboard(state)
        # Daily morning digest at Beijing 08:xx (UTC 00:xx) or explicit --notify-now
        now_utc = datetime.now(timezone.utc)
        today_utc = now_utc.strftime("%Y-%m-%d")
        if args.notify_now:
            send_notification(
                "📊 Paper #6 云端实时状态",
                format_status_digest(state),
                html_body=format_status_digest_html(state),
            )
            log_line("Sent manual Telegram/Webhook status digest.")
        elif now_utc.hour >= 0 and state.get("last_daily_digest_day") != today_utc:
            send_notification(
                "🌅 Paper #6 每日三市场早报",
                format_status_digest(state),
                html_body=format_status_digest_html(state),
            )
            state["last_daily_digest_day"] = today_utc
            state["last_updated_epoch"] = int(time.time())
            save_state(state)
            log_line("Sent daily morning Telegram/Webhook digest.")


if __name__ == "__main__":
    main()
