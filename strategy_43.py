"""
Pre-Registered Experiment #43: Volatility-Normalized Trend Following (4h / 1d).

Design rules (locked before testing):
- No lookahead: signal evaluated on closed bar i, filled at bar i+1 open.
- Entry: Donchian channel breakout (N=20 closed bars) in trend direction.
  Optional trend filter: price above/below EMA(50) (Variant B).
- Sizing ("以损定仓"): initial stop = 2.0 * ATR(14); position qty = risk_usd / stop_dist,
  capped by max isolated 5x notional (equity * max_notional_pct_per_pos).
- Exit: NO fixed TP cap (let right tail run!). Uses Chandelier trailing stop
  (highest_high - 3.0 * ATR(14) for long; lowest_low + 3.0 * ATR(14) for short),
  monotonically tightened in favor of the trade, floored by the initial 2.0 * ATR hard stop.
- Cost gate (#11 adapted): ATR(14) / close >= min_atr_pct (default 0.6%).
- Exact Binance Futures cost hygiene:
  * Fee: 0.05%/side (taker default), configurable multiplier (0x gross, 1x base, 2x stress).
  * Entry slippage: 0.05%.
  * Stop/trailing exit slippage (tiered): majors 0.10%, alts 0.30%.
  * Funding approximation: 0.01% per 8h on long notional (conservative drag) when enabled.
"""

import math
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple


MAJORS = {"BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT"}

# Default liquid crypto-only universe (no low-vol ETFs like KORU, no gold/stock tokens)
DEFAULT_UNIVERSE = [
    "BTCUSDT",
    "ETHUSDT",
    "SOLUSDT",
    "BNBUSDT",
    "XRPUSDT",
    "DOGEUSDT",
    "ADAUSDT",
    "AVAXUSDT",
    "LINKUSDT",
    "LTCUSDT",
    "BCHUSDT",
    "DOTUSDT",
    "NEARUSDT",
    "UNIUSDT",
    "AAVEUSDT",
    "FILUSDT",
]


@dataclass
class StrategyConfig:
    name: str = "exp43_donchian20_atr3_trailing"
    interval: str = "1d"  # "4h" or "1d"
    entry_lookback: int = 20
    atr_period: int = 14
    init_stop_atr: float = 2.0
    trail_stop_atr: float = 3.0
    use_ema_filter: bool = False
    ema_period: int = 50
    min_atr_pct: float = 0.006  # 0.6% (~3x round-trip cost)
    initial_equity: float = 1400.0
    risk_pct_per_trade: float = 0.01  # 1.0% ($14 on $1400)
    max_positions: int = 4
    max_leverage: float = 5.0
    max_margin_frac_per_pos: float = 0.22  # at 5x -> max 1.1x equity notional per pos
    daily_dd_limit_pct: float = 0.03  # -3% daily circuit breaker
    taker_fee_rate: float = 0.0005  # 0.05% per side
    entry_slip_rate: float = 0.0005  # 0.05%
    sl_slip_major: float = 0.0010  # 0.10%
    sl_slip_alt: float = 0.0030  # 0.30%
    funding_per_8h: float = 0.00005  # conservative avg funding drag (0.005%/8h)
    cost_multiplier: float = 1.0  # 0.0 = Step 0 Gross, 1.0 = Base, 2.0 = 2x Stress
    allow_short: bool = True
    signal_delay_bars: int = 0  # 0 = standard next-bar open; 1 = delayed signal test


def compute_atr(candles: List[Dict], period: int = 14) -> List[Optional[float]]:
    n = len(candles)
    atrs: List[Optional[float]] = [None] * n
    if n < period + 1:
        return atrs

    trs: List[float] = [0.0] * n
    for i in range(1, n):
        h = candles[i]["high"]
        l = candles[i]["low"]
        pc = candles[i - 1]["close"]
        trs[i] = max(h - l, abs(h - pc), abs(l - pc))

    first_atr = sum(trs[1 : period + 1]) / period
    atrs[period] = first_atr
    prev = first_atr
    for i in range(period + 1, n):
        prev = (prev * (period - 1) + trs[i]) / period
        atrs[i] = prev
    return atrs


