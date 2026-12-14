"""
Multi-Market Pre-Registered Experiment #43 Backtester (Crypto via Binance + US Stocks + HK Stocks).

Usage:
    python -u backtest_43.py --market all --interval 1d --start 2021-01-01
    python -u backtest_43.py --market crypto --interval 1d
    python -u backtest_43.py --market us --interval 1d
    python -u backtest_43.py --market hk --interval 1d
"""

import argparse
import concurrent.futures
import json
import os
import sys
from datetime import datetime, timezone
from typing import Dict, List

from binance_client import BinancePublicClient
from equity_client import DEFAULT_HK_UNIVERSE, DEFAULT_US_UNIVERSE, YahooEquityClient
from strategy_43 import DEFAULT_UNIVERSE, StrategyConfig, run_portfolio_backtest


def make_market_config(market: str, interval: str, cost_multiplier: float = 1.0, signal_delay_bars: int = 0) -> StrategyConfig:
    if market == "crypto":
        return StrategyConfig(
            name="exp43_crypto_binance",
            interval=interval,
            initial_equity=1400.0,
            risk_pct_per_trade=0.01,
            max_positions=4,
            max_leverage=5.0,
            max_margin_frac_per_pos=0.22,
            min_atr_pct=0.006,
            taker_fee_rate=0.0005,   # Binance Futures taker 0.05%/side
            entry_slip_rate=0.0005,
            sl_slip_major=0.0010,
            sl_slip_alt=0.0030,
            funding_per_8h=0.00005,
            cost_multiplier=cost_multiplier,
            allow_short=True,
            signal_delay_bars=signal_delay_bars,
        )
    elif market == "us":
        return StrategyConfig(
            name="exp43_us_stocks",
            interval="1d",
            initial_equity=1400.0,
            risk_pct_per_trade=0.01,
            max_positions=4,
            max_leverage=1.0,        # Cash account (no margin drag)
            max_margin_frac_per_pos=0.25,
            min_atr_pct=0.004,
            taker_fee_rate=0.0002,   # US broker comm + spread ~0.02%/side
            entry_slip_rate=0.0005,
            sl_slip_major=0.0010,
            sl_slip_alt=0.0010,
            funding_per_8h=0.0,
            cost_multiplier=cost_multiplier,
            allow_short=False,       # Equities long-only (no short borrow fees)
            signal_delay_bars=signal_delay_bars,
        )
    else:  # hk
        return StrategyConfig(
            name="exp43_hk_stocks",
            interval="1d",
            initial_equity=1400.0,
            risk_pct_per_trade=0.01,
            max_positions=4,
            max_leverage=1.0,        # Cash account
            max_margin_frac_per_pos=0.25,
            min_atr_pct=0.006,
            taker_fee_rate=0.0013,   # HK stamp duty 0.10% + comm/levy ~0.03% per side
            entry_slip_rate=0.0005,
            sl_slip_major=0.0015,
            sl_slip_alt=0.0015,
            funding_per_8h=0.0,
            cost_multiplier=cost_multiplier,
            allow_short=False,       # HK retail cash long-only
            signal_delay_bars=signal_delay_bars,
        )


def fetch_crypto_concurrent(client: BinancePublicClient, symbols: List[str], interval: str, start_dt: datetime, end_dt: datetime) -> Dict[str, List[Dict]]:
    data: Dict[str, List[Dict]] = {}

    def _one(sym: str):
        return sym, client.fetch_klines_range_rest(sym, interval, start_dt, end_dt, sleep_sec=0.02)

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        futs = [ex.submit(_one, s) for s in symbols]
        for f in concurrent.futures.as_completed(futs):
            try:
                sym, candles = f.result()
                if len(candles) > 100:
                    data[sym] = candles
                    print(f"  [OK] {sym:10s}: {len(candles):5d} bars", flush=True)
            except Exception as exc:
                print(f"  [ERR] crypto fetch: {exc}", flush=True)
    return data


def fetch_equity_concurrent(client: YahooEquityClient, symbols: List[str], start_dt: datetime, end_dt: datetime) -> Dict[str, List[Dict]]:
    data: Dict[str, List[Dict]] = {}

    def _one(sym: str):
        return sym, client.fetch_history_cached(sym, "1d", start_dt, end_dt)

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        futs = [ex.submit(_one, s) for s in symbols]
        for f in concurrent.futures.as_completed(futs):
            try:
                sym, candles = f.result()
                if len(candles) > 100:
                    data[sym] = candles
                    print(f"  [OK] {sym:10s}: {len(candles):5d} bars", flush=True)
            except Exception as exc:
                print(f"  [ERR] equity fetch: {exc}", flush=True)
    return data


def print_block(title: str, stats: dict):
    print(f"\n  [{title}]", flush=True)
    if not stats or stats.get("trades", 0) == 0:
        print("    No trades.", flush=True)
        return
    print(
        f"    Trades: {stats['trades']} (W:{stats['wins']} L:{stats['losses']}, WR:{stats['win_rate_pct']}%) | "
        f"R:R={stats['rr_ratio']} (AvgW:{stats['avg_win_r']}R / AvgL:{stats['avg_loss_r']}R)",
        flush=True,
    )
    print(
        f"    Net PnL: ${stats['total_net_usd']:+.2f} ({stats['total_return_pct']:+.2f}%) | "
        f"Final Eq: ${stats['final_equity']:.2f} | MaxDD: -{stats['max_drawdown_pct']:.2f}%",
        flush=True,
    )
    print(
        f"    Expectancy: ${stats['expectancy_usd']:+.2f}/trade ({stats['avg_r']:+.3f}R) | "
        f"PF: {stats['profit_factor']} | Sharpe: {stats['sharpe']} | t-stat: {stats['t_stat']}",
        flush=True,
    )
    print(f"    Fees: ${stats['total_fees_usd']:.2f} | Funding: ${stats['total_funding_usd']:.2f}", flush=True)
    if stats.get("yearly_pnl"):
        yr_str = ", ".join(f"{y}: ${v:+.2f}" for y, v in stats["yearly_pnl"].items())
        print(f"    Yearly: {yr_str}", flush=True)


