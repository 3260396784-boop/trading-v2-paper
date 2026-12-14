"""
Pre-Registered Experiment #46: Synergy Combinations (6-Year Real Data 2021-2026)

Combo A: Cross-Market (50% Crypto + 50% US) x Dual-Speed (20d + 55d) + Leader EMA50
Combo B: Risk-Parity Allocation (35% Crypto + 65% US) x Dual-Speed (20d + 55d) + Leader EMA50
Combo C: Single-Sleeve Dynamic Conviction Sizing (0.75% risk on 20d-only, 1.25% risk on 20d+55d resonance)
         + Nautilus-style 3% portfolio open-risk cap, combined Crypto + US.
"""

import math
import os
from typing import Dict, List, Optional, Tuple

from backtest_43 import make_market_config
from equity_client import DEFAULT_US_UNIVERSE
from exp43b_research import load_cached_daily, run_backtest_with_leader_filter
from exp44_45_github_lessons import combine_equity_curves, monte_carlo_shuffle
from risk_guard import compute_sleeve_open_risk
from strategy_43 import (
    DEFAULT_UNIVERSE,
    StrategyConfig,
    TradeRecord,
    compute_atr,
    compute_ema,
    compute_position_size,
    compute_stats,
    evaluate_entry_signal,
    get_sl_slippage,
    update_trailing_stop,
)


