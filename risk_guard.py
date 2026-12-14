"""
Engine-Level Risk Guard & Exchange Reconciler (Lessons from NautilusTrader & Production Perp Bots).

Provides deterministic pre-trade & portfolio-level safety rails:
1. Open-Risk Budget Cap (pysystemtrade / CTA style):
   Computes true remaining open risk across all active positions:
     open_risk = sum(max(0, (entry - stop) * qty)) for LONG
                 sum(max(0, (stop - entry) * qty)) for SHORT
   Once a Chandelier trailing stop moves past breakeven into profit, that position's
   open risk drops to $0 — automatically freeing risk budget for new trends without
   ever letting correlated losing positions stack above max_portfolio_risk_pct (3%).
2. Pre-Trade Price-Deviation / Slippage Protection:
   Rejects entries if live execution price has already gapped/spiked more than
   max_entry_gap_pct (default 3.0%) beyond the signal bar's closing price.
3. Live Exchange Position & Order Reconciler (ready for Binance Futures live migration):
   Compares local state positions against Binance /fapi/v2/positionRisk & /fapi/v1/openOrders
   to flag orphan positions or missing native stop-loss Algo orders.
"""

from typing import Dict, List, Tuple


def compute_position_open_risk(pos: Dict) -> float:
    """
    Remaining downside dollar risk on an open position relative to its current stop.
    Returns 0.0 once trailing stop has locked in profit past entry price.
    """
    entry = float(pos.get("entry_price", 0.0))
    stop = float(pos.get("stop_price", 0.0))
    qty = float(pos.get("qty", 0.0))
    if qty <= 0 or entry <= 0 or stop <= 0:
        return 0.0
    if pos.get("side") == "LONG":
        return max(0.0, (entry - stop) * qty)
    return max(0.0, (stop - entry) * qty)


def compute_sleeve_open_risk(sleeve: Dict) -> Tuple[float, float]:
    """Return (open_risk_usd, open_risk_pct_of_equity) for a sleeve."""
    positions = sleeve.get("positions", {})
    risk_usd = sum(compute_position_open_risk(p) for p in positions.values())
    eq = float(sleeve.get("cash_equity", 0.0)) + sum(
        float(p.get("unrealized_pnl", 0.0)) for p in positions.values()
    )
    risk_pct = (risk_usd / eq * 100.0) if eq > 0 else 0.0
    return risk_usd, risk_pct


def pre_trade_risk_check(
    sleeve: Dict,
    side: str,
    signal_close: float,
    live_price: float,
    new_trade_risk_usd: float,
    max_portfolio_open_risk_pct: float = 3.0,
    max_entry_gap_pct: float = 3.0,
) -> Tuple[bool, str]:
    """
    Deterministic pre-trade RiskEngine gate.
    Returns (approved, reason).
    """
    # 1. Pre-trade slippage / gap protection (avoid chasing flash spikes or overnight gaps)
    if signal_close > 0 and live_price > 0:
        adverse_gap_pct = (
            (live_price / signal_close - 1.0) * 100.0
            if side == "LONG"
            else (1.0 - live_price / signal_close) * 100.0
        )
        if adverse_gap_pct > max_entry_gap_pct:
            return False, f"滑点/跳空拦截({adverse_gap_pct:+.1f}%>{max_entry_gap_pct:.1f}%)"

    # 2. Portfolio open-risk budget cap (prevents correlated tail-loss stacking)
    cur_risk_usd, _ = compute_sleeve_open_risk(sleeve)
    eq = float(sleeve.get("cash_equity", 0.0)) + sum(
        float(p.get("unrealized_pnl", 0.0)) for p in sleeve.get("positions", {}).values()
    )
    if eq <= 0:
        return False, "账户净值异常"
    projected_pct = (cur_risk_usd + new_trade_risk_usd) / eq * 100.0
    if projected_pct > max_portfolio_open_risk_pct + 1e-6:
        return False, f"组合在途风险满({projected_pct:.1f}%>{max_portfolio_open_risk_pct:.1f}%)"

    return True, "OK"


def reconcile_live_positions(
    local_positions: Dict[str, Dict],
    exchange_positions: List[Dict],
    exchange_open_orders: List[Dict],
) -> List[str]:
    """
    NautilusTrader-inspired exchange state reconciler for future Binance live execution.
    Input: raw Binance /fapi/v2/positionRisk list and /fapi/v1/openOrders list.
    Returns list of discrepancy alerts (empty list = 100% synced & protected).
    """
    alerts: List[str] = []
    ex_active = {}
    for p in exchange_positions:
        amt = float(p.get("positionAmt", 0.0))
        if abs(amt) > 1e-12:
            ex_active[p["symbol"]] = amt

    stop_symbols = {
        o["symbol"]
        for o in exchange_open_orders
        if o.get("type") in ("STOP_MARKET", "STOP", "TRAILING_STOP_MARKET")
    }

    for sym, amt in ex_active.items():
        if sym not in local_positions:
            alerts.append(f"[ORPHAN EXCHANGE POS] {sym} amt={amt} exists on Binance but not in local state!")
        if sym not in stop_symbols:
            alerts.append(f"[UNPROTECTED POS] {sym} amt={amt} has NO native stop-loss order on Binance!")

    for sym in local_positions:
        if sym not in ex_active:
            alerts.append(f"[STALE LOCAL POS] {sym} exists locally but is already flat on Binance!")

    return alerts
