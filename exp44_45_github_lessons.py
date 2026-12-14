"""
Verification Suite for Lessons Learned from GitHub Top Open-Source Systems:
1. Jesse-style 1,000x Monte Carlo trade-shuffle stress test (95% worst MaxDD, P(loss))
2. Combined 50/50 Crypto (#43b2) + US (#43b2) multi-market portfolio correlation & Sharpe
3. pysystemtrade-style Dual-Speed Trend Blend (Exp #44: 50% Donchian-20 + 50% Donchian-55)
4. Freqtrade-style Protection Module (Exp #45: 3-bar per-symbol stop-loss cooldown)

All tests run strictly offline on cached 2021-2026 Binance + Yahoo daily data (zero lookahead).
"""

import json
import math
import os
import random
from datetime import datetime, timezone
from typing import Dict, List, Tuple

from backtest_43 import make_market_config, print_block
from equity_client import DEFAULT_US_UNIVERSE
from exp43b_research import load_cached_daily, run_backtest_with_leader_filter
from strategy_43 import DEFAULT_UNIVERSE, StrategyConfig, TradeRecord, compute_stats


def monte_carlo_shuffle(trades: List[TradeRecord], initial_equity: float = 1400.0, n_sims: int = 1000, seed: int = 42) -> Dict:
    """Jesse-style Monte Carlo: shuffle actual trade R-multiples/PnLs 1,000 times to estimate tail MaxDD."""
    if not trades:
        return {}
    rng = random.Random(seed)
    pnls = [t.net_pnl for t in trades]
    max_dds = []
    final_eqs = []
    for _ in range(n_sims):
        shuffled = pnls[:]
        rng.shuffle(shuffled)
        eq = initial_equity
        peak = eq
        mdd = 0.0
        for p in shuffled:
            eq += p
            if eq > peak:
                peak = eq
            dd = (peak - eq) / peak if peak > 0 else 0.0
            if dd > mdd:
                mdd = dd
        max_dds.append(mdd * 100.0)
        final_eqs.append(eq)

    max_dds.sort()
    return {
        "n_sims": n_sims,
        "median_max_dd_pct": round(max_dds[int(n_sims * 0.50)], 2),
        "p90_max_dd_pct": round(max_dds[int(n_sims * 0.90)], 2),
        "p95_max_dd_pct": round(max_dds[int(n_sims * 0.95)], 2),
        "worst_max_dd_pct": round(max_dds[-1], 2),
        "prob_profit_pct": round(sum(1 for e in final_eqs if e > initial_equity) / n_sims * 100.0, 2),
    }