def blend_curves_weighted(
    curves: List[Tuple[List[Tuple[int, float]], float, float]]
) -> Dict:
    """
    Combine N equity curves with weights. Each tuple: (curve, orig_init, alloc_capital).
    Returns portfolio metrics including Sharpe, t-stat, MaxDD, return.
    """
    day_maps = []
    all_days = set()
    for eq, orig_init, alloc in curves:
        dm = {ts // 86_400_000: (v / orig_init) * alloc for ts, v in eq}
        day_maps.append((dm, alloc))
        all_days.update(dm.keys())

    days = sorted(all_days)
    last_vals = [alloc for _, alloc in day_maps]
    total_init = sum(last_vals)
    prev_tot = total_init
    peak = total_init
    mdd = 0.0
    daily_rets = []

    for d in days:
        for i, (dm, _) in enumerate(day_maps):
            if d in dm:
                last_vals[i] = dm[d]
        tot = sum(last_vals)
        if tot > peak:
            peak = tot
        dd = (peak - tot) / peak if peak > 0 else 0.0
        if dd > mdd:
            mdd = dd
        if prev_tot > 0:
            daily_rets.append((tot - prev_tot) / prev_tot)
        prev_tot = tot

    mean_r = sum(daily_rets) / len(daily_rets)
    std_r = math.sqrt(sum((r - mean_r) ** 2 for r in daily_rets) / max(1, len(daily_rets) - 1))
    sharpe = (mean_r / std_r) * math.sqrt(365.0) if std_r > 0 else 0.0
    t_stat = (mean_r / std_r) * math.sqrt(len(daily_rets)) if std_r > 0 else 0.0
    final_eq = sum(last_vals)
    return {
        "final_eq": round(final_eq, 2),
        "ret_pct": round((final_eq / total_init - 1.0) * 100.0, 2),
        "max_dd_pct": round(mdd * 100.0, 2),
        "sharpe": round(sharpe, 2),
        "t_stat": round(t_stat, 2),
    }


def run_combo_c_conviction(
    data: Dict[str, List[Dict]],
    leader: str,
    cfg: StrategyConfig,
    base_risk_pct: float = 0.0075,
    boost_risk_pct: float = 0.0125,
    max_open_risk_pct: float = 3.0,
    start_ms: Optional[int] = None,
    end_ms: Optional[int] = None,
) -> Dict:
    """
    Combo C: Single-sleeve unified engine with:
    - Leader EMA(50) macro regime gate
    - Dynamic conviction sizing: 0.75% risk on 20d breakout, 1.25% on 20d+55d dual-speed resonance
    - Nautilus-style portfolio open-risk cap <= 3.0% (trailing stop past breakeven frees budget!)
    """
    leader_bars = data.get(leader, [])
    leader_emas = compute_ema([c["close"] for c in leader_bars], 50)
    leader_regime = {
        c["open_time"]: ("BULL" if c["close"] > leader_emas[i] else "BEAR")
        for i, c in enumerate(leader_bars)
        if leader_emas[i] is not None
    }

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
    open_pos, pending = {}, {}
    trades, eq_curve = [], []
    last_regime = None
    cur_day, day_start, halted = None, equity, False

    for ts in timeline:
        if ts in leader_regime:
            last_regime = leader_regime[ts]
        day_id = ts // 86_400_000
        if cur_day != day_id:
            cur_day, day_start, halted = day_id, equity, False

        # 1. Pending fills at bar OPEN
        for sym, pend in list(pending.items()):
            pending.pop(sym, None)
            if sym in open_pos or halted or len(open_pos) >= cfg.max_positions or ts not in pre[sym]["ts_to_idx"]:
                continue
            bar = pre[sym]["candles"][pre[sym]["ts_to_idx"][ts]]
            slip = cfg.entry_slip_rate * cfg.cost_multiplier
            fp = bar["open"] * (1 + slip) if pend["side"] == "LONG" else bar["open"] * (1 - slip)

            # Conviction-based risk sizing
            local_cfg = StrategyConfig(**{**cfg.__dict__, "risk_pct_per_trade": pend["risk_pct"]})
            qty, notional, margin, prisk = compute_position_size(equity, fp, pend["stop_dist"], local_cfg)
            if qty <= 0 or sum(p["margin"] for p in open_pos.values()) + margin > equity * 0.90:
                continue

            # Nautilus open-risk budget cap (only counts remaining downside risk below entry!)
            fake_sleeve = {"cash_equity": equity, "positions": open_pos}
            cur_or_usd, _ = compute_sleeve_open_risk(fake_sleeve)
            if equity > 0 and (cur_or_usd + prisk) / equity * 100.0 > max_open_risk_pct + 1e-6:
                continue

            ef = notional * cfg.taker_fee_rate * cfg.cost_multiplier
            isl = fp - pend["stop_dist"] if pend["side"] == "LONG" else fp + pend["stop_dist"]
            open_pos[sym] = {
                "symbol": sym, "side": pend["side"], "entry_time": ts, "entry_price": fp,
                "qty": qty, "notional": notional, "margin": margin, "planned_risk": prisk,
                "entry_fee": ef, "stop_price": isl, "init_stop": isl, "highest": fp, "lowest": fp,
                "funding_paid": 0.0, "bars_held": 0, "unrealized_pnl": 0.0,
            }
            equity -= ef

        # 2. Exits & trailing stop updates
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
                trades.append(TradeRecord(sym, pos["side"], pos["entry_time"], ts, pos["entry_price"], ep, pos["qty"], pos["notional"], pos["planned_risk"], gp, pos["entry_fee"] + xf, pos["funding_paid"], npnl, npnl / pos["planned_risk"], "STOP", pos["bars_held"]))
                del open_pos[sym]
            else:
                if atr and atr > 0:
                    pos["stop_price"], pos["highest"], pos["lowest"] = update_trailing_stop(pos["side"], pos["stop_price"], bar["high"], bar["low"], pos["highest"], pos["lowest"], atr, cfg)
                pos["unrealized_pnl"] = (bar["close"] - pos["entry_price"]) * pos["qty"] if pos["side"] == "LONG" else (pos["entry_price"] - bar["close"]) * pos["qty"]

        if day_start > 0 and (equity - day_start) / day_start <= -cfg.daily_dd_limit_pct:
            halted = True

        # 3. Signals (20d breakout + check 55d dual-speed resonance)
        if not halted and len(open_pos) < cfg.max_positions and last_regime:
            for sym, d in pre.items():
                if sym in open_pos or sym in pending or ts not in d["ts_to_idx"]:
                    continue
                idx = d["ts_to_idx"][ts]
                sig = evaluate_entry_signal(d["candles"], idx, d["atrs"], None, cfg)
                if sig is None:
                    continue
                if (sig["side"] == "LONG" and last_regime != "BULL") or (sig["side"] == "SHORT" and last_regime != "BEAR"):
                    continue
                # Check 55-bar dual-speed resonance
                dual55 = False
                if idx >= 56:
                    w55 = d["candles"][idx - 55 : idx]
                    c_close = d["candles"][idx]["close"]
                    if (sig["side"] == "LONG" and c_close > max(b["high"] for b in w55)) or (sig["side"] == "SHORT" and c_close < min(b["low"] for b in w55)):
                        dual55 = True
                sig["risk_pct"] = boost_risk_pct if dual55 else base_risk_pct
                pending[sym] = sig

        upnl = sum(p["unrealized_pnl"] for p in open_pos.values())
        eq_curve.append((ts, equity + upnl))

    return {"trades": trades, "equity_curve": eq_curve, "stats": compute_stats(trades, eq_curve, cfg.initial_equity)}


def main():
    cdir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
    crypto = load_cached_daily(cdir, "", DEFAULT_UNIVERSE)
    us = load_cached_daily(cdir, "eq_", DEFAULT_US_UNIVERSE)
    ts_c = sorted({c["open_time"] for cs in crypto.values() for c in cs}); split_c = ts_c[int(len(ts_c) * 0.70)]
    ts_u = sorted({c["open_time"] for cs in us.values() for c in cs}); split_u = ts_u[int(len(ts_u) * 0.70)]

    def _run_pair(cm, split_flag=False):
        sc = split_c if split_flag else None
        su = split_u if split_flag else None
        c20 = run_backtest_with_leader_filter(crypto, "BTCUSDT", make_market_config("crypto", "1d", cm), 50, start_ms=sc)
        u20 = run_backtest_with_leader_filter(us, "SPY", make_market_config("us", "1d", cm), 50, start_ms=su)
        cfg_c55 = make_market_config("crypto", "1d", cm); cfg_c55.entry_lookback = 55
        cfg_u55 = make_market_config("us", "1d", cm); cfg_u55.entry_lookback = 55
        c55 = run_backtest_with_leader_filter(crypto, "BTCUSDT", cfg_c55, 50, start_ms=sc)
        u55 = run_backtest_with_leader_filter(us, "SPY", cfg_u55, 50, start_ms=su)
        cc = run_combo_c_conviction(crypto, "BTCUSDT", make_market_config("crypto", "1d", cm), start_ms=sc)
        uc = run_combo_c_conviction(us, "SPY", make_market_config("us", "1d", cm), start_ms=su)
        return c20, u20, c55, u55, cc, uc

    for label, cm, is_oos in [("FULL 6-YEAR (1x Cost)", 1.0, False), ("2x COST STRESS", 2.0, False), ("OOS BLIND 2025-26 (1x Cost)", 1.0, True)]:
        c20, u20, c55, u55, cc, uc = _run_pair(cm, is_oos)
        print(f"\n================ {label} ================")
        base_5050 = blend_curves_weighted([(c20["equity_curve"], 1400, 1400), (u20["equity_curve"], 1400, 1400)])
        combo_a = blend_curves_weighted([(c20["equity_curve"], 1400, 700), (c55["equity_curve"], 1400, 700), (u20["equity_curve"], 1400, 700), (u55["equity_curve"], 1400, 700)])
        combo_b = blend_curves_weighted([(c20["equity_curve"], 1400, 490), (c55["equity_curve"], 1400, 490), (u20["equity_curve"], 1400, 910), (u55["equity_curve"], 1400, 910)])
        combo_c_5050 = blend_curves_weighted([(cc["equity_curve"], 1400, 1400), (uc["equity_curve"], 1400, 1400)])
        combo_c_rp = blend_curves_weighted([(cc["equity_curve"], 1400, 980), (uc["equity_curve"], 1400, 1820)])
        print(f"  Baseline (#43b2 50/50 20d)       : {base_5050}")
        print(f"  Combo A  (50/50 x 20d+55d)       : {combo_a}")
        print(f"  Combo B  (35/65 RP x 20d+55d)    : {combo_b}")
        print(f"  Combo C1 (50/50 Conviction+Guard): {combo_c_5050}")
        print(f"  Combo C2 (35/65 Conviction+Guard): {combo_c_rp}")
        if label.startswith("FULL"):
            print(f"    -> Combo C Crypto alone: ret={cc['stats']['total_return_pct']}% PF={cc['stats']['profit_factor']} S={cc['stats']['sharpe']} DD=-{cc['stats']['max_drawdown_pct']}%")
            print(f"    -> Combo C US     alone: ret={uc['stats']['total_return_pct']}% PF={uc['stats']['profit_factor']} S={uc['stats']['sharpe']} DD=-{uc['stats']['max_drawdown_pct']}%")
            print(f"    -> Combo C Crypto+US MC 95% DD:", monte_carlo_shuffle(cc["trades"] + uc["trades"], 2800.0))


if __name__ == "__main__":
    main()