def compute_ema(closes: List[float], period: int) -> List[Optional[float]]:
    n = len(closes)
    emas: List[Optional[float]] = [None] * n
    if n < period:
        return emas
    sma = sum(closes[:period]) / period
    emas[period - 1] = sma
    k = 2.0 / (period + 1.0)
    prev = sma
    for i in range(period, n):
        prev = closes[i] * k + prev * (1.0 - k)
        emas[i] = prev
    return emas


def get_sl_slippage(symbol: str, cfg: StrategyConfig) -> float:
    base = cfg.sl_slip_major if symbol in MAJORS else cfg.sl_slip_alt
    return base * cfg.cost_multiplier


def evaluate_entry_signal(
    candles: List[Dict],
    idx: int,
    atrs: List[Optional[float]],
    emas: Optional[List[Optional[float]]],
    cfg: StrategyConfig,
) -> Optional[Dict]:
    """
    Evaluate entry signal strictly using closed candles up to index `idx` (no lookahead).
    Returns dict with side, atr, stop_dist, reason, or None.
    """
    lb = cfg.entry_lookback
    if idx < max(lb, cfg.atr_period + 1):
        return None
    atr = atrs[idx]
    if atr is None or atr <= 0:
        return None

    c = candles[idx]
    close_p = c["close"]
    if close_p <= 0:
        return None

    # Cost gate (#11 adapted)
    if (atr / close_p) < cfg.min_atr_pct:
        return None

    window = candles[idx - lb : idx]
    highest_high = max(b["high"] for b in window)
    lowest_low = min(b["low"] for b in window)

    ema_val = emas[idx] if (cfg.use_ema_filter and emas is not None) else None

    if close_p > highest_high:
        if cfg.use_ema_filter and (ema_val is None or close_p <= ema_val):
            return None
        return {
            "side": "LONG",
            "atr": atr,
            "stop_dist": cfg.init_stop_atr * atr,
            "breakout_level": highest_high,
            "signal_close": close_p,
        }

    if cfg.allow_short and close_p < lowest_low:
        if cfg.use_ema_filter and (ema_val is None or close_p >= ema_val):
            return None
        return {
            "side": "SHORT",
            "atr": atr,
            "stop_dist": cfg.init_stop_atr * atr,
            "breakout_level": lowest_low,
            "signal_close": close_p,
        }

    return None


def compute_position_size(
    equity: float,
    entry_price: float,
    stop_dist: float,
    cfg: StrategyConfig,
) -> Tuple[float, float, float, float]:
    """
    Risk-based position sizing ("以损定仓").
    Returns (qty, notional, margin_required, planned_risk_usd).
    """
    if equity <= 0 or entry_price <= 0 or stop_dist <= 0:
        return 0.0, 0.0, 0.0, 0.0

    target_risk_usd = equity * cfg.risk_pct_per_trade
    qty_by_risk = target_risk_usd / stop_dist
    notional_by_risk = qty_by_risk * entry_price

    max_margin = equity * cfg.max_margin_frac_per_pos
    max_notional = max_margin * cfg.max_leverage

    notional = min(notional_by_risk, max_notional)
    if notional < 10.0:  # Binance Futures minimum notional sanity
        return 0.0, 0.0, 0.0, 0.0

    qty = notional / entry_price
    margin = notional / cfg.max_leverage
    planned_risk = qty * stop_dist
    return qty, notional, margin, planned_risk


def update_trailing_stop(
    side: str,
    current_stop: float,
    bar_high: float,
    bar_low: float,
    highest_since_entry: float,
    lowest_since_entry: float,
    atr: float,
    cfg: StrategyConfig,
) -> Tuple[float, float, float]:
    """
    Update Chandelier trailing stop monotonically in favor of the position.
    Returns (new_stop, new_highest, new_lowest).
    """
    new_highest = max(highest_since_entry, bar_high)
    new_lowest = min(lowest_since_entry, bar_low)

    if side == "LONG":
        candidate = new_highest - cfg.trail_stop_atr * atr
        new_stop = max(current_stop, candidate)
    else:
        candidate = new_lowest + cfg.trail_stop_atr * atr
        new_stop = min(current_stop, candidate)

    return new_stop, new_highest, new_lowest


@dataclass
class TradeRecord:
    symbol: str
    side: str
    entry_time: int
    exit_time: int
    entry_price: float
    exit_price: float
    qty: float
    notional: float
    planned_risk: float
    gross_pnl: float
    fees: float
    funding: float
    net_pnl: float
    r_multiple: float
    exit_reason: str
    bars_held: int