def combine_equity_curves(
    eq_a: List[Tuple[int, float]],
    eq_b: List[Tuple[int, float]],
    init_a: float = 1400.0,
    init_b: float = 1400.0,
) -> Dict:
    """Combine two independent sleeves chronologically by UTC day and compute portfolio Sharpe, t-stat, MaxDD, correlation."""
    da = {ts // 86_400_000: eq for ts, eq in eq_a}
    db = {ts // 86_400_000: eq for ts, eq in eq_b}
    days = sorted(set(da.keys()) | set(db.keys()))
    last_a, last_b = init_a, init_b
    series = []
    rets_a, rets_b, rets_c = [], [], []
    prev_a, prev_b, prev_c = init_a, init_b, init_a + init_b

    for d in days:
        if d in da:
            last_a = da[d]
        if d in db:
            last_b = db[d]
        tot = last_a + last_b
        series.append((d, tot))
        if prev_c > 0:
            ra = (last_a - prev_a) / prev_a if prev_a > 0 else 0.0
            rb = (last_b - prev_b) / prev_b if prev_b > 0 else 0.0
            rc = (tot - prev_c) / prev_c
            rets_a.append(ra)
            rets_b.append(rb)
            rets_c.append(rc)
        prev_a, prev_b, prev_c = last_a, last_b, tot

    peak = init_a + init_b
    mdd = 0.0
    for _, eq in series:
        if eq > peak:
            peak = eq
        dd = (peak - eq) / peak if peak > 0 else 0.0
        if dd > mdd:
            mdd = dd

    mean_c = sum(rets_c) / len(rets_c)
    std_c = math.sqrt(sum((r - mean_c) ** 2 for r in rets_c) / (len(rets_c) - 1))
    sharpe = (mean_c / std_c) * math.sqrt(365.0) if std_c > 0 else 0.0
    t_stat = (mean_c / std_c) * math.sqrt(len(rets_c)) if std_c > 0 else 0.0

    # Daily correlation between sleeve A and B
    ma = sum(rets_a) / len(rets_a)
    mb = sum(rets_b) / len(rets_b)
    cov = sum((a - ma) * (b - mb) for a, b in zip(rets_a, rets_b))
    va = sum((a - ma) ** 2 for a in rets_a)
    vb = sum((b - mb) ** 2 for b in rets_b)
    corr = cov / math.sqrt(va * vb) if va > 0 and vb > 0 else 0.0

    final_eq = series[-1][1]
    init_tot = init_a + init_b
    return {
        "initial_equity": init_tot,
        "final_equity": round(final_eq, 2),
        "total_return_pct": round((final_eq / init_tot - 1.0) * 100.0, 2),
        "max_drawdown_pct": round(mdd * 100.0, 2),
        "sharpe": round(sharpe, 2),
        "t_stat": round(t_stat, 2),
        "daily_corr": round(corr, 3),
    }


def run_with_cooldown(data: Dict, leader: str, cfg: StrategyConfig, cooldown_bars: int, start_ms=None, end_ms=None) -> Dict:
    """Freqtrade Stoploss/Cooldown protection test: after any losing trade on sym, ignore sym for cooldown_bars."""
    # Quick clean simulation by filtering trades? No — run exact chronological loop by patching entry check cleanly:
    # We'll run a minimal wrapper copying run_backtest_with_leader_filter with cooldown dict.
    from strategy_43 import compute_atr, compute_ema, compute_position_size, evaluate_entry_signal, get_sl_slippage, update_trailing_stop

    leader_bars = data.get(leader, [])
    leader_emas = compute_ema([c["close"] for c in leader_bars], 50)
    leader_regime = {c["open_time"]: ("BULL" if c["close"] > leader_emas[i] else "BEAR") for i, c in enumerate(leader_bars) if leader_emas[i] is not None}

    pre = {}
    all_ts = set()
    for sym, candles in data.items():
        if len(candles) < 60:
            continue
        pre[sym] = {
            "candles": candles,
            "atrs": compute_atr(candles, cfg.atr_period),
            "ts_to_idx": {c["open_time"]: i for i, c in enumerate(candles)},
        }
        for c in candles:
            t = c["open_time"]
            if (start_ms is None or t >= start_ms) and (end_ms is None or t <= end_ms):
                all_ts.add(t)

    timeline = sorted(all_ts)
    funding_per_bar = cfg.funding_per_8h * 3.0 * cfg.cost_multiplier
    equity = cfg.initial_equity
    open_pos, pending, cooldown_until = {}, {}, {}
    trades, eq_curve = [], []
    last_regime = None
    cur_day, day_start, halted = None, equity, False

    for step_i, ts in enumerate(timeline):
        if ts in leader_regime:
            last_regime = leader_regime[ts]
        day_id = ts // 86_400_000
        if cur_day != day_id:
            cur_day, day_start, halted = day_id, equity, False

        for sym, pend in list(pending.items()):
            pending.pop(sym, None)
            if sym in open_pos or halted or len(open_pos) >= cfg.max_positions or ts not in pre[sym]["ts_to_idx"]:
                continue
            bar = pre[sym]["candles"][pre[sym]["ts_to_idx"][ts]]
            slip = cfg.entry_slip_rate * cfg.cost_multiplier
            fp = bar["open"] * (1 + slip) if pend["side"] == "LONG" else bar["open"] * (1 - slip)
            qty, notional, margin, prisk = compute_position_size(equity, fp, pend["stop_dist"], cfg)
            if qty <= 0 or sum(p["margin"] for p in open_pos.values()) + margin > equity * 0.90:
                continue
            ef = notional * cfg.taker_fee_rate * cfg.cost_multiplier
            isl = fp - pend["stop_dist"] if pend["side"] == "LONG" else fp + pend["stop_dist"]
            open_pos[sym] = {"symbol": sym, "side": pend["side"], "entry_time": ts, "entry_price": fp, "qty": qty, "notional": notional, "margin": margin, "planned_risk": prisk, "entry_fee": ef, "stop_price": isl, "init_stop": isl, "highest": fp, "lowest": fp, "funding_paid": 0.0, "bars_held": 0}
            equity -= ef

        for sym in list(open_pos.keys()):
            if ts not in pre[sym]["ts_to_idx"]:
                continue
            pos = open_pos[sym]
            idx = pre[sym]["ts_to_idx"][ts]
            bar = pre[sym]["candles"][idx]
            atr = pre[sym]["atrs"][idx]
            pos["bars_held"] += 1
            if funding_per_bar > 0:
                fc = pos["notional"] * funding_per_bar
                pos["funding_paid"] += fc
                equity -= fc
            stop = pos["stop_price"]
            hit, raw_exit = False, stop
            if pos["side"] == "LONG":
                if bar["open"] <= stop:
                    hit, raw_exit = True, bar["open"]
                elif bar["low"] <= stop:
                    hit, raw_exit = True, stop
            else:
                if bar["open"] >= stop:
                    hit, raw_exit = True, bar["open"]
                elif bar["high"] >= stop:
                    hit, raw_exit = True, stop
            if hit:
                sls = get_sl_slippage(sym, cfg)
                ep = raw_exit * (1 - sls) if pos["side"] == "LONG" else raw_exit * (1 + sls)
                xf = pos["qty"] * ep * cfg.taker_fee_rate * cfg.cost_multiplier
                gp = (ep - pos["entry_price"]) * pos["qty"] if pos["side"] == "LONG" else (pos["entry_price"] - ep) * pos["qty"]
                equity += gp - xf
                npnl = gp - (pos["entry_fee"] + xf) - pos["funding_paid"]
                if npnl <= 0 and cooldown_bars > 0:
                    cooldown_until[sym] = step_i + cooldown_bars
                trades.append(TradeRecord(sym, pos["side"], pos["entry_time"], ts, pos["entry_price"], ep, pos["qty"], pos["notional"], pos["planned_risk"], gp, pos["entry_fee"] + xf, pos["funding_paid"], npnl, npnl / pos["planned_risk"], "STOP", pos["bars_held"]))
                del open_pos[sym]
            elif atr and atr > 0:
                pos["stop_price"], pos["highest"], pos["lowest"] = update_trailing_stop(pos["side"], pos["stop_price"], bar["high"], bar["low"], pos["highest"], pos["lowest"], atr, cfg)

        if day_start > 0 and (equity - day_start) / day_start <= -cfg.daily_dd_limit_pct:
            halted = True

        if not halted and len(open_pos) < cfg.max_positions and last_regime:
            for sym, d in pre.items():
                if sym in open_pos or sym in pending or ts not in d["ts_to_idx"]:
                    continue
                if step_i < cooldown_until.get(sym, -1):
                    continue
                sig = evaluate_entry_signal(d["candles"], d["ts_to_idx"][ts], d["atrs"], None, cfg)
                if sig is None:
                    continue
                if (sig["side"] == "LONG" and last_regime != "BULL") or (sig["side"] == "SHORT" and last_regime != "BEAR"):
                    continue
                pending[sym] = sig

        upnl = sum(((pre[s]["candles"][pre[s]["ts_to_idx"][ts]]["close"] - p["entry_price"]) * p["qty"] if p["side"] == "LONG" else (p["entry_price"] - pre[s]["candles"][pre[s]["ts_to_idx"][ts]]["close"]) * p["qty"]) for s, p in open_pos.items() if ts in pre[s]["ts_to_idx"])
        eq_curve.append((ts, equity + upnl))

    return {"trades": trades, "equity_curve": eq_curve, "stats": compute_stats(trades, eq_curve, cfg.initial_equity)}


def main():
    cdir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
    crypto = load_cached_daily(cdir, "", DEFAULT_UNIVERSE)
    us = load_cached_daily(cdir, "eq_", DEFAULT_US_UNIVERSE)

    ts_c = sorted({c["open_time"] for cs in crypto.values() for c in cs})
    split_c = ts_c[int(len(ts_c) * 0.70)]
    ts_u = sorted({c["open_time"] for cs in us.values() for c in cs})
    split_u = ts_u[int(len(ts_u) * 0.70)]

    # 1. Baseline #43b2 (20d) for Crypto & US
    c_20 = run_backtest_with_leader_filter(crypto, "BTCUSDT", make_market_config("crypto", "1d", 1.0), 50)
    u_20 = run_backtest_with_leader_filter(us, "SPY", make_market_config("us", "1d", 1.0), 50)
    c_20_oos = run_backtest_with_leader_filter(crypto, "BTCUSDT", make_market_config("crypto", "1d", 1.0), 50, start_ms=split_c)
    u_20_oos = run_backtest_with_leader_filter(us, "SPY", make_market_config("us", "1d", 1.0), 50, start_ms=split_u)

    print("=== 1. JESSE-STYLE MONTE CARLO 1,000x STRESS TEST (#43b2) ===")
    print("  Crypto #43b2 MC:", monte_carlo_shuffle(c_20["trades"], 1400.0))
    print("  US     #43b2 MC:", monte_carlo_shuffle(u_20["trades"], 1400.0))

    print("\n=== 2. PYSYSTEMTRADE MULTI-MARKET COMBINED PORTFOLIO (50% CRYPTO + 50% US) ===")
    print("  Full 6-Year Combined:", combine_equity_curves(c_20["equity_curve"], u_20["equity_curve"]))
    print("  OOS 2025-26 Combined:", combine_equity_curves(c_20_oos["equity_curve"], u_20_oos["equity_curve"]))

    # 3. Exp #44: pysystemtrade Dual-Speed Turtle (50% 20d + 50% 55d)
    cfg_c55 = make_market_config("crypto", "1d", 1.0); cfg_c55.entry_lookback = 55
    cfg_u55 = make_market_config("us", "1d", 1.0); cfg_u55.entry_lookback = 55
    c_55 = run_backtest_with_leader_filter(crypto, "BTCUSDT", cfg_c55, 50)
    u_55 = run_backtest_with_leader_filter(us, "SPY", cfg_u55, 50)
    c_55_oos = run_backtest_with_leader_filter(crypto, "BTCUSDT", cfg_c55, 50, start_ms=split_c)
    u_55_oos = run_backtest_with_leader_filter(us, "SPY", cfg_u55, 50, start_ms=split_u)

    print("\n=== 3. EXP #44: PYSYSTEMTRADE DUAL-SPEED (50% 20d + 50% 55d) ===")
    print("  Crypto 55d alone Full:", c_55["stats"]["total_return_pct"], "PF:", c_55["stats"]["profit_factor"], "S:", c_55["stats"]["sharpe"], "DD:", c_55["stats"]["max_drawdown_pct"], "| OOS:", c_55_oos["stats"]["total_return_pct"], "S:", c_55_oos["stats"]["sharpe"])
    print("  Crypto 20d+55d Blend Full:", combine_equity_curves(c_20["equity_curve"], c_55["equity_curve"]))
    print("  Crypto 20d+55d Blend OOS :", combine_equity_curves(c_20_oos["equity_curve"], c_55_oos["equity_curve"]))
    print("  US     55d alone Full:", u_55["stats"]["total_return_pct"], "PF:", u_55["stats"]["profit_factor"], "S:", u_55["stats"]["sharpe"], "DD:", u_55["stats"]["max_drawdown_pct"], "| OOS:", u_55_oos["stats"]["total_return_pct"], "S:", u_55_oos["stats"]["sharpe"])
    print("  US     20d+55d Blend Full:", combine_equity_curves(u_20["equity_curve"], u_55["equity_curve"]))
    print("  US     20d+55d Blend OOS :", combine_equity_curves(u_20_oos["equity_curve"], u_55_oos["equity_curve"]))

    # 4. Exp #45: Freqtrade 3-day Per-Symbol Stoploss Cooldown
    print("\n=== 4. EXP #45: FREQTRADE 3-DAY PER-SYMBOL STOPLOSS COOLDOWN ===")
    c_cd = run_with_cooldown(crypto, "BTCUSDT", make_market_config("crypto", "1d", 1.0), 3)
    c_cd_oos = run_with_cooldown(crypto, "BTCUSDT", make_market_config("crypto", "1d", 1.0), 3, start_ms=split_c)
    u_cd = run_with_cooldown(us, "SPY", make_market_config("us", "1d", 1.0), 3)
    u_cd_oos = run_with_cooldown(us, "SPY", make_market_config("us", "1d", 1.0), 3, start_ms=split_u)
    print("  Crypto Base vs CD3 Full:", c_20["stats"]["total_return_pct"], "->", c_cd["stats"]["total_return_pct"], "| DD:", c_20["stats"]["max_drawdown_pct"], "->", c_cd["stats"]["max_drawdown_pct"], "| OOS:", c_20_oos["stats"]["total_return_pct"], "->", c_cd_oos["stats"]["total_return_pct"], "S:", c_20_oos["stats"]["sharpe"], "->", c_cd_oos["stats"]["sharpe"])
    print("  US     Base vs CD3 Full:", u_20["stats"]["total_return_pct"], "->", u_cd["stats"]["total_return_pct"], "| DD:", u_20["stats"]["max_drawdown_pct"], "->", u_cd["stats"]["max_drawdown_pct"], "| OOS:", u_20_oos["stats"]["total_return_pct"], "->", u_cd_oos["stats"]["total_return_pct"], "S:", u_20_oos["stats"]["sharpe"], "->", u_cd_oos["stats"]["sharpe"])


if __name__ == "__main__":
    main()