def run_market_suite(market: str, universe_data: Dict[str, List[Dict]], interval: str) -> Dict:
    all_open_ts = sorted({c["open_time"] for cs in universe_data.values() for c in cs})
    oos_split_ms = all_open_ts[int(len(all_open_ts) * 0.70)]
    split_str = datetime.fromtimestamp(oos_split_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")
    first_str = datetime.fromtimestamp(all_open_ts[0] / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")
    last_str = datetime.fromtimestamp(all_open_ts[-1] / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")

    print("\n" + "=" * 76, flush=True)
    print(f"  MARKET: {market.upper()} ({len(universe_data)} symbols | {first_str} -> {last_str} | OOS >= {split_str})", flush=True)
    print("=" * 76, flush=True)

    res_gross = run_portfolio_backtest(universe_data, make_market_config(market, interval, cost_multiplier=0.0))
    print_block("Step 0: Gross Edge (0 Fee, 0 Slip, 0 Funding)", res_gross["stats"])

    res_1x = run_portfolio_backtest(universe_data, make_market_config(market, interval, cost_multiplier=1.0))
    print_block("Full Sample (1x Realistic Market Cost)", res_1x["stats"])

    res_2x = run_portfolio_backtest(universe_data, make_market_config(market, interval, cost_multiplier=2.0))
    print_block("Gate 3: 2x Cost Stress Test", res_2x["stats"])

    res_delay = run_portfolio_backtest(universe_data, make_market_config(market, interval, cost_multiplier=1.0, signal_delay_bars=1))
    print_block("Gate 1b: +1 Bar Delayed Execution (1x Cost)", res_delay["stats"])

    res_is = run_portfolio_backtest(universe_data, make_market_config(market, interval, cost_multiplier=1.0), end_ms=oos_split_ms - 1)
    res_oos = run_portfolio_backtest(universe_data, make_market_config(market, interval, cost_multiplier=1.0), start_ms=oos_split_ms)
    print_block(f"In-Sample ({first_str} -> {split_str})", res_is["stats"])
    print_block(f"Gate 4: Out-of-Sample Blind ({split_str} -> {last_str})", res_oos["stats"])

    return {
        "market": market,
        "symbols": sorted(universe_data.keys()),
        "span": [first_str, last_str],
        "oos_split": split_str,
        "gross_0x": res_gross["stats"],
        "base_1x": res_1x["stats"],
        "stress_2x": res_2x["stats"],
        "delayed_1x": res_delay["stats"],
        "in_sample": res_is["stats"],
        "out_of_sample": res_oos["stats"],
    }


def main():
    parser = argparse.ArgumentParser(description="Multi-Market Experiment #43 Backtester")
    parser.add_argument("--market", default="all", choices=["crypto", "us", "hk", "all"])
    parser.add_argument("--interval", default="1d", choices=["1d", "4h"])
    parser.add_argument("--start", default="2021-01-01")
    args = parser.parse_args()

    base_dir = os.path.dirname(os.path.abspath(__file__))
    cache_dir = os.path.join(base_dir, "data")
    start_dt = datetime.strptime(args.start, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    end_dt = datetime.now(timezone.utc)

    markets = ["crypto", "us", "hk"] if args.market == "all" else [args.market]
    all_reports = {}

    for m in markets:
        if m == "crypto":
            b_client = BinancePublicClient(prefer_futures=True, cache_dir=cache_dir)
            mode, url = b_client.detect_endpoint()
            print(f"\n[Crypto] Binance endpoint: {mode} ({url})", flush=True)
            data = fetch_crypto_concurrent(b_client, DEFAULT_UNIVERSE, args.interval, start_dt, end_dt)
            if data:
                all_reports["crypto"] = run_market_suite("crypto", data, args.interval)
        elif m == "us":
            y_client = YahooEquityClient(cache_dir=cache_dir)
            print("\n[US Stocks] Fetching Yahoo Finance daily bars...", flush=True)
            data = fetch_equity_concurrent(y_client, DEFAULT_US_UNIVERSE, start_dt, end_dt)
            if data:
                all_reports["us"] = run_market_suite("us", data, "1d")
        elif m == "hk":
            y_client = YahooEquityClient(cache_dir=cache_dir)
            print("\n[HK Stocks] Fetching Yahoo Finance daily bars...", flush=True)
            data = fetch_equity_concurrent(y_client, DEFAULT_HK_UNIVERSE, start_dt, end_dt)
            if data:
                all_reports["hk"] = run_market_suite("hk", data, "1d")

    out_dir = os.path.join(base_dir, "reports")
    os.makedirs(out_dir, exist_ok=True)
    out_path = os.path.join(out_dir, f"exp43_multimarket_{args.interval}.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(all_reports, f, indent=2, ensure_ascii=False)
    print(f"\nSaved multi-market report to {out_path}", flush=True)


if __name__ == "__main__":
    main()