def run_portfolio_backtest(
    symbol_candles: Dict[str, List[Dict]],
    cfg: StrategyConfig,
    start_ms: Optional[int] = None,
    end_ms: Optional[int] = None,
) -> Dict:
    """
    Event-driven multi-symbol portfolio backtest with strict no-lookahead execution.
    All symbols are stepped chronologically across the union of bar timestamps.
    """
    # Precompute indicators per symbol
    pre: Dict[str, Dict] = {}
    all_ts_set = set()
    for sym, candles in symbol_candles.items():
        if len(candles) < max(cfg.entry_lookback, cfg.atr_period, cfg.ema_period) + 5:
            continue
        closes = [c["close"] for c in candles]
        atrs = compute_atr(candles, cfg.atr_period)
        emas = compute_ema(closes, cfg.ema_period) if cfg.use_ema_filter else None
        ts_to_idx = {c["open_time"]: i for i, c in enumerate(candles)}
        pre[sym] = {"candles": candles, "atrs": atrs, "emas": emas, "ts_to_idx": ts_to_idx}
        for c in candles:
            t = c["open_time"]
            if (start_ms is None or t >= start_ms) and (end_ms is None or t <= end_ms):
                all_ts_set.add(t)

    timeline = sorted(all_ts_set)
    if not timeline:
        return {"trades": [], "equity_curve": [], "stats": {}}

    interval_hours = 24.0 if cfg.interval == "1d" else (4.0 if cfg.interval == "4h" else 1.0)
    funding_per_bar = cfg.funding_per_8h * (interval_hours / 8.0) * cfg.cost_multiplier

    equity = cfg.initial_equity
    open_positions: Dict[str, Dict] = {}
    pending_signals: Dict[str, Dict] = {}  # queued from bar i -> fill at bar i+1+delay open
    trades: List[TradeRecord] = []
    equity_curve: List[Tuple[int, float]] = []

    current_day: Optional[int] = None
    day_start_equity = equity
    halted_today = False

    for ts in timeline:
        day_id = ts // 86_400_000
        if current_day != day_id:
            current_day = day_id
            day_start_equity = equity
            halted_today = False

        # 1. Process pending entries at current bar OPEN (no lookahead!)
        to_remove_pending = []
        for sym, pend in list(pending_signals.items()):
            if sym not in pre or ts not in pre[sym]["ts_to_idx"]:
                continue
            if pend["countdown"] > 0:
                pend["countdown"] -= 1
                continue
            to_remove_pending.append(sym)
            if sym in open_positions or halted_today:
                continue
            if len(open_positions) >= cfg.max_positions:
                continue

            idx = pre[sym]["ts_to_idx"][ts]
            bar = pre[sym]["candles"][idx]
            raw_open = bar["open"]
            slip = cfg.entry_slip_rate * cfg.cost_multiplier
            fill_price = raw_open * (1.0 + slip) if pend["side"] == "LONG" else raw_open * (1.0 - slip)

            qty, notional, margin, planned_risk = compute_position_size(
                equity, fill_price, pend["stop_dist"], cfg
            )
            if qty <= 0:
                continue

            # Check total margin available
            used_margin = sum(p["margin"] for p in open_positions.values())
            if used_margin + margin > equity * 0.90:
                continue

            entry_fee = notional * cfg.taker_fee_rate * cfg.cost_multiplier
            init_stop = (
                fill_price - pend["stop_dist"]
                if pend["side"] == "LONG"
                else fill_price + pend["stop_dist"]
            )
            open_positions[sym] = {
                "symbol": sym,
                "side": pend["side"],
                "entry_time": ts,
                "entry_price": fill_price,
                "qty": qty,
                "notional": notional,
                "margin": margin,
                "planned_risk": planned_risk,
                "entry_fee": entry_fee,
                "stop_price": init_stop,
                "init_stop": init_stop,
                "highest": fill_price,
                "lowest": fill_price,
                "funding_paid": 0.0,
                "bars_held": 0,
            }
            equity -= entry_fee

        for sym in to_remove_pending:
            pending_signals.pop(sym, None)

        # 2. Check intrabar stop-loss / trailing-stop exits on open positions
        for sym in list(open_positions.keys()):
            if sym not in pre or ts not in pre[sym]["ts_to_idx"]:
                continue
            pos = open_positions[sym]
            idx = pre[sym]["ts_to_idx"][ts]
            bar = pre[sym]["candles"][idx]
            atr = pre[sym]["atrs"][idx]
            pos["bars_held"] += 1

            # Conservative funding drag
            if funding_per_bar > 0:
                f_cost = pos["notional"] * funding_per_bar
                pos["funding_paid"] += f_cost
                equity -= f_cost

            stop = pos["stop_price"]
            hit = False
            raw_exit = stop
            if pos["side"] == "LONG":
                if bar["open"] <= stop:
                    hit = True
                    raw_exit = bar["open"]
                elif bar["low"] <= stop:
                    hit = True
                    raw_exit = stop
            else:
                if bar["open"] >= stop:
                    hit = True
                    raw_exit = bar["open"]
                elif bar["high"] >= stop:
                    hit = True
                    raw_exit = stop

            if hit:
                sl_slip = get_sl_slippage(sym, cfg)
                exit_price = (
                    raw_exit * (1.0 - sl_slip)
                    if pos["side"] == "LONG"
                    else raw_exit * (1.0 + sl_slip)
                )
                exit_notional = pos["qty"] * exit_price
                exit_fee = exit_notional * cfg.taker_fee_rate * cfg.cost_multiplier
                if pos["side"] == "LONG":
                    gross_pnl = (exit_price - pos["entry_price"]) * pos["qty"]
                else:
                    gross_pnl = (pos["entry_price"] - exit_price) * pos["qty"]

                # Gross PnL before entry/exit slippage & fees is approximated cleanly:
                # Net cash change on close = gross_pnl - exit_fee (entry_fee & funding already deducted)
                equity += gross_pnl - exit_fee
                total_fees = pos["entry_fee"] + exit_fee
                net_pnl = gross_pnl - total_fees - pos["funding_paid"]
                r_mult = net_pnl / pos["planned_risk"] if pos["planned_risk"] > 0 else 0.0
                reason = "TRAIL_STOP" if (
                    (pos["side"] == "LONG" and stop > pos["init_stop"])
                    or (pos["side"] == "SHORT" and stop < pos["init_stop"])
                ) else "INIT_STOP"

                trades.append(
                    TradeRecord(
                        symbol=sym,
                        side=pos["side"],
                        entry_time=pos["entry_time"],
                        exit_time=ts,
                        entry_price=pos["entry_price"],
                        exit_price=exit_price,
                        qty=pos["qty"],
                        notional=pos["notional"],
                        planned_risk=pos["planned_risk"],
                        gross_pnl=gross_pnl,
                        fees=total_fees,
                        funding=pos["funding_paid"],
                        net_pnl=net_pnl,
                        r_multiple=r_mult,
                        exit_reason=reason,
                        bars_held=pos["bars_held"],
                    )
                )
                del open_positions[sym]
            else:
                # Update trailing stop AFTER bar closes (no intrabar lookahead)
                if atr is not None and atr > 0:
                    new_stop, new_h, new_l = update_trailing_stop(
                        pos["side"],
                        pos["stop_price"],
                        bar["high"],
                        bar["low"],
                        pos["highest"],
                        pos["lowest"],
                        atr,
                        cfg,
                    )
                    pos["stop_price"] = new_stop
                    pos["highest"] = new_h
                    pos["lowest"] = new_l

        # 3. Check daily circuit breaker
        if day_start_equity > 0 and (equity - day_start_equity) / day_start_equity <= -cfg.daily_dd_limit_pct:
            halted_today = True

        # 4. Evaluate new entry signals on CLOSED bar `ts` -> queued for NEXT bar open
        if not halted_today and len(open_positions) < cfg.max_positions:
            for sym, data in pre.items():
                if sym in open_positions or sym in pending_signals:
                    continue
                if ts not in data["ts_to_idx"]:
                    continue
                idx = data["ts_to_idx"][ts]
                sig = evaluate_entry_signal(
                    data["candles"], idx, data["atrs"], data["emas"], cfg
                )
                if sig is not None:
                    sig["countdown"] = cfg.signal_delay_bars
                    pending_signals[sym] = sig

        # 5. Mark-to-market equity snapshot
        unrealized = 0.0
        for sym, pos in open_positions.items():
            if ts in pre[sym]["ts_to_idx"]:
                px = pre[sym]["candles"][pre[sym]["ts_to_idx"][ts]]["close"]
                if pos["side"] == "LONG":
                    unrealized += (px - pos["entry_price"]) * pos["qty"]
                else:
                    unrealized += (pos["entry_price"] - px) * pos["qty"]
        equity_curve.append((ts, equity + unrealized))

    stats = compute_stats(trades, equity_curve, cfg.initial_equity)
    return {"trades": trades, "equity_curve": equity_curve, "stats": stats}


