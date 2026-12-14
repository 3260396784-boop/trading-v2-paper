"""
Stage 1 Manual Trading Copilot ("以损定仓 + TP2 >= 2:1 + TP1 1/3 校验器").

Enforces Mentor's rules before placing any manual trade on Binance:
- Default risk $14 (1% of $1,400), hard cap $21 (1.5%).
- Main target TP2 R:R MUST be >= 2:1, else rejects and shows required entry price.
- TP1 strictly takes 1/3 off (never treated as main target).
- Fetches live Binance price when --entry is omitted.

Usage:
    python copilot.py --symbol BTCUSDT --side LONG --sl 88000 --tp1 92500 --tp2 96500
    python copilot.py --symbol XMRUSDT --side LONG --entry 205 --sl 195 --tp1 218 --tp2 230 --risk 14
"""

import argparse
import sys

from binance_client import BinancePublicClient


def main():
    p = argparse.ArgumentParser(description="Manual Trade Risk & R:R Validator (Binance)")
    p.add_argument("--symbol", required=True)
    p.add_argument("--side", required=True, choices=["LONG", "SHORT", "long", "short"])
    p.add_argument("--entry", type=float, default=None, help="Omit to use live Binance price")
    p.add_argument("--sl", type=float, required=True)
    p.add_argument("--tp1", type=float, required=True)
    p.add_argument("--tp2", type=float, required=True)
    p.add_argument("--equity", type=float, default=1400.0)
    p.add_argument("--risk", type=float, default=14.0, help="Dollar risk (default $14, max $21)")
    p.add_argument("--leverage", type=float, default=5.0)
    args = p.parse_args()

    side = args.side.upper()
    sym = args.symbol.upper()
    entry = args.entry
    src = "manual"
    if entry is None:
        client = BinancePublicClient(prefer_futures=True)
        mode, _ = client.detect_endpoint()
        entry, _ = client.get_mark_or_last_price(sym)
        src = f"live Binance ({mode})"

    risk_pct = (args.risk / args.equity) * 100.0
    print("=" * 64)
    print(f"  Stage 1 Manual Copilot | {sym} {side} | Entry: {entry:.6f} ({src})")
    print("=" * 64)

    if args.risk > args.equity * 0.015 + 1e-9:
        print(f"  [RED ALERT - REJECTED] Risk ${args.risk:.2f} ({risk_pct:.2f}%) exceeds 1.5% cap (${args.equity*0.015:.2f})!")
        sys.exit(2)

    if side == "LONG":
        stop_dist = entry - args.sl
        tp1_dist = args.tp1 - entry
        tp2_dist = args.tp2 - entry
    else:
        stop_dist = args.sl - entry
        tp1_dist = entry - args.tp1
        tp2_dist = entry - args.tp2

    if stop_dist <= 0 or tp1_dist <= 0 or tp2_dist <= 0:
        print("  [REJECTED] Invalid SL/TP1/TP2 ordering for trade direction.")
        sys.exit(2)

    rr_tp1 = tp1_dist / stop_dist
    rr_tp2 = tp2_dist / stop_dist
    qty = args.risk / stop_dist
    notional = qty * entry
    margin = notional / args.leverage
    sl_pct = (stop_dist / entry) * 100.0

    tp1_qty = qty / 3.0
    tp2_qty = qty - tp1_qty
    est_profit_blended = tp1_qty * tp1_dist + tp2_qty * tp2_dist
    est_maker_fee = notional * 0.0002 * 2  # entry + exit maker

    print(f"  Risk Budget : ${args.risk:.2f} ({risk_pct:.2f}% of ${args.equity:.2f})")
    print(f"  Stop Loss   : {args.sl:.6f} (distance {sl_pct:.2f}%)")
    print(f"  TP1 (1/3)   : {args.tp1:.6f} (R:R {rr_tp1:.2f}:1) -> Qty {tp1_qty:.5f}")
    print(f"  TP2 (2/3)   : {args.tp2:.6f} (R:R {rr_tp2:.2f}:1) -> Qty {tp2_qty:.5f} [Main Target]")
    print(f"  Total Qty   : {qty:.5f} | Notional: ${notional:.2f} | Margin ({args.leverage:.0f}x): ${margin:.2f}")
    print(f"  Blended TP  : +${est_profit_blended:.2f} (est. Maker RT fee ~${est_maker_fee:.2f})")

    if rr_tp2 < 2.0:
        if side == "LONG":
            req_entry = (args.tp2 + 2.0 * args.sl) / 3.0
        else:
            req_entry = (args.tp2 + 2.0 * args.sl) / 3.0
        print(f"\n  [REJECTED] Main target TP2 R:R = {rr_tp2:.2f}:1 < 2.0:1!")
        print(f"  -> Lower/improve entry to {req_entry:.6f} or SKIP this setup.")
        sys.exit(1)

    print("\n  [APPROVED] Setup passes all Mentor rules (Risk <= 1.5%, TP2 >= 2:1).")
    print("=" * 64)


if __name__ == "__main__":
    main()
