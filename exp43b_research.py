"""
Pre-Registered Experiment #43b:
- #43b1: Daily Donchian-20 + Asset EMA(50) filter (Crypto & US)
- #43b2: Daily Donchian-20 + Leader Regime filter (BTC EMA50 for Crypto, SPY EMA50 for US)
- #43b3: Binance Crypto 4h Donchian-20 (baseline & EMA50) over 4 years (2023-2026)

Strict anti-overfitting: locked rules before viewing results, 70/30 chronological OOS blind split,
Step 0 Gross Edge + 1x Cost + 2x Cost Stress + +1 Bar Delayed Execution.
"""

import argparse
import concurrent.futures
import json
import os
from datetime import datetime, timezone
from typing import Dict, List, Optional

from backtest_43 import make_market_config, print_block
from binance_client import BinancePublicClient
from equity_client import DEFAULT_US_UNIVERSE, YahooEquityClient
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
    run_portfolio_backtest,
    update_trailing_stop,
)


def run_backtest_with_leader_filter(
    symbol_candles: Dict[str, List[Dict]],
    leader_symbol: str,
    cfg: StrategyConfig,
    leader_ema_period: int = 50,
    start_ms: Optional[int] = None,
    end_ms: Optional[int] = None,
) -> Dict:
    """Same exact engine as run_portfolio_backtest, adding a macro leader EMA regime filter."""
    leader_bars = symbol_candles.get(leader_symbol, [])
    leader_closes = [c["close"] for c in leader_bars]
    leader_emas = compute_ema(leader_closes, leader_ema_period)
    leader_regime: Dict[int, str] = {}
    for i, c in enumerate(leader_bars):
        em = leader_emas[i]
        if em is not None:
            leader_regime[c["open_time"]] = "BULL" if c["close"] > em else "BEAR"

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
    interval_hours = 24.0 if cfg.interval == "1d" else 4.0
    funding_per_bar = cfg.funding_per_8h * (interval_hours / 8.0) * cfg.cost_multiplier

    equity = cfg.initial_equity
    open_positions: Dict[str, Dict] = {}
    pending_signals: Dict[str, Dict] = {}
    trades: List[TradeRecord] = []
    equity_curve = []
    current_day = None
    day_start_equity = equity
    halted_today = False
    last_regime = None

    for ts in timeline:
        if ts in leader_regime:
            last_regime = leader_regime[ts]

        day_id = ts // 86_400_000
        if current_day != day_id:
            current_day = day_id
            day_start_equity = equity
            halted_today = False

        # 1. Process pending entries at bar OPEN
        for sym, pend in list(pending_signals.items()):
            if sym not in pre or ts not in pre[sym]["ts_to_idx"]:
                continue
            if pend["countdown"] > 0:
                pend["countdown"] -= 1
                continue
            pending_signals.pop(sym, None)
            if sym in open_positions or halted_today or len(open_positions) >= cfg.max_positions:
                continue
            bar = pre[sym]["candles"][pre[sym]["ts_to_idx"][ts]]
            slip = cfg.entry_slip_rate * cfg.cost_multiplier
            fill_price = bar["open"] * (1.0 + slip) if pend["side"] == "LONG" else bar["open"] * (1.0 - slip)
            qty, notional, margin, planned_risk = compute_position_size(equity, fill_price, pend["stop_dist"], cfg)
            used_margin = sum(p["margin"] for p in open_positions.values())
            if qty <= 0 or used_margin + margin > equity * 0.90:
                continue
            entry_fee = notional * cfg.taker_fee_rate * cfg.cost_multiplier
            init_stop = fill_price - pend["stop_dist"] if pend["side"] == "LONG" else fill_price + pend["stop_dist"]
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

        # 2. Check stops & update trailing stops
        for sym in list(open_positions.keys()):
            if sym not in pre or ts not in pre[sym]["ts_to_idx"]:
                continue
            pos = open_positions[sym]
            idx = pre[sym]["ts_to_idx"][ts]
            bar = pre[sym]["candles"][idx]
            atr = pre[sym]["atrs"][idx]
            pos["bars_held"] += 1
            if funding_per_bar > 0:
                f_cost = pos["notional"] * funding_per_bar
                pos["funding_paid"] += f_cost
                equity -= f_cost

            stop = pos["stop_price"]
            hit = False
            raw_exit = stop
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
                sl_slip = get_sl_slippage(sym, cfg)
                exit_price = raw_exit * (1.0 - sl_slip) if pos["side"] == "LONG" else raw_exit * (1.0 + sl_slip)
                exit_fee = pos["qty"] * exit_price * cfg.taker_fee_rate * cfg.cost_multiplier
                gross_pnl = (
                    (exit_price - pos["entry_price"]) * pos["qty"]
                    if pos["side"] == "LONG"
                    else (pos["entry_price"] - exit_price) * pos["qty"]
                )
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
            elif atr is not None and atr > 0:
                pos["stop_price"], pos["highest"], pos["lowest"] = update_trailing_stop(
                    pos["side"], pos["stop_price"], bar["high"], bar["low"], pos["highest"], pos["lowest"], atr, cfg
                )

        if day_start_equity > 0 and (equity - day_start_equity) / day_start_equity <= -cfg.daily_dd_limit_pct:
            halted_today = True

        # 3. Evaluate entry signals gated by leader regime
        if not halted_today and len(open_positions) < cfg.max_positions and last_regime is not None:
            for sym, data in pre.items():
                if sym in open_positions or sym in pending_signals or ts not in data["ts_to_idx"]:
                    continue
                sig = evaluate_entry_signal(data["candles"], data["ts_to_idx"][ts], data["atrs"], data["emas"], cfg)
                if sig is None:
                    continue
                if sig["side"] == "LONG" and last_regime != "BULL":
                    continue
                if sig["side"] == "SHORT" and last_regime != "BEAR":
                    continue
                sig["countdown"] = cfg.signal_delay_bars
                pending_signals[sym] = sig

        unrealized = 0.0
        for sym, pos in open_positions.items():
            if ts in pre[sym]["ts_to_idx"]:
                px = pre[sym]["candles"][pre[sym]["ts_to_idx"][ts]]["close"]
                unrealized += (px - pos["entry_price"]) * pos["qty"] if pos["side"] == "LONG" else (pos["entry_price"] - px) * pos["qty"]
        equity_curve.append((ts, equity + unrealized))

    return {"trades": trades, "equity_curve": equity_curve, "stats": compute_stats(trades, equity_curve, cfg.initial_equity)}