def compute_stats(
    trades: List[TradeRecord],
    equity_curve: List[Tuple[int, float]],
    initial_equity: float,
) -> Dict:
    n = len(trades)
    if n == 0 or not equity_curve:
        return {"trades": 0, "final_equity": initial_equity, "total_return_pct": 0.0}

    wins = [t for t in trades if t.net_pnl > 0]
    losses = [t for t in trades if t.net_pnl <= 0]
    win_rate = len(wins) / n
    gross_win = sum(t.net_pnl for t in wins)
    gross_loss = abs(sum(t.net_pnl for t in losses))
    pf = gross_win / gross_loss if gross_loss > 0 else float("inf")
    total_net = sum(t.net_pnl for t in trades)
    expectancy_usd = total_net / n
    avg_r = sum(t.r_multiple for t in trades) / n
    avg_win_r = sum(t.r_multiple for t in wins) / len(wins) if wins else 0.0
    avg_loss_r = sum(t.r_multiple for t in losses) / len(losses) if losses else 0.0
    rr_ratio = abs(avg_win_r / avg_loss_r) if avg_loss_r != 0 else 0.0

    # Max drawdown & daily returns for Sharpe / t-stat
    peak = initial_equity
    max_dd = 0.0
    daily_eq: Dict[int, float] = {}
    for ts, eq in equity_curve:
        if eq > peak:
            peak = eq
        dd = (peak - eq) / peak if peak > 0 else 0.0
        if dd > max_dd:
            max_dd = dd
        daily_eq[ts // 86_400_000] = eq

    days_sorted = sorted(daily_eq.keys())
    daily_rets = []
    for i in range(1, len(days_sorted)):
        prev_eq = daily_eq[days_sorted[i - 1]]
        cur_eq = daily_eq[days_sorted[i]]
        if prev_eq > 0:
            daily_rets.append((cur_eq - prev_eq) / prev_eq)

    sharpe = 0.0
    t_stat = 0.0
    if len(daily_rets) > 10:
        mean_r = sum(daily_rets) / len(daily_rets)
        var_r = sum((r - mean_r) ** 2 for r in daily_rets) / (len(daily_rets) - 1)
        std_r = math.sqrt(var_r)
        if std_r > 0:
            sharpe = (mean_r / std_r) * math.sqrt(365.0)
            t_stat = (mean_r / std_r) * math.sqrt(len(daily_rets))

    # Yearly breakdown
    from datetime import datetime, timezone

    yearly_pnl: Dict[int, float] = {}
    for t in trades:
        yr = datetime.fromtimestamp(t.exit_time / 1000.0, tz=timezone.utc).year
        yearly_pnl[yr] = yearly_pnl.get(yr, 0.0) + t.net_pnl

    final_eq = equity_curve[-1][1]
    return {
        "trades": n,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": round(win_rate * 100, 2),
        "avg_win_r": round(avg_win_r, 2),
        "avg_loss_r": round(avg_loss_r, 2),
        "rr_ratio": round(rr_ratio, 2),
        "avg_r": round(avg_r, 3),
        "expectancy_usd": round(expectancy_usd, 2),
        "profit_factor": round(pf, 3),
        "total_net_usd": round(total_net, 2),
        "total_fees_usd": round(sum(t.fees for t in trades), 2),
        "total_funding_usd": round(sum(t.funding for t in trades), 2),
        "final_equity": round(final_eq, 2),
        "total_return_pct": round(((final_eq / initial_equity) - 1.0) * 100, 2),
        "max_drawdown_pct": round(max_dd * 100, 2),
        "sharpe": round(sharpe, 2),
        "t_stat": round(t_stat, 2),
        "yearly_pnl": {k: round(v, 2) for k, v in sorted(yearly_pnl.items())},
    }