def load_cached_daily(cache_dir: str, prefix: str, symbols: List[str]) -> Dict[str, List[Dict]]:
    out = {}
    files = os.listdir(cache_dir)
    for sym in symbols:
        safe = sym.replace(".", "_")
        pat = f"{prefix}{safe}_1d_"
        matches = [f for f in files if f.startswith(pat) and f.endswith(".json")]
        if matches:
            matches.sort()
            with open(os.path.join(cache_dir, matches[-1]), "r", encoding="utf-8") as f:
                out[sym] = json.load(f)
    return out


def eval_suite(label: str, data: Dict[str, List[Dict]], market: str, interval: str, use_ema: bool, leader: Optional[str]):
    all_ts = sorted({c["open_time"] for cs in data.values() for c in cs})
    oos_split_ms = all_ts[int(len(all_ts) * 0.70)]
    s_first = datetime.fromtimestamp(all_ts[0] / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")
    s_split = datetime.fromtimestamp(oos_split_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")
    s_last = datetime.fromtimestamp(all_ts[-1] / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")

    def _run(cm=1.0, delay=0, start_ms=None, end_ms=None):
        cfg = make_market_config(market, interval, cost_multiplier=cm, signal_delay_bars=delay)
        cfg.use_ema_filter = use_ema
        if leader:
            return run_backtest_with_leader_filter(data, leader, cfg, 50, start_ms, end_ms)["stats"]
        return run_portfolio_backtest(data, cfg, start_ms, end_ms)["stats"]

    print("\n" + "=" * 78, flush=True)
    print(f"  {label} | {s_first} -> {s_last} | OOS >= {s_split}", flush=True)
    print("=" * 78, flush=True)
    st0 = _run(cm=0.0)
    st1 = _run(cm=1.0)
    st2 = _run(cm=2.0)
    std = _run(cm=1.0, delay=1)
    st_oos = _run(cm=1.0, start_ms=oos_split_ms)
    print_block("Step 0 Gross (0x)", st0)
    print_block("Full Sample (1x Cost)", st1)
    print_block("Gate 3: 2x Cost Stress", st2)
    print_block("Gate 1b: +1 Bar Delay", std)
    print_block(f"Gate 4: OOS Blind ({s_split} -> {s_last})", st_oos)
    return {"gross": st0, "base_1x": st1, "stress_2x": st2, "delay_1x": std, "oos": st_oos}


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--part", choices=["daily", "4h"], required=True)
    args = p.parse_args()

    base_dir = os.path.dirname(os.path.abspath(__file__))
    cache_dir = os.path.join(base_dir, "data")
    rep_dir = os.path.join(base_dir, "reports")
    os.makedirs(rep_dir, exist_ok=True)

    if args.part == "daily":
        crypto_data = load_cached_daily(cache_dir, "", DEFAULT_UNIVERSE)
        us_data = load_cached_daily(cache_dir, "eq_", DEFAULT_US_UNIVERSE)
        print(f"Loaded cached daily data: Crypto={len(crypto_data)}, US={len(us_data)}", flush=True)
        res = {
            "43b1_crypto_ema50": eval_suite("#43b1 CRYPTO Daily + Asset EMA50", crypto_data, "crypto", "1d", True, None),
            "43b2_crypto_btc_regime": eval_suite("#43b2 CRYPTO Daily + BTC EMA50 Regime", crypto_data, "crypto", "1d", False, "BTCUSDT"),
            "43b1_us_ema50": eval_suite("#43b1 US Daily + Asset EMA50", us_data, "us", "1d", True, None),
            "43b2_us_spy_regime": eval_suite("#43b2 US Daily + SPY EMA50 Regime", us_data, "us", "1d", False, "SPY"),
        }
        with open(os.path.join(rep_dir, "exp43b_daily.json"), "w", encoding="utf-8") as f:
            json.dump(res, f, indent=2, ensure_ascii=False)
    else:
        client = BinancePublicClient(prefer_futures=True, cache_dir=cache_dir)
        mode, url = client.detect_endpoint()
        print(f"[4h] Binance endpoint: {mode} ({url})", flush=True)
        start_dt = datetime(2023, 1, 1, tzinfo=timezone.utc)
        end_dt = datetime.now(timezone.utc)
        data_4h = {}

        def _one(sym: str):
            return sym, client.fetch_klines_range_rest(sym, "4h", start_dt, end_dt, sleep_sec=0.02)

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
            for f in concurrent.futures.as_completed([ex.submit(_one, s) for s in DEFAULT_UNIVERSE]):
                try:
                    sym, bars = f.result()
                    if len(bars) > 500:
                        data_4h[sym] = bars
                        print(f"  [OK] {sym:10s}: {len(bars):5d} 4h bars", flush=True)
                except Exception as exc:
                    print(f"  [ERR] 4h fetch: {exc}", flush=True)

        res = {
            "43b3_crypto_4h_base": eval_suite("#43b3a CRYPTO 4h Donchian20 Baseline", data_4h, "crypto", "4h", False, None),
            "43b3_crypto_4h_btc_regime": eval_suite("#43b3b CRYPTO 4h + BTC EMA50 Regime", data_4h, "crypto", "4h", False, "BTCUSDT"),
        }
        with open(os.path.join(rep_dir, "exp43b_4h.json"), "w", encoding="utf-8") as f:
            json.dump(res, f, indent=2, ensure_ascii=False)


if __name__ == "__main__":
    main()
