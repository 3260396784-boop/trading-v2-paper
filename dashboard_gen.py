"""
Visual Dashboard Generator for Dual-Track Trading & Market Intel Console (v3.5):
Implements all 20 audit improvements (P0 #1–6, P1 #7–10, P2 #11–16, P3 #17–20)
while preserving all 4 invariants:
  - Dual-ledger isolation & zero API keys
  - 4 optimistic bias disclosures
  - Win-rate vs 58.6% breakeven + Expectancy / PF primary scoring
  - Frozen Track 2 parameters (1% offset, 30m expiry, TP +1.5% / SL -2%, $5/$2.5 risk, 0.05%/side fee)
"""

import csv
import json
import math
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional


CST = timezone(timedelta(hours=8))


def _parse_utc_epoch(ts_str: str) -> Optional[float]:
    s = (ts_str or "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S UTC", "%Y-%m-%d %H:%M UTC", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            dt = datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            continue
    return None


def _parse_cst_epoch(ts_str: str) -> Optional[int]:
    s = (ts_str or "").strip().replace(" CST", "")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            dt = datetime.strptime(s, fmt).replace(tzinfo=CST)
            return int(dt.timestamp())
        except ValueError:
            continue
    return None


def _median(vals: List[float]) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    n = len(s)
    mid = n // 2
    return (s[mid] if n % 2 == 1 else (s[mid - 1] + s[mid]) / 2.0)


def _load_equity_history(equity_csv: str, max_points: int = 240) -> List[Dict]:
    """
    P0 #1: Group consecutive rows within <=120s into one cycle snapshot and
    carry forward each sleeve's last known equity/cash/open_positions so
    cross-minute writes never create phantom V-shaped drops to $4,200.
    """
    if not os.path.exists(equity_csv):
        return []
    raw_rows = []
    with open(equity_csv, "r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            ts_str = row.get("timestamp_utc", "")
            m = row.get("market", "")
            if m not in ("crypto", "us", "hk"):
                continue
            try:
                val = float(row.get("total_equity", ""))
            except (TypeError, ValueError):
                continue
            try:
                cash = float(row.get("cash_equity", ""))
            except (TypeError, ValueError):
                cash = val
            try:
                pos_cnt = int(float(row.get("open_positions", 0) or 0))
            except (TypeError, ValueError):
                pos_cnt = 0
            ep = _parse_utc_epoch(ts_str)
            if ep is None:
                continue
            raw_rows.append((ep, ts_str[:16], m, val, cash, pos_cnt))

    if not raw_rows:
        return []
    raw_rows.sort(key=lambda r: r[0])

    clusters: List[Dict] = []
    cur_ep = raw_rows[0][0]
    cur_ts = raw_rows[0][1]
    cur_vals: Dict[str, tuple] = {}
    for ep, ts_short, m, val, cash, pos_cnt in raw_rows:
        if ep - cur_ep > 120 and cur_vals:
            clusters.append({"ep": int(cur_ep), "ts": cur_ts, "vals": cur_vals})
            cur_ep = ep
            cur_ts = ts_short
            cur_vals = {}
        cur_vals[m] = (val, cash, pos_cnt)
    if cur_vals:
        clusters.append({"ep": int(cur_ep), "ts": cur_ts, "vals": cur_vals})

    last_val = {"crypto": 1400.0, "us": 1400.0, "hk": 1400.0}
    last_cash = {"crypto": 1400.0, "us": 1400.0, "hk": 1400.0}
    last_pos = {"crypto": 0, "us": 0, "hk": 0}
    out = []
    for cl in clusters:
        interpolated = False
        vals = cl["vals"]
        for k in ("crypto", "us", "hk"):
            if k in vals:
                last_val[k], last_cash[k], last_pos[k] = vals[k]
            else:
                interpolated = True
        c, u, h = last_val["crypto"], last_val["us"], last_val["hk"]
        cc, uc, hc = last_cash["crypto"], last_cash["us"], last_cash["hk"]
        cp, up, hp = last_pos["crypto"], last_pos["us"], last_pos["hk"]
        tot = c + u + h
        tot_cash = cc + uc + hc
        lc = c + u
        lc_cash = cc + uc
        out.append({
            "epoch": cl["ep"],
            "ts": cl["ts"],
            "crypto": round(c, 2),
            "us": round(u, 2),
            "hk": round(h, 2),
            "live_cand": round(lc, 2),
            "total": round(tot, 2),
            "crypto_cash": round(cc, 2),
            "us_cash": round(uc, 2),
            "hk_cash": round(hc, 2),
            "live_cand_cash": round(lc_cash, 2),
            "total_cash": round(tot_cash, 2),
            "crypto_upnl": round(c - cc, 2),
            "us_upnl": round(u - uc, 2),
            "hk_upnl": round(h - hc, 2),
            "live_cand_upnl": round(lc - lc_cash, 2),
            "total_upnl": round(tot - tot_cash, 2),
            "crypto_pos": cp,
            "us_pos": up,
            "hk_pos": hp,
            "live_cand_pos": cp + up,
            "total_pos": cp + up + hp,
            "interpolated": interpolated,
        })
    return out[-max_points:]


def _load_trades(trades_csv: str, max_rows: int = 120) -> List[Dict]:
    if not os.path.exists(trades_csv):
        return []
    with open(trades_csv, "r", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    return rows[-max_rows:][::-1]


def _reconstruct_signal_alignment(sim_state: Dict, s6_limit_trades: List[Dict]) -> List[Dict]:
    """
    P1 #7: Build the per-#4-signal alignment ledger from state['signal_ledger'],
    supplementing/reconstructing historical entries from recent_events so all
    earlier signals (before signal_ledger existed) also appear cleanly.
    """
    ledger = list(sim_state.get("signal_ledger") or [])
    existing_keys = {(r.get("symbol"), (r.get("signal_time") or "")[:16]) for r in ledger}

    s6 = sim_state.get("sim6") or {}
    pending = list(s6.get("pending_orders") or [])
    open_pos = list((s6.get("positions") or {}).values())

    # Match pools to avoid double-assigning same fill/trade
    used_pending = set()
    used_open = set()
    used_trades = set()

    # Pre-mark matches already present in persisted ledger
    for r in ledger:
        sid = r.get("signal_id")
        for idx, p in enumerate(open_pos):
            if sid and p.get("signal_id") == sid:
                used_open.add(idx)
        for idx, t in enumerate(s6_limit_trades):
            if sid and t.get("signal_id") == sid:
                used_trades.add(idx)

    # Parse historical events in chronological order
    ev_open_re = re.compile(
        r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2})\] #4 开仓 ([A-Z0-9]+) (LONG|SHORT)@([0-9.]+) -> #6 挂反向(LONG|SHORT)限价@([0-9.]+)"
    )
    ev_fill_re = re.compile(
        r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2})\] #6 限价成交 ([A-Z0-9]+) (LONG|SHORT)@([0-9.]+)"
    )
    ev_exp_re = re.compile(
        r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2})\] #6 挂单过期跳过 ([A-Z0-9]+) (LONG|SHORT)@([0-9.]+)"
    )

    events = list(sim_state.get("recent_events") or [])
    reconstructed: List[Dict] = []

    for ev in events:
        m_open = ev_open_re.match(ev.strip())
        if m_open:
            ts16, sym, s4_side, s4_px, s6_side, s6_lim = m_open.groups()
            if (sym, ts16) in existing_keys:
                continue
            sig_ep = _parse_cst_epoch(ts16) or 0
            rec = {
                "signal_id": f"{sym}_{sig_ep}_ev",
                "signal_time": ts16,
                "signal_epoch": sig_ep,
                "symbol": sym,
                "sim4_side": s4_side,
                "sim4_entry": float(s4_px),
                "sim6_side": s6_side,
                "sim6_limit": float(s6_lim),
                "notional": None,
                "risk": None,
                "tier": "",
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
            }
            reconstructed.append(rec)
            continue

        m_exp = ev_exp_re.match(ev.strip())
        if m_exp:
            ts16, sym, s6_side, _ = m_exp.groups()
            for rec in reversed(reconstructed):
                if rec["symbol"] == sym and rec["sim6_side"] == s6_side and rec["status"] == "PENDING":
                    rec["status"] = "EXPIRED"
                    break
            continue

        m_fill = ev_fill_re.match(ev.strip())
        if m_fill:
            ts16, sym, s6_side, _ = m_fill.groups()
            ev_ep = _parse_cst_epoch(ts16) or 0
            target = None
            for rec in reversed(reconstructed):
                if rec["symbol"] == sym and rec["sim6_side"] == s6_side and rec["status"] == "PENDING":
                    target = rec
                    break
            if not target:
                continue
            target["status"] = "FILLED"
            target["detected_fill_time"] = ts16
            # Prefer matching closed trade first
            matched_t = None
            for idx, t in enumerate(s6_limit_trades):
                if idx in used_trades:
                    continue
                if t.get("symbol") == sym and t.get("side") == s6_side:
                    t_open_ep = _parse_cst_epoch(t.get("opened_at", "")) or 0
                    if abs(t_open_ep - target["signal_epoch"]) <= 7200:
                        matched_t = (idx, t)
                        break
            if matched_t:
                idx, t = matched_t
                used_trades.add(idx)
                ent = float(t.get("entry") or 0.0)
                tp_calc = round(ent * (1.015 if s6_side == "LONG" else 0.985), 6) if ent else None
                sl_calc = round(ent * (0.98 if s6_side == "LONG" else 1.02), 6) if ent else None
                target.update({
                    "status": "CLOSED",
                    "fill_time": t.get("opened_at", ts16),
                    "fill_price": ent,
                    "tp": tp_calc,
                    "sl": sl_calc,
                    "close_time": t.get("closed_at", ""),
                    "exit_price": t.get("exit"),
                    "exit_reason": t.get("reason", ""),
                    "pnl": t.get("pnl"),
                    "fee_in": t.get("fee_in"),
                    "fee_out": t.get("fee_out"),
                    "hold_min": t.get("hold_min"),
                    "mfe_pct": t.get("mfe_pct"),
                    "mae_pct": t.get("mae_pct"),
                    "notional": t.get("notional"),
                    "risk": t.get("risk") or (2.5 if t.get("tier") == "wild" else 5.0),
                    "tier": t.get("tier", ""),
                })
                continue

            # Otherwise match open position
            matched_o = None
            for idx, p in enumerate(open_pos):
                if idx in used_open:
                    continue
                if p.get("symbol") == sym and p.get("side") == s6_side:
                    p_open_ep = int(p.get("opened_epoch") or 0)
                    if abs(p_open_ep - ev_ep) <= 7200 or abs(p_open_ep - target["signal_epoch"]) <= 7200:
                        matched_o = (idx, p)
                        break
            if matched_o:
                idx, p = matched_o
                used_open.add(idx)
                target.update({
                    "status": "FILLED",
                    "fill_time": p.get("opened_at", ts16),
                    "fill_epoch": p.get("opened_epoch"),
                    "fill_price": p.get("entry"),
                    "tp": p.get("tp"),
                    "sl": p.get("sl"),
                    "notional": p.get("notional"),
                    "risk": p.get("risk"),
                    "tier": p.get("tier", ""),
                    "fee_in": p.get("fee_in"),
                })

    # Attach exact live pending limit orders if still waiting
    for rec in reconstructed:
        if rec["status"] == "PENDING":
            for idx, p in enumerate(pending):
                if idx in used_pending:
                    continue
                if p.get("symbol") == rec["symbol"] and p.get("side") == rec["sim6_side"]:
                    used_pending.add(idx)
                    rec["sim6_limit"] = p.get("limit", rec["sim6_limit"])
                    rec["notional"] = p.get("notional")
                    rec["risk"] = p.get("risk")
                    break

    combined = ledger + reconstructed
    combined.sort(key=lambda r: int(r.get("signal_epoch") or _parse_cst_epoch(r.get("signal_time", "")) or 0), reverse=True)
    return combined[:200]


def _normalize_sim6_events(sim_state: Dict, s6_limit_trades: List[Dict]) -> List[str]:
    """
    P0 #3: Normalize historical fill event timestamps in recent_events to match the
    exact position/trade opened_at timestamp (actual 15m bar fill time).
    """
    events = list(sim_state.get("recent_events") or [])
    s6 = sim_state.get("sim6") or {}
    known_fills: Dict[tuple, str] = {}
    for p in (s6.get("positions") or {}).values():
        key = (p.get("symbol"), p.get("side"))
        if p.get("opened_at"):
            known_fills[key] = p["opened_at"][:16]
    for t in s6_limit_trades:
        if t.get("opened_at") and t.get("symbol"):
            known_fills.setdefault((t.get("symbol"), t.get("side")), t["opened_at"][:16])

    ev_fill_re = re.compile(
        r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2})\] (#6 限价成交 ([A-Z0-9]+) (LONG|SHORT)@[^\n]+)$"
    )
    out = []
    for ev in events:
        m = ev_fill_re.match(ev.strip())
        if m:
            det_ts, body, sym, side = m.groups()
            real_ts = known_fills.get((sym, side))
            if real_ts and real_ts != det_ts and "巡检" not in body:
                out.append(f"[{real_ts}] {body}｜巡检 {det_ts[11:]}")
                continue
        out.append(ev)
    return out


def _smooth_delayed_equity_spikes(curve: List[Dict]) -> tuple:
    """
    P1 #9: Smooth single-point delayed-exit MTM spikes on Track 2 (#6) equity curve
    (e.g. a cron-delayed run temporarily marking a stopped-out position at -$20 before exit).
    Returns (smoothed_curve, smoothed_count).
    """
    if len(curve) < 3:
        return [dict(p) for p in curve], 0
    out = [dict(p) for p in curve]
    smoothed_cnt = 0
    for i in range(1, len(out) - 1):
        prev_v = float(out[i - 1]["eq"])
        cur_v = float(out[i]["eq"])
        next_v = float(out[i + 1]["eq"])
        if abs(cur_v - prev_v) > 12.0 and abs(next_v - prev_v) < 6.0:
            out[i]["raw_eq"] = cur_v
            out[i]["eq"] = round(prev_v, 2)
            out[i]["smoothed"] = True
            smoothed_cnt += 1
    return out, smoothed_cnt


def _trade_dual_pnl(t: Dict) -> float:
    if t.get("net_pnl_after_all_fees") is not None:
        return float(t["net_pnl_after_all_fees"])
    fee_in = float(t.get("fee_in") or 0.0)
    if t.get("pnl_after_exit_fee") is not None:
        return float(t["pnl_after_exit_fee"]) - fee_in
    return float(t.get("pnl") or 0.0) - fee_in


def _compute_breakdowns(s6_limit_trades: List[Dict]) -> Dict:
    """Side, symbol, hold-time distribution, and MFE/MAE using dual-fee net PnL."""
    by_side = {}
    for side in ("LONG", "SHORT"):
        sub = [t for t in s6_limit_trades if t.get("side") == side]
        wins = [t for t in sub if _trade_dual_pnl(t) > 0]
        mfes = [float(t.get("mfe_pct", 0.0)) for t in sub]
        maes = [float(t.get("mae_pct", 0.0)) for t in sub]
        maes_cap = [max(-2.0, m) for m in maes]
        by_side[side] = {
            "n": len(sub),
            "wins": len(wins),
            "losses": len(sub) - len(wins),
            "win_rate_pct": round(len(wins) / len(sub) * 100.0, 1) if sub else 0.0,
            "net_pnl": round(sum(_trade_dual_pnl(t) for t in sub), 2),
            "avg_mfe": round(sum(mfes) / len(mfes), 2) if mfes else 0.0,
            "avg_mae": round(sum(maes) / len(maes), 2) if maes else 0.0,
            "avg_mae_capped": round(sum(maes_cap) / len(maes_cap), 2) if maes_cap else 0.0,
        }

    sym_map: Dict[str, List[Dict]] = {}
    for t in s6_limit_trades:
        sym_map.setdefault(t.get("symbol", "-"), []).append(t)
    by_symbol = []
    for sym, sub in sym_map.items():
        wins = sum(1 for t in sub if _trade_dual_pnl(t) > 0)
        by_symbol.append({
            "symbol": sym,
            "n": len(sub),
            "wins": wins,
            "losses": len(sub) - wins,
            "net_pnl": round(sum(_trade_dual_pnl(t) for t in sub), 2),
        })
    by_symbol.sort(key=lambda x: (-x["n"], -x["net_pnl"]))

    holds = [float(t.get("hold_min", 0.0)) for t in s6_limit_trades]
    hold_buckets = {
        "<30m": sum(1 for h in holds if h < 30),
        "30-120m": sum(1 for h in holds if 30 <= h < 120),
        "2-6h": sum(1 for h in holds if 120 <= h < 360),
        ">6h": sum(1 for h in holds if h >= 360),
    }

    mfes = [float(t.get("mfe_pct", 0.0)) for t in s6_limit_trades]
    maes = [float(t.get("mae_pct", 0.0)) for t in s6_limit_trades]
    maes_cap = [max(-2.0, m) for m in maes]
    n = len(s6_limit_trades)
    mfe_mae = {
        "avg_mfe": round(sum(mfes) / n, 2) if n else 0.0,
        "median_mfe": round(_median(mfes), 2) if n else 0.0,
        "avg_mae": round(sum(maes) / n, 2) if n else 0.0,
        "median_mae": round(_median(maes), 2) if n else 0.0,
        "avg_mae_capped": round(sum(maes_cap) / n, 2) if n else 0.0,
        "median_mae_capped": round(_median(maes_cap), 2) if n else 0.0,
        "pct_mfe_ge_1_0": round(sum(1 for m in mfes if m >= 1.0) / n * 100.0, 1) if n else 0.0,
        "pct_mfe_ge_1_5": round(sum(1 for m in mfes if m >= 1.5) / n * 100.0, 1) if n else 0.0,
    }

    return {
        "by_side": by_side,
        "by_symbol": by_symbol[:12],
        "hold_buckets": hold_buckets,
        "avg_hold_min": round(sum(holds) / n, 1) if n else 0.0,
        "median_hold_min": round(_median(holds), 1) if n else 0.0,
        "mfe_mae": mfe_mae,
    }


def _load_jsonl_records(path: str) -> List[Dict]:
    if not os.path.exists(path):
        return []
    out: List[Dict] = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
                risk = float(rec.get("risk") or (2.5 if rec.get("tier") == "wild" else 5.0))
                pnl_dual = _trade_dual_pnl(rec)
                rec["risk"] = risk
                rec["net_pnl_after_all_fees"] = round(pnl_dual, 4)
                rec["r_multiple"] = round(pnl_dual / risk, 2) if risk > 0 else 0.0
                out.append(rec)
            except Exception:
                continue
    return out


def _compute_track1_closed_summary(state: Dict, trades: List[Dict], equity_history: List[Dict]) -> Dict:
    """Checklist Items 8 & 9: Exact Track 1 reconciliation, per-sleeve closed stats & MaxDD."""
    sleeves_out: Dict[str, Dict] = {}
    g_init = 0.0
    g_cash = 0.0
    g_real = 0.0
    g_upnl = 0.0
    g_open_ef = 0.0
    g_open_fn = 0.0
    g_tot_fees = 0.0
    g_tot_fund = 0.0

    def _dd_from_series(key: str) -> Dict:
        peak = None
        peak_ts = ""
        best_dd_u = 0.0
        best_dd_pct = 0.0
        best_peak_ts = ""
        best_trough_ts = ""
        best_peak_val = 0.0
        best_trough_val = 0.0
        for pt in equity_history or []:
            val = pt.get(key)
            if val is None:
                continue
            v = float(val)
            ts = str(pt.get("ts") or "")
            if peak is None or v > peak:
                peak = v
                peak_ts = ts
            dd_u = v - peak
            dd_pct = (dd_u / peak * 100.0) if peak > 0 else 0.0
            if dd_u < best_dd_u:
                best_dd_u = dd_u
                best_dd_pct = dd_pct
                best_peak_ts = peak_ts
                best_trough_ts = ts
                best_peak_val = peak
                best_trough_val = v
        return {
            "dd_usd": round(best_dd_u, 2),
            "dd_pct": round(best_dd_pct, 2),
            "peak_ts": best_peak_ts,
            "trough_ts": best_trough_ts,
            "peak_val": round(best_peak_val, 2),
            "trough_val": round(best_trough_val, 2),
        }

    def _closed_stats(rows: List[Dict]) -> Dict:
        n = len(rows)
        pnls = [float(t.get("net_pnl") or 0.0) for t in rows]
        wins = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p <= 0]
        gw = sum(wins)
        gl = abs(sum(losses))
        avg_w = gw / len(wins) if wins else 0.0
        avg_l = gl / len(losses) if losses else 0.0
        rr = round(avg_w / avg_l, 2) if avg_l > 0 else 0.0
        pf = round(gw / gl, 2) if gl > 0 else (99.0 if gw > 0 else 0.0)
        net_sum = round(sum(pnls), 2)
        return {
            "n": n,
            "wins": len(wins),
            "losses": len(losses),
            "win_rate_pct": round(len(wins) / n * 100.0, 1) if n else 0.0,
            "avg_win": round(avg_w, 2),
            "avg_loss": round(-avg_l, 2) if losses else 0.0,
            "rr_ratio": rr,
            "expectancy": round(net_sum / n, 2) if n else 0.0,
            "profit_factor": pf,
            "net_pnl_sum": net_sum,
        }

    for k in ("crypto", "us", "hk"):
        sl = (state.get("sleeves") or {}).get(k) or {}
        init = float(sl.get("initial_equity", 1400.0))
        cash = float(sl.get("cash_equity", init))
        real = float(sl.get("realized_pnl", 0.0))
        tf = float(sl.get("total_fees", 0.0))
        tfd = float(sl.get("total_funding", 0.0))
        pos_list = list((sl.get("positions") or {}).values())
        upnl = sum(float(p.get("unrealized_pnl", 0.0)) for p in pos_list)
        open_ef = sum(float(p.get("entry_fee", 0.0)) for p in pos_list)
        open_fn = sum(float(p.get("funding_paid", 0.0)) for p in pos_list)
        tot = cash + upnl
        tot_pnl = tot - init
        rec_diff = tot_pnl - (real + upnl - open_ef - open_fn)

        g_init += init
        g_cash += cash
        g_real += real
        g_upnl += upnl
        g_open_ef += open_ef
        g_open_fn += open_fn
        g_tot_fees += tf
        g_tot_fund += tfd

        sub_trades = [t for t in trades if str(t.get("market", "")).lower() == k]
        sleeves_out[k] = {
            "initial_equity": round(init, 2),
            "cash_equity": round(cash, 2),
            "total_equity": round(tot, 2),
            "total_pnl": round(tot_pnl, 2),
            "total_ret_pct": round((tot_pnl / init * 100.0) if init > 0 else 0.0, 2),
            "realized_pnl": round(real, 2),
            "unrealized_pnl": round(upnl, 2),
            "open_entry_fees": round(open_ef, 4),
            "open_funding_paid": round(open_fn, 4),
            "open_costs": round(open_ef + open_fn, 2),
            "total_fees": round(tf, 2),
            "total_funding": round(tfd, 2),
            "reconcile_diff": round(rec_diff, 2),
            "closed": _closed_stats(sub_trades),
            "max_dd": _dd_from_series(k),
        }

    g_tot = g_cash + g_upnl
    g_pnl = g_tot - g_init
    g_diff = g_pnl - (g_real + g_upnl - g_open_ef - g_open_fn)
    sleeves_out["total"] = {
        "initial_equity": round(g_init, 2),
        "cash_equity": round(g_cash, 2),
        "total_equity": round(g_tot, 2),
        "total_pnl": round(g_pnl, 2),
        "total_ret_pct": round((g_pnl / g_init * 100.0) if g_init > 0 else 0.0, 2),
        "realized_pnl": round(g_real, 2),
        "unrealized_pnl": round(g_upnl, 2),
        "open_entry_fees": round(g_open_ef, 4),
        "open_funding_paid": round(g_open_fn, 4),
        "open_costs": round(g_open_ef + g_open_fn, 2),
        "total_fees": round(g_tot_fees, 2),
        "total_funding": round(g_tot_fund, 2),
        "reconcile_diff": round(g_diff, 2),
        "closed": _closed_stats(trades),
        "max_dd": _dd_from_series("total"),
    }

    return {
        "sleeves": sleeves_out,
        "max_dd_by_series": {
            "total": _dd_from_series("total"),
            "live_cand": _dd_from_series("live_cand"),
            "crypto": _dd_from_series("crypto"),
            "us": _dd_from_series("us"),
            "hk": _dd_from_series("hk"),
        },
    }


def _build_track1_rules_spec(state: Dict) -> Dict:
    """Checklist Item 7: Export exact Track 1 strategy rules directly from code configuration."""
    from backtest_43 import make_market_config
    from equity_client import DEFAULT_HK_UNIVERSE, DEFAULT_US_UNIVERSE
    from strategy_43 import DEFAULT_UNIVERSE

    def _pack(market: str, pool_desc: str, symbols: List[str], leader: str, direction: str) -> Dict:
        cfg = make_market_config(market, "1d")
        return {
            "market": market,
            "pool_desc": pool_desc,
            "symbols": list(symbols),
            "interval": cfg.interval,
            "trend_def": f"{cfg.entry_lookback} 日 Donchian 突破（叠加 55 日双速共振提升信心仓位）",
            "entry_cond": f"仅用已收盘日线：突破前 {cfg.entry_lookback} 日高/低点 + ATR% ≥ {cfg.min_atr_pct*100:.2f}% 成本门 + 财报前≤3天禁开 + 跳空≤3.0%",
            "sizing_risk": "以损定仓：基准风险 0.75% 权益；20+55 双速共振 1.25% 权益（单仓保证金上限 " + f"{cfg.max_margin_frac_per_pos*100:.0f}%，{cfg.max_leverage:.0f}x 杠杆）",
            "init_stop": f"{cfg.init_stop_atr:.1f} × ATR({cfg.atr_period})",
            "trail_stop": f"Chandelier {cfg.trail_stop_atr:.1f} × ATR({cfg.atr_period}) 单向收紧（每根新日线收盘评估）",
            "breakeven_lock": "无固定保本档位；当移动止损推进越过入场价时，界面自动标注「🔒已保本锁利」且剩余风险降为 $0",
            "exit_cond": "无固定止盈上限、无时间止损、不因大盘反转强平；仅当最新价/盘中极值触及移动止损或初始止损时平仓",
            "frequency": "GitHub Actions 每小时 :05 UTC 巡检一次（新信号仅在日线新收盘 bar 触发一次）",
            "regime_filter": f"{leader} 日线昨收 vs EMA50（BULL 仅放行 LONG，BEAR 仅放行 SHORT；仅拦截新开仓，不影响既有持仓）",
            "direction": direction,
            "max_positions": cfg.max_positions,
            "sleeve_risk_cap": "单池在途风险上限 3.0% · 当日回撤 -3.0% 熔断",
            "fees_funding": f"手续费 {cfg.taker_fee_rate*100:.2f}%/边 · 入场滑点 {cfg.entry_slip_rate*100:.2f}% · 止损滑点 {cfg.sl_slip_major*100:.2f}%/{cfg.sl_slip_alt*100:.2f}% · 资金费 {cfg.funding_per_8h*100:.3f}%/8h",
        }

    crypto_syms = [r.get("symbol") for r in ((state.get("sleeves") or {}).get("crypto") or {}).get("scan") or [] if r.get("symbol")] or DEFAULT_UNIVERSE
    return {
        "crypto": _pack("crypto", f"币安动态 USDT 永续池（基础 {len(DEFAULT_UNIVERSE)} 币扩展至最多 36 币，当前 {len(crypto_syms)} 个）", crypto_syms, "BTCUSDT", "5x 多空"),
        "us": _pack("us", f"美股固定流动性龙头池（共 {len(DEFAULT_US_UNIVERSE)} 只）", DEFAULT_US_UNIVERSE, "SPY", "1x 仅做多"),
        "hk": _pack("hk", f"港股观察对照池（共 {len(DEFAULT_HK_UNIVERSE)} 只）", DEFAULT_HK_UNIVERSE, "2800.HK", "1x 仅做多"),
        "spy_bear_note": "重要说明：当 SPY 从 BULL 转为 BEAR 时，#43b2 EMA50 滤网仅拦截「新开」做多信号，不会强平此前在 BULL 阶段已建仓的 4 只美股多单；既有持仓继续按 3.0×ATR(14) 移动止损自动退出，这也是美股池当前仍持有 4/4 LONG 的原因。",
    }


def _load_legacy_v36_summary(state_dir: str) -> Dict:
    """Load read-only archived v3.6 ledger (raw vs clean vs isolated + explicit methodology changelog)."""
    leg_state_path = os.path.join(state_dir, "sim46_legacy_v36.json")
    leg_trades_path = os.path.join(state_dir, "sim46_trades_legacy_v36.jsonl")
    if not os.path.exists(leg_state_path):
        return {"available": False}
    try:
        with open(leg_state_path, "r", encoding="utf-8") as f:
            leg_state = json.load(f)
    except Exception:
        return {"available": False}

    all_trades = _load_jsonl_records(leg_trades_path)
    s6_limit = [t for t in all_trades if t.get("book") == "sim6" and t.get("limit_fill") is True]
    alignment = _reconstruct_signal_alignment(leg_state, s6_limit)
    isolated: List[Dict] = []
    lookahead_closed_keys = set()
    for row in alignment:
        sig_ep = int(row.get("signal_epoch") or _parse_cst_epoch(row.get("signal_time", "")) or 0)
        fill_ep = int(row.get("fill_epoch") or _parse_cst_epoch(row.get("fill_time", "")) or 0) if row.get("fill_time") else 0
        if sig_ep > 0 and fill_ep > 0 and fill_ep < sig_ep:
            d_min = round((fill_ep - sig_ep) / 60.0, 1)
            isolated.append({
                "signal_id": row.get("signal_id", ""),
                "symbol": row.get("symbol", ""),
                "signal_time": row.get("signal_time", ""),
                "fill_time": row.get("fill_time", ""),
                "delta_min": d_min,
                "status": row.get("status", ""),
                "exit_reason": row.get("exit_reason", ""),
                "pnl_exit_fee": row.get("pnl"),
                "fee_in": row.get("fee_in"),
                "net_pnl_dual": round(float(row.get("pnl") or 0.0) - float(row.get("fee_in") or 0.0), 4) if row.get("pnl") is not None else None,
            })
            if row.get("status") == "CLOSED":
                lookahead_closed_keys.add((row.get("symbol"), str(row.get("close_time", ""))[:16]))

    def _stats(rows: List[Dict]) -> Dict:
        n = len(rows)
        exit_sum = round(sum(float(t.get("pnl_after_exit_fee", t.get("pnl", 0.0))) for t in rows), 2)
        fee_in_sum = round(sum(float(t.get("fee_in") or 0.0) for t in rows), 2)
        dual_vals = [_trade_dual_pnl(t) for t in rows]
        dual_sum = round(sum(dual_vals), 2)
        wins = [v for v in dual_vals if v > 0]
        losses = [v for v in dual_vals if v <= 0]
        gw = sum(wins)
        gl = abs(sum(losses))
        e_wins = [float(t.get("pnl", 0.0)) for t in rows if float(t.get("pnl", 0.0)) > 0]
        e_losses = [abs(float(t.get("pnl", 0.0))) for t in rows if float(t.get("pnl", 0.0)) <= 0]
        e_gw, e_gl = sum(e_wins), sum(e_losses)
        return {
            "n": n,
            "wins": len(wins),
            "losses": len(losses),
            "win_rate_pct": round(len(wins) / n * 100.0, 1) if n else 0.0,
            "pnl_exit_fee": exit_sum,
            "fee_in_sum": fee_in_sum,
            "net_pnl_dual": dual_sum,
            "expectancy_dual": round(dual_sum / n, 2) if n else 0.0,
            "expectancy_exit_fee": round(exit_sum / n, 2) if n else 0.0,
            "pf_dual": round(gw / gl, 2) if gl > 0 else (99.0 if gw > 0 else 0.0),
            "pf_exit_fee": round(e_gw / e_gl, 2) if e_gl > 0 else (99.0 if e_gw > 0 else 0.0),
        }

    clean = [
        t for t in s6_limit
        if (t.get("symbol"), str(t.get("closed_at", ""))[:16]) not in lookahead_closed_keys
    ]
    isolated_trades = [
        t for t in s6_limit
        if (t.get("symbol"), str(t.get("closed_at", ""))[:16]) in lookahead_closed_keys
    ]
    st6 = (leg_state.get("sim6") or {}).get("stats") or {}
    clean_st = _stats(clean)
    raw_st = _stats(s6_limit)
    iso_st = _stats(isolated_trades)
    return {
        "available": True,
        "archive_files": ["state/sim46_legacy_v36.json", "state/sim46_trades_legacy_v36.jsonl"],
        "last_updated": leg_state.get("last_updated", ""),
        "cycles": leg_state.get("cycles", 0),
        "orders_placed": int(st6.get("orders_placed", 0)),
        "orders_filled": int(st6.get("orders_filled", 0)),
        "orders_expired": int(st6.get("orders_expired", 0)),
        "raw": raw_st,
        "clean": clean_st,
        "isolated_stats": iso_st,
        "clean_closed_sample": len(clean),
        "isolated_lookahead": isolated,
        "original_eval_note": "v3.6 时期评判线为「30 笔成交 或 2027-01-04」；自 v3.7 起与 Muse 对齐改为「100 笔限价成交平仓」。",
        "reconcile_changelog": [
            f"v3.6 洁净样本胜负保持不变：{clean_st['n']} 笔（{clean_st['wins']}W / {clean_st['losses']}L，胜率 {clean_st['win_rate_pct']}%），无任何一笔从胜变负或重复记账。",
            f"仅扣出场费口径净盈亏 {clean_st['pnl_exit_fee']:+.2f}U（期望 {clean_st['expectancy_exit_fee']:+.2f}U，PF {clean_st['pf_exit_fee']}）与扣双边费口径 {clean_st['net_pnl_dual']:+.2f}U（期望 {clean_st['expectancy_dual']:+.2f}U，PF {clean_st['pf_dual']}）之差 = 19 笔入场费合计 -${clean_st['fee_in_sum']:.2f}。",
            f"原始全量 {raw_st['n']} 笔 − 洁净样本 {clean_st['n']} 笔 = 隔离前视样本 {iso_st['n']} 笔（INITUSDT，出场费 +{iso_st['pnl_exit_fee']:.2f}U / 双费 +{iso_st['net_pnl_dual']:.2f}U，信号 2026-12-29 23:14:30 CST → 成交 23:00:00 CST，-14.5m）。",
        ],
        "trades": s6_limit[::-1],
    }


def _load_sim46_bundle(state_dir: str) -> Dict:
    """Load Track 2 v3.7 Dual-Book state (v3.7-aligned-15m & v3.7-audit-1m) + archived v3.6."""
    from muse_sim6 import (
        BOOK_VERSION_15M,
        BOOK_VERSION_1M,
        LEDGER_VERSION,
        compute_and_validate_offset,
        compute_dual_book_divergence,
        compute_sim6_book_metrics,
    )

    sim_state_path = os.path.join(state_dir, "sim46_state.json")
    legacy_v36 = _load_legacy_v36_summary(state_dir)
    empty_ret = {
        "available": False,
        "ledger_version": LEDGER_VERSION,
        "state": None,
        "metrics_15m": None,
        "metrics_1m": None,
        "divergence": None,
        "trades": [],
        "trades_15m": [],
        "trades_1m": [],
        "trades_sim4": [],
        "signal_alignment": [],
        "breakdowns_15m": None,
        "breakdowns_1m": None,
        "param_changelog": [],
        "pool_snapshot": [],
        "pool_snapshot_meta": [],
        "pool_snapshot_time": "",
        "legacy_v36": legacy_v36,
    }
    if not os.path.exists(sim_state_path):
        return empty_ret

    try:
        with open(sim_state_path, "r", encoding="utf-8") as f:
            sim_state = json.load(f)
    except Exception:
        return empty_ret

    if "sim6_15m" not in sim_state or "sim6_1m" not in sim_state:
        empty_ret["state"] = sim_state
        return empty_ret

    sim_trades_v37_path = os.path.join(state_dir, "sim46_trades_v37.jsonl")
    all_trades = _load_jsonl_records(sim_trades_v37_path)
    trades_15m = [t for t in all_trades if t.get("book") == "sim6_15m" and t.get("limit_fill") is True]
    trades_1m = [t for t in all_trades if t.get("book") == "sim6_1m" and t.get("limit_fill") is True]
    trades_sim4 = [t for t in all_trades if t.get("book") == "sim4"]

    data_upd_ep = int(sim_state.get("last_updated_epoch") or _parse_cst_epoch(sim_state.get("last_updated", "")) or 0) or None
    metrics_15m = compute_sim6_book_metrics(
        sim_state["sim6_15m"], trades_15m, "sim6_15m", "15m_touch", BOOK_VERSION_15M, data_updated_epoch=data_upd_ep
    )
    metrics_1m = compute_sim6_book_metrics(
        sim_state["sim6_1m"], trades_1m, "sim6_1m", "strict_1m", BOOK_VERSION_1M, data_updated_epoch=data_upd_ep
    )

    # Smooth single-point delayed MTM spikes on display copies independently
    state_copy = dict(sim_state)
    if "last_updated_epoch" not in state_copy:
        state_copy["last_updated_epoch"] = data_upd_ep or 0

    s15_copy = dict(sim_state["sim6_15m"])
    sm15, sm15_cnt = _smooth_delayed_equity_spikes(list(s15_copy.get("equity_curve") or []))
    s15_copy["equity_curve"] = sm15
    metrics_15m["smoothed_spikes"] = sm15_cnt
    state_copy["sim6_15m"] = s15_copy

    s1_copy = dict(sim_state["sim6_1m"])
    sm1, sm1_cnt = _smooth_delayed_equity_spikes(list(s1_copy.get("equity_curve") or []))
    s1_copy["equity_curve"] = sm1
    metrics_1m["smoothed_spikes"] = sm1_cnt
    state_copy["sim6_1m"] = s1_copy

    # Backfill offset validation & universe rank on alignment rows (never mutates persisted history)
    pool_snap = list(sim_state.get("pool_snapshot") or [])
    rank_map = {sym: i + 1 for i, sym in enumerate(pool_snap)}
    alignment = []
    for raw_r in sim_state.get("signal_ledger") or []:
        r = dict(raw_r)
        if r.get("offset_pct") is None or r.get("offset_valid") is None:
            off_pct, off_ok = compute_and_validate_offset(
                str(r.get("sim4_side") or ""),
                float(r.get("sim4_entry") or 0.0),
                float(r.get("sim6_limit") or 0.0),
            )
            r["offset_pct"] = off_pct
            r["offset_valid"] = off_ok
        if r.get("universe_rank") is None and r.get("symbol") in rank_map:
            r["universe_rank"] = rank_map[r["symbol"]]
        alignment.append(r)
    alignment.sort(key=lambda r: int(r.get("signal_epoch") or _parse_cst_epoch(r.get("signal_time", "")) or 0), reverse=True)

    return {
        "available": True,
        "ledger_version": sim_state.get("ledger_version", LEDGER_VERSION),
        "state": state_copy,
        "metrics_15m": metrics_15m,
        "metrics_1m": metrics_1m,
        "divergence": compute_dual_book_divergence(alignment),
        "trades": all_trades[-240:][::-1],
        "trades_15m": trades_15m[::-1],
        "trades_1m": trades_1m[::-1],
        "trades_sim4": trades_sim4[::-1],
        "signal_alignment": alignment,
        "breakdowns_15m": _compute_breakdowns(trades_15m),
        "breakdowns_1m": _compute_breakdowns(trades_1m),
        "param_changelog": list(sim_state.get("param_changelog") or []),
        "pool_snapshot": list(sim_state.get("pool_snapshot") or []),
        "pool_snapshot_meta": list(sim_state.get("pool_snapshot_meta") or []),
        "pool_snapshot_time": sim_state.get("pool_snapshot_time", ""),
        "legacy_v36": legacy_v36,
    }


def _load_market_intel(state_dir: str) -> Dict:
    intel_path = os.path.join(state_dir, "market_intel.json")
    if not os.path.exists(intel_path):
        return {"available": False, "updated_at": "", "lives": [], "macro_events": [], "us_core_spotlight": [], "earnings": []}
    try:
        with open(intel_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        data["available"] = True
        return data
    except Exception:
        return {"available": False, "updated_at": "", "lives": [], "macro_events": [], "us_core_spotlight": [], "earnings": []}


def write_rich_dashboard_md(state: Dict, dashboard_md_path: str) -> None:
    os.makedirs(os.path.dirname(dashboard_md_path), exist_ok=True)
    grand_init = 0.0
    grand_tot = 0.0
    total_open = 0
    total_closed = 0

    sleeve_rows = []
    for m_key, icon, label in [
        ("crypto", "🟡", "币安加密 `5x多空`"),
        ("us", "🔵", "美股 `1x做多`"),
        ("hk", "🟣", "港股 `1x对照`"),
    ]:
        sl = state["sleeves"][m_key]
        upnl = sum(p.get("unrealized_pnl", 0.0) for p in sl["positions"].values())
        tot = sl["cash_equity"] + upnl
        ret = (tot / sl["initial_equity"] - 1.0) * 100.0
        grand_init += sl["initial_equity"]
        grand_tot += tot
        total_open += len(sl["positions"])
        total_closed += sl["closed_trades"]

        ri = sl.get("regime_info") or {}
        if ri.get("regime") == "BULL":
            reg_str = f"🟢 `{ri['leader']}` **BULL** ({ri['close']:.2f} > {ri['ema50']:.2f})"
        elif ri.get("regime") == "BEAR":
            reg_str = f"🔴 `{ri['leader']}` **BEAR** ({ri['close']:.2f} < {ri['ema50']:.2f})"
        else:
            reg_str = "⚪ 待刷新"

        ret_badge = f"🟢 **+{ret:.2f}%**" if ret > 0 else (f"🔴 **{ret:.2f}%**" if ret < 0 else "⚪ **0.00%**")
        upnl_str = f"+${upnl:.2f}" if upnl >= 0 else f"-${abs(upnl):.2f}"
        or_pct = sl.get("open_risk_pct", 0.0)
        sleeve_rows.append(
            f"| {icon} {label} | {reg_str} | **${tot:.2f}** | {ret_badge} | `{upnl_str}` | "
            f"{len(sl['positions'])}/4 (敞口{or_pct:.1f}%) | {sl['closed_trades']} ({sl['wins']}W/{sl['losses']}L) | ${sl['total_fees']:.2f} |"
        )

    grand_ret = (grand_tot / grand_init - 1.0) * 100.0 if grand_init > 0 else 0.0
    grand_badge = f"🟢 **+{grand_ret:.2f}%**" if grand_ret > 0 else (f"🔴 **{grand_ret:.2f}%**" if grand_ret < 0 else "⚪ **0.00%**")

    lines = [
        "# 📊 Paper #6 三市场云端虚拟盘控制台",
        "",
        f"> **策略版本**：`Exp #46 Combo C + RiskGuard`（日线 20 根突破 + 55 日双速共振 + ATR 移动止损 + 龙头 EMA50 + 财报前 3 天避雷 + 在途风险 ≤ 3% + 跳空滑点 ≤ 3%）  ",
        f"> **最后更新**：`{state['last_updated']}` ｜ **运行轮次**：`#{state['cycles']}` ｜ **总净值**：**${grand_tot:.2f}** ({grand_badge}) ｜ **在途持仓**：`{total_open}` ｜ **累计平仓**：`{total_closed}`",
        "",
        "---",
        "",
        "## 1. 三市场账户总览",
        "",
        "| 市场子账户 | 大盘环境 (EMA50) | 总净值 | 收益率 | 浮动盈亏 | 持仓 | 已平仓 | 手续费 |",
        "| :--- | :--- | ---: | :---: | ---: | :---: | :---: | ---: |",
        *sleeve_rows,
        f"| **💼 合计** | `日亏 -3% 熔断 + #26 冻结保护` | **${grand_tot:.2f}** | {grand_badge} | - | `{total_open}` | `{total_closed}` | - |",
        "",
        "## 2. 当前持仓明细",
        "",
        "| 市场 | 标的 | 方向 | 开仓价 | 现价 | 动态止损 | 距止损 | 名义仓位 | 风险预算 | 浮动盈亏 |",
        "| :--- | :--- | :---: | ---: | ---: | ---: | :---: | ---: | ---: | :---: |",
    ]

    has_pos = False
    for m_key in ("crypto", "us", "hk"):
        for sym, p in state["sleeves"][m_key]["positions"].items():
            has_pos = True
            side_tag = "🟢 LONG" if p["side"] == "LONG" else "🔴 SHORT"
            dist_sl = (
                (p["last_price"] - p["stop_price"]) / p["last_price"] * 100.0
                if p["side"] == "LONG"
                else (p["stop_price"] - p["last_price"]) / p["last_price"] * 100.0
            )
            locked = (p["side"] == "LONG" and p["stop_price"] > p["entry_price"]) or (
                p["side"] == "SHORT" and p["stop_price"] < p["entry_price"]
            )
            lock_tag = " 🔒" if locked else ""
            up = p.get("unrealized_pnl", 0.0)
            up_icon = "🟢" if up >= 0 else "🔴"
            lines.append(
                f"| `{m_key.upper()}` | **{sym}**{lock_tag} | {side_tag} | `{p['entry_price']:.4f}` | "
                f"`{p['last_price']:.4f}` | `{p['stop_price']:.4f}` | `{dist_sl:.1f}%` | "
                f"${p['notional']:.1f} | ${p['planned_risk']:.2f} | {up_icon} **${up:+.2f}** |"
            )
    if not has_pos:
        lines.append("| - | *暂无持仓（严格等待日线收盘且顺大盘 EMA50 的突破信号）* | - | - | - | - | - | - | - | - |")

    lines.extend([
        "",
        "## 3. 动态突破雷达与财报日历（按大盘多空自动切 20H/20L，每池 Top 5）",
        "",
        "| 市场 | 标的 | 现价 | 日波动 ATR% | 目标通道(20H/20L) | 距触发 | 下次财报 | 信号状态 |",
        "| :--- | :--- | ---: | ---: | ---: | ---: | :---: | :---: |",
    ])
    for m_key in ("crypto", "us", "hk"):
        sl = state["sleeves"][m_key]
        is_bear_short = m_key == "crypto" and (sl.get("regime_info") or {}).get("regime") == "BEAR"
        scan = [r for r in sl.get("scan", []) if not r.get("data_anomaly") and abs(r.get("vs_hi_pct", 0)) <= 150 and abs(r.get("vs_lo_pct", 0)) <= 150]
        if is_bear_short:
            rows = sorted(scan, key=lambda r: r.get("vs_lo_pct", 999.0))[:5]
        else:
            rows = sorted(scan, key=lambda r: abs(r["vs_hi_pct"]))[:5]
        for r in rows:
            tag = f"{r['symbol']} ({r['label']})" if r["label"] != r["symbol"] else r["symbol"]
            ern = r.get("earnings_tag", "-")
            sig = r.get("signal", "-")
            sig_disp = f"🔥 **{sig}**" if sig in ("LONG", "SHORT") else (f"🛡️ `{sig}`" if sig != "-" else "·")
            if is_bear_short:
                ch_disp = f"20L `{r.get('lo_20', 0.0):.4f}`"
                dist_disp = f"🔴空 `{r.get('vs_lo_pct', 0.0):+.2f}%`"
            else:
                ch_disp = f"20H `{r['hi_20']:.4f}`"
                dist_disp = f"🟢多 `{r['vs_hi_pct']:+.2f}%`"
            lines.append(
                f"| `{m_key.upper()}` | **{tag}** | `{r['price']:.4f}` | {r['atr_pct']:.2f}% | "
                f"{ch_disp} | {dist_disp} | {ern} | {sig_disp} |"
            )

    if state.get("recent_reviews"):
        lines.append("\n## 4. 最近逐笔交易复盘总结\n")
        for rev in reversed(state["recent_reviews"][-5:]):
            lines.append(rev)
            lines.append("")

    with open(dashboard_md_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


_WEB_CONSOLE_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Paper #6 量化与行情情报终端 v4.0 Showcase — 双轨对照 · TradingView · 华尔街见闻</title>
<style>
  :root {
    --bg: #060a12;
    --panel: #0d1526;
    --panel-2: #131e33;
    --panel-3: #1a2942;
    --border: #1e2d45;
    --border-hi: #334a6b;
    --text: #e2e8f0;
    --text-hi: #f8fafc;
    --muted: #94a3b8;
    --dim: #64748b;
    --green: #10b981;
    --green-bg: rgba(16, 185, 129, 0.13);
    --red: #ef4444;
    --red-bg: rgba(239, 68, 68, 0.14);
    --amber: #f59e0b;
    --amber-bg: rgba(245, 158, 11, 0.13);
    --blue: #3b82f6;
    --accent: #3b82f6;
    --blue-bg: rgba(59, 130, 246, 0.14);
    --purple: #a855f7;
    --purple-bg: rgba(168, 85, 247, 0.14);
    --radius: 14px;
    --radius-sm: 10px;
    --shadow: 0 10px 30px rgba(0, 0, 0, 0.35);
    --ease: 0.18s ease;
  }
  * { box-sizing: border-box; }
  html, body {
    margin: 0;
    width: 100%;
    max-width: 100%;
    overflow-x: hidden;
    background:
      radial-gradient(ellipse 900px 420px at 88% -8%, rgba(59, 130, 246, 0.12), transparent 60%),
      radial-gradient(ellipse 700px 360px at 10% -5%, rgba(16, 185, 129, 0.06), transparent 60%),
      var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
    line-height: 1.5;
    -webkit-font-smoothing: antialiased;
  }
  .wrap { width: 100%; max-width: 1420px; margin: 0 auto; padding: 14px 18px 64px; overflow-x: hidden; }
  .num, .mono, .big, table { font-variant-numeric: tabular-nums; }
  .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; }

  /* Topbar & Quick Search */
  .topbar {
    display: flex; flex-wrap: wrap; align-items: flex-start; justify-content: space-between;
    gap: 12px; padding-bottom: 12px; border-bottom: 1px solid var(--border); margin-bottom: 12px;
  }
  .topbar-right { display: flex; flex-direction: column; align-items: flex-end; gap: 7px; min-width: 0; max-width: 100%; }
  .title { font-size: 20px; font-weight: 800; color: var(--text-hi); display: flex; flex-wrap: wrap; align-items: center; gap: 8px; letter-spacing: -0.015em; }
  .pill {
    font-size: 11px; padding: 3px 9px; border-radius: 999px; font-weight: 700;
    background: var(--blue-bg); color: #93c5fd; border: 1px solid rgba(59,130,246,.32);
  }
  .pill-v4 { background: linear-gradient(135deg, rgba(59,130,246,.24), rgba(16,185,129,.22)); color: #e0f2fe; border-color: rgba(96,165,250,.55); }
  .pill-amber { background: var(--amber-bg); color: #fcd34d; border-color: rgba(245,158,11,.35); }
  .pill-green { background: var(--green-bg); color: #6ee7b7; border-color: rgba(16,185,129,.35); }
  .pill-snap {
    background: rgba(239,68,68,.13); color: #fca5a5; border: 1px solid rgba(239,68,68,.38);
    font-size: 11.5px; padding: 3px 10px;
  }
  .meta { font-size: 12px; color: var(--muted); font-variant-numeric: tabular-nums; }
  .next-upd-strip {
    display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-top: 6px; font-size: 12px;
  }
  .upd-chip {
    display: inline-flex; align-items: center; gap: 6px; padding: 3px 10px; border-radius: 999px;
    background: rgba(19, 30, 51, 0.9); border: 1px solid var(--border-hi); color: #cbd5e1;
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 11.5px;
  }
  .live-dot { width: 7px; height: 7px; border-radius: 50%; background: var(--green); box-shadow: 0 0 8px rgba(16,185,129,.75); display: inline-block; }
  .live-dot.amber { background: var(--amber); box-shadow: 0 0 8px rgba(245,158,11,.75); }
  .quick-search-wrap { position: relative; width: 280px; max-width: 100%; }
  .quick-search-wrap input { padding-right: 34px; font-size: 12.5px; background: var(--panel); border-color: var(--border-hi); }
  .qs-kbd {
    position: absolute; right: 9px; top: 50%; transform: translateY(-50%);
    font-size: 10.5px; padding: 1px 6px; border-radius: 5px; border: 1px solid var(--border-hi);
    color: var(--muted); background: var(--panel-2); pointer-events: none;
  }
  .qs-dropdown {
    position: absolute; top: calc(100% + 5px); left: 0; right: 0; z-index: 60;
    background: var(--panel); border: 1px solid var(--border-hi); border-radius: 12px;
    box-shadow: var(--shadow); max-height: 320px; overflow-y: auto; padding: 5px;
  }
  .qs-item {
    display: flex; align-items: center; justify-content: space-between; gap: 8px;
    padding: 8px 10px; border-radius: 8px; cursor: pointer; font-size: 12.5px; transition: background var(--ease);
  }
  .qs-item:hover { background: var(--panel-3); }

  /* Alerts & Error Boundary */
  .alert-stack { display: flex; flex-direction: column; gap: 8px; margin-bottom: 12px; }
  .alert-bar {
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px;
    padding: 9px 14px; border-radius: 10px; font-size: 12.5px; font-weight: 600;
  }
  .alert-red { background: rgba(239,68,68,.14); border: 1px solid rgba(239,68,68,.42); color: #fecaca; }
  .alert-amber { background: rgba(245,158,11,.13); border: 1px solid rgba(245,158,11,.4); color: #fde68a; }
  .alert-blue { background: rgba(59,130,246,.13); border: 1px solid rgba(59,130,246,.4); color: #bfdbfe; }
  .err-boundary {
    border: 1px solid rgba(239,68,68,.55); background: rgba(239,68,68,.1);
    border-radius: 12px; padding: 16px; color: #fecaca; margin-bottom: 12px;
  }

  /* Hero Command Cockpit */
  .hero-cockpit {
    display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 205px), 1fr));
    gap: 10px; margin-bottom: 14px;
  }
  .hero-cockpit > * { min-width: 0; max-width: 100%; }
  .hc-card {
    background: linear-gradient(180deg, rgba(255,255,255,.03), rgba(13,21,38,.96));
    border: 1px solid var(--border); border-top: 1px solid rgba(148,163,184,.2);
    border-radius: var(--radius); padding: 11px 13px;
    box-shadow: 0 4px 18px rgba(0,0,0,.2);
    transition: transform var(--ease), border-color var(--ease), box-shadow var(--ease);
  }
  .hc-card:hover { transform: translateY(-1px); border-color: var(--border-hi); box-shadow: 0 8px 24px rgba(0,0,0,.3); }
  .hc-card.hc-danger { border-color: rgba(239,68,68,.55); background: linear-gradient(180deg, rgba(239,68,68,.12), rgba(13,21,38,.96)); }
  .hc-label { font-size: 11.5px; color: var(--muted); display: flex; justify-content: space-between; align-items: center; gap: 6px; margin-bottom: 4px; }
  .hc-val { font-size: 21px; font-weight: 800; color: var(--text-hi); font-variant-numeric: tabular-nums; letter-spacing: -0.02em; line-height: 1.2; }
  .hc-sub { font-size: 11.5px; color: var(--muted); margin-top: 4px; line-height: 1.4; }
  .hc-mini-bar { width: 100%; height: 4px; border-radius: 999px; background: #1e2d45; overflow: hidden; margin-top: 7px; }
  .hc-mini-fill { height: 100%; border-radius: 999px; transition: width .3s ease; }

  /* Skeleton Shimmer Loader */
  .skel {
    position: relative; overflow: hidden; background: var(--panel-2);
    border-radius: 10px; border: 1px solid var(--border);
  }
  .skel-card { height: 92px; }
  .skel-line { height: 14px; border-radius: 6px; margin-bottom: 8px; }
  .skel::after {
    content: ""; position: absolute; inset: 0; transform: translateX(-100%);
    background: linear-gradient(90deg, transparent, rgba(255,255,255,0.06), transparent);
    animation: skelShimmer 1.35s infinite;
  }
  @keyframes skelShimmer { 100% { transform: translateX(100%); } }

  /* Navigation Tabs */
  .tabs {
    display: flex; gap: 7px; overflow-x: auto; -webkit-overflow-scrolling: touch;
    margin-bottom: 14px; padding-bottom: 5px; scrollbar-width: thin; max-width: 100%;
    position: sticky; top: 0; z-index: 25;
    background: linear-gradient(180deg, rgba(6,10,18,0.96) 80%, transparent);
    padding-top: 4px;
  }
  .tab {
    cursor: pointer; border: 1px solid var(--border); background: var(--panel); color: var(--muted);
    padding: 8px 13px; border-radius: 10px; font-size: 13px; font-weight: 600; white-space: nowrap;
    transition: all var(--ease); flex: 0 0 auto;
  }
  .tab:hover { border-color: var(--border-hi); color: var(--text-hi); background: var(--panel-2); }
  .tab.active {
    background: linear-gradient(135deg, #2563eb, #1d4ed8); color: #fff;
    border-color: #60a5fa; box-shadow: 0 4px 16px rgba(37,99,235,.32);
  }

  /* Layout Grids & Cards */
  .grid-4 { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 230px), 1fr)); gap: 12px; margin-bottom: 14px; }
  .grid-3 { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 260px), 1fr)); gap: 12px; margin-bottom: 14px; }
  .grid-2 { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 340px), 1fr)); gap: 13px; margin-bottom: 14px; }
  .grid-4 > *, .grid-3 > *, .grid-2 > *, .tv-shell > *, .wscn-grid > *, .wscn-spotlight > *, .pend-grid > *, .dual-cmp-grid > * { min-width: 0; max-width: 100%; }
  .card {
    background: var(--panel); border: 1px solid var(--border); border-top: 1px solid rgba(148,163,184,.12);
    border-radius: var(--radius); padding: 14px; min-width: 0; max-width: 100%;
    transition: border-color var(--ease), box-shadow var(--ease);
  }
  .card-hi { border-color: rgba(59,130,246,.52); background: linear-gradient(180deg, rgba(37,99,235,.09), var(--panel)); }
  .card-amber { border-color: rgba(245,158,11,.42); background: linear-gradient(180deg, rgba(245,158,11,.07), var(--panel)); }
  .card-green { border-color: rgba(16,185,129,.42); background: linear-gradient(180deg, rgba(16,185,129,.07), var(--panel)); }
  .pool-grid { display: flex; flex-wrap: wrap; gap: 6px; }
  .pool-chip {
    display: inline-flex; align-items: center; gap: 4px; padding: 4px 8px; border-radius: 8px;
    background: var(--panel-2); border: 1px solid var(--border); font-size: 11.5px;
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  }
  .pool-chip.is-major { border-color: rgba(59,130,246,.45); color: #bfdbfe; }
  .pool-chip.is-wild { border-color: rgba(245,158,11,.45); color: #fde68a; }
  .pool-chip.is-extra { border-color: rgba(168,85,247,.45); color: #e9d5ff; }
  .legacy-box { border: 1px dashed rgba(148,163,184,.4); background: rgba(13,21,38,.72); border-radius: 12px; padding: 13px; margin-top: 14px; }
  .card-title { font-size: 12px; color: var(--muted); display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 6px; margin-bottom: 6px; }
  .big { font-size: 26px; font-weight: 800; color: var(--text-hi); font-variant-numeric: tabular-nums; letter-spacing: -0.02em; line-height: 1.2; }
  .sub { font-size: 12px; color: var(--muted); margin-top: 6px; display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 6px; }
  .badge { font-size: 11px; padding: 2px 8px; border-radius: 999px; font-weight: 700; display: inline-flex; align-items: center; gap: 4px; white-space: nowrap; }
  .b-green { background: var(--green-bg); color: #34d399; }
  .b-red { background: var(--red-bg); color: #f87171; }
  .b-amber { background: var(--amber-bg); color: #fbbf24; }
  .b-blue { background: var(--blue-bg); color: #93c5fd; }
  .b-purple { background: var(--purple-bg); color: #d8b4fe; }
  .b-gray { background: #1a263a; color: var(--muted); }
  .section-h { font-size: 14.5px; font-weight: 700; color: var(--text-hi); margin: 0 0 10px; display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; }

  /* Tables & Sorting */
  .tbl-wrap { width: 100%; max-width: 100%; overflow-x: auto; -webkit-overflow-scrolling: touch; }
  table { width: 100%; border-collapse: collapse; font-size: 12.8px; font-variant-numeric: tabular-nums; }
  th { text-align: left; color: var(--muted); font-weight: 600; font-size: 11.8px; padding: 8px 9px; border-bottom: 1px solid var(--border); white-space: nowrap; background: var(--panel); user-select: none; }
  th.sortable { cursor: pointer; transition: color var(--ease); }
  th.sortable:hover { color: var(--text-hi); }
  th.sort-active { color: #93c5fd; }
  td { padding: 8px 9px; border-bottom: 1px solid rgba(30,45,69,.72); white-space: nowrap; }
  tr.clickable { cursor: pointer; transition: background var(--ease); }
  tr:hover td { background: rgba(59,130,246,.06); }
  tr.row-diff td { background: rgba(239,68,68,.11); }
  tr.row-anomaly td { color: var(--muted); opacity: 0.72; }
  .sym-link {
    cursor: pointer; color: #93c5fd; font-weight: 700; text-decoration: none;
    display: inline-flex; align-items: center; gap: 4px;
  }
  .sym-link:hover { color: #fff; text-decoration: underline; }

  /* Signal ID Chip */
  .sig-chip {
    display: inline-flex; align-items: center; gap: 5px; padding: 2px 7px; border-radius: 6px;
    background: var(--panel-2); border: 1px solid var(--border-hi); color: #cbd5e1;
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 11.2px;
    cursor: pointer; transition: all var(--ease); max-width: 240px;
  }
  .sig-chip:hover { border-color: #60a5fa; color: #fff; background: var(--panel-3); }
  .sig-chip-full { word-break: break-all; white-space: normal; max-width: 100%; }

  /* Pending Live Order Cards */
  .pend-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 300px), 1fr)); gap: 11px; }
  .pend-card {
    background: var(--panel-2); border: 1px solid var(--border-hi); border-left: 3px solid var(--amber);
    border-radius: 12px; padding: 12px 13px; cursor: pointer; transition: all var(--ease);
  }
  .pend-card:hover { border-color: #60a5fa; transform: translateY(-1px); background: var(--panel-3); }
  .pend-card.is-expired { border-color: rgba(239,68,68,.55); border-left-color: var(--red); background: rgba(239,68,68,.09); }
  .pend-card.is-urgent { border-left-color: #ef4444; }
  .pend-prog-track { width: 100%; height: 7px; border-radius: 999px; background: #1e2d45; overflow: hidden; margin: 7px 0 4px; }
  .pend-prog-fill { height: 100%; border-radius: 999px; transition: width .6s linear; }

  /* Dual-Book Side-by-Side Comparison Cards */
  .dual-cmp-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 460px), 1fr)); gap: 11px; }
  .dual-cmp-card {
    background: var(--panel-2); border: 1px solid var(--border); border-radius: 12px;
    padding: 12px; cursor: pointer; transition: all var(--ease);
  }
  .dual-cmp-card:hover { border-color: #60a5fa; transform: translateY(-1px); }
  .dual-cmp-card.has-diff { border-color: rgba(239,68,68,.55); background: linear-gradient(180deg, rgba(239,68,68,.08), var(--panel-2)); }
  .dual-cmp-cols { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-top: 8px; }
  .dual-side-col { background: rgba(6,10,18,.55); border: 1px solid var(--border); border-radius: 9px; padding: 9px 10px; font-size: 12px; }
  .dual-side-col.is-diff { border-color: rgba(245,158,11,.6); background: rgba(245,158,11,.08); }

  /* Risk Heatmap */
  .dir-split-bar { display: flex; width: 100%; height: 10px; border-radius: 999px; overflow: hidden; background: #1e2d45; margin: 8px 0 12px; }
  .heat-list { display: flex; flex-direction: column; gap: 7px; }
  .heat-row {
    display: grid; grid-template-columns: minmax(110px, 1.1fr) minmax(80px, 0.8fr) minmax(130px, 1.8fr) minmax(105px, 0.9fr);
    align-items: center; gap: 10px; padding: 8px 11px; border-radius: 10px;
    background: var(--panel-2); border: 1px solid var(--border); cursor: pointer; transition: all var(--ease);
  }
  .heat-row:hover { border-color: #60a5fa; background: var(--panel-3); }
  .heat-row.is-danger { border-color: rgba(239,68,68,.65); background: rgba(239,68,68,.12); animation: dangerPulse 2.2s infinite; }
  @keyframes dangerPulse { 0%,100% { box-shadow: 0 0 0 0 rgba(239,68,68,0); } 50% { box-shadow: 0 0 0 2px rgba(239,68,68,.28); } }
  .heat-bar-track { width: 100%; height: 8px; border-radius: 999px; background: #1e2d45; overflow: hidden; }
  .heat-bar-fill { height: 100%; border-radius: 999px; }

  /* Bars, Forms, Buttons */
  .bar-bg { width: 82px; height: 7px; background: #1e2d45; border-radius: 999px; overflow: hidden; display: inline-block; vertical-align: middle; margin-right: 6px; }
  .bar-fg { height: 100%; border-radius: 999px; }
  .prog-track { width: 100%; height: 9px; background: #1e2d45; border-radius: 999px; overflow: hidden; margin-top: 8px; }
  .prog-fill { height: 100%; border-radius: 999px; transition: width .25s ease; }
  .risk-track { width: 100%; height: 5px; background: #1e2d45; border-radius: 999px; overflow: hidden; margin-top: 8px; }
  .pos { color: var(--green); }
  .neg { color: var(--red); }
  .warn { color: var(--amber); }
  .hidden { display: none !important; }
  .chart-box { width: 100%; height: 245px; position: relative; user-select: none; }
  .chart-box-sm { width: 100%; height: 120px; position: relative; margin-top: 8px; }
  .eq-tooltip {
    position: absolute; pointer-events: none; z-index: 20; min-width: 195px;
    background: rgba(13,21,38,.96); border: 1px solid var(--border-hi); border-radius: 10px;
    padding: 8px 10px; font-size: 11.8px; box-shadow: var(--shadow); backdrop-filter: blur(6px);
  }
  .eq-tooltip-row { display: flex; justify-content: space-between; gap: 12px; margin-top: 2px; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
  .form-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 165px), 1fr)); gap: 12px; }
  label { display: block; font-size: 12px; color: var(--muted); margin-bottom: 4px; }
  input, select {
    width: 100%; padding: 7px 10px; border-radius: 8px; border: 1px solid var(--border-hi);
    background: var(--panel-2); color: var(--text); font-size: 12.8px; font-family: inherit;
    transition: border-color var(--ease);
  }
  input[type="range"] { padding: 0; border: none; background: transparent; accent-color: var(--blue); cursor: pointer; }
  input:focus, select:focus { outline: none; border-color: var(--blue); }
  .btn {
    cursor: pointer; border: 1px solid var(--border-hi); background: var(--panel-2); color: var(--text);
    padding: 6px 11px; border-radius: 8px; font-size: 12px; font-weight: 600; transition: all var(--ease);
    display: inline-flex; align-items: center; gap: 5px; justify-content: center;
  }
  .btn:hover { background: var(--panel-3); border-color: #47648f; }
  .btn-primary { background: #2563eb; border-color: #3b82f6; color: #fff; }
  .btn-primary:hover { background: #1d4ed8; }
  .btn-danger { background: rgba(239,68,68,.14); border-color: rgba(239,68,68,.4); color: #fca5a5; }
  .btn-sm { padding: 4px 8px; font-size: 11.5px; }
  .result-box {
    margin-top: 12px; padding: 13px; border-radius: 12px; border: 1px solid var(--border-hi); background: var(--panel-2);
  }
  .review-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 400px), 1fr)); gap: 10px; }
  .review-card {
    background: var(--panel-2); border: 1px solid var(--border); border-radius: 11px; padding: 11px 13px;
    font-size: 12.5px; white-space: pre-wrap; line-height: 1.5;
  }
  .callout {
    background: rgba(245,158,11,.08); border: 1px solid rgba(245,158,11,.32); border-radius: 12px;
    padding: 13px 15px; font-size: 12.5px; color: #fde68a;
  }
  .callout ul { margin: 6px 0 0; padding-left: 18px; color: #e2e8f0; }
  .callout li { margin-bottom: 4px; }
  .spec-freeze {
    background: rgba(59,130,246,.07); border: 1px solid rgba(59,130,246,.32); border-radius: 12px;
    padding: 13px 15px; font-size: 12.5px;
  }
  .conc-strip {
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px;
    padding: 10px 13px; border-radius: 11px; background: var(--panel-2); border: 1px solid var(--border);
    margin-bottom: 12px; font-size: 12.5px;
  }
  .conc-strip.warn-box { border-color: rgba(245,158,11,.5); background: rgba(245,158,11,.09); }
  .earnings-banner {
    background: linear-gradient(90deg, rgba(239,68,68,.12), rgba(245,158,11,.09));
    border: 1px solid rgba(245,158,11,.35); border-radius: 12px; padding: 11px 13px; margin-bottom: 12px;
    display: flex; flex-wrap: wrap; align-items: center; gap: 8px; font-size: 12px;
  }
  .filter-row { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
  .fbtn {
    cursor: pointer; border: 1px solid var(--border); background: var(--panel-2); color: var(--muted);
    padding: 5px 10px; border-radius: 8px; font-size: 12px; font-weight: 600; transition: all var(--ease);
  }
  .fbtn:hover { border-color: var(--border-hi); color: var(--text); }
  .fbtn.active { background: #2563eb; color: #fff; border-color: #60a5fa; }
  .search-input { width: 180px; padding: 5px 10px; font-size: 12px; }
  .filter-select { width: auto; min-width: 112px; padding: 5px 9px; font-size: 12px; }
  .kv-row { display: flex; justify-content: space-between; align-items: center; gap: 8px; padding: 6px 0; border-bottom: 1px solid rgba(30,45,69,.65); font-size: 12.4px; }
  .kv-row:last-child { border-bottom: none; }
  .event-list { max-height: 220px; overflow-y: auto; font-size: 12px; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; color: #cbd5e1; }
  .event-item { padding: 4px 0; border-bottom: 1px dashed rgba(51,74,107,.6); }
  .collapsed-bar {
    padding: 11px 14px; border-radius: 11px; background: var(--panel); border: 1px solid var(--border);
    margin-bottom: 14px; font-size: 13px; color: var(--muted); display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 8px;
  }
  .empty-state {
    text-align: center; padding: 26px 16px; border: 1px dashed var(--border-hi); border-radius: 12px;
    background: rgba(13,21,38,.45); color: var(--muted);
  }
  .empty-state .es-icon { font-size: 24px; margin-bottom: 6px; }
  .empty-state .es-title { font-size: 13.5px; font-weight: 700; color: #cbd5e1; margin-bottom: 3px; }
  .empty-state .es-sub { font-size: 12px; color: var(--muted); }

  /* Slide-Over Detail Drawer */
  .drawer-backdrop {
    position: fixed; inset: 0; background: rgba(2,6,14,.68); backdrop-filter: blur(3px);
    z-index: 90; opacity: 0; pointer-events: none; transition: opacity .2s ease;
  }
  .drawer-backdrop.open { opacity: 1; pointer-events: auto; }
  .detail-drawer {
    position: fixed; top: 0; right: 0; height: 100vh; width: 490px; max-width: 100vw; z-index: 100;
    background: #0a1120; border-left: 1px solid var(--border-hi); box-shadow: -12px 0 40px rgba(0,0,0,.55);
    transform: translateX(100%); transition: transform .24s cubic-bezier(.22,.61,.36,1);
    display: flex; flex-direction: column;
  }
  .detail-drawer.open { transform: translateX(0); }
  .drawer-head {
    padding: 15px 18px; border-bottom: 1px solid var(--border); background: var(--panel);
    display: flex; align-items: flex-start; justify-content: space-between; gap: 10px;
  }
  .drawer-body { padding: 14px 18px; overflow-y: auto; flex: 1; }
  .drawer-foot {
    padding: 12px 18px; border-top: 1px solid var(--border); background: var(--panel);
    display: flex; flex-wrap: wrap; gap: 8px;
  }
  .drawer-section {
    background: var(--panel-2); border: 1px solid var(--border); border-radius: 11px;
    padding: 11px 13px; margin-bottom: 11px;
  }
  .drawer-section-h { font-size: 12px; font-weight: 700; color: #93c5fd; margin-bottom: 7px; display: flex; justify-content: space-between; align-items: center; }

  /* Trade Replay Modal */
  .replay-backdrop {
    position: fixed; inset: 0; background: rgba(2,6,14,.78); backdrop-filter: blur(4px);
    z-index: 110; display: flex; align-items: center; justify-content: center; padding: 14px;
    opacity: 0; pointer-events: none; transition: opacity .2s ease;
  }
  .replay-backdrop.open { opacity: 1; pointer-events: auto; }
  .replay-modal {
    width: 920px; max-width: 100%; max-height: 92vh; overflow-y: auto;
    background: #0b1222; border: 1px solid var(--border-hi); border-radius: 16px;
    box-shadow: 0 24px 70px rgba(0,0,0,.65); padding: 16px 18px;
  }
  .replay-chart-wrap {
    width: 100%; height: 340px; border-radius: 12px; border: 1px solid var(--border);
    background: #060a12; margin: 10px 0; overflow: hidden;
  }
  .replay-hud {
    display: flex; flex-wrap: wrap; justify-content: space-between; gap: 8px;
    padding: 8px 12px; border-radius: 10px; background: var(--panel-2); border: 1px solid var(--border);
    font-size: 12.2px; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; margin-bottom: 10px;
  }
  .replay-controls { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }

  /* Isolated Sandbox */
  .sandbox-banner {
    background: linear-gradient(90deg, rgba(239,68,68,.15), rgba(245,158,11,.13));
    border: 1px solid rgba(239,68,68,.45); border-radius: 10px; padding: 10px 13px;
    font-size: 12.5px; color: #fecaca; margin-bottom: 12px; font-weight: 600;
  }
  .sandbox-sliders { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 210px), 1fr)); gap: 12px; margin-bottom: 12px; }
  .slider-row { background: var(--panel-2); border: 1px solid var(--border); border-radius: 10px; padding: 10px 12px; }
  .slider-head { display: flex; justify-content: space-between; align-items: center; font-size: 12px; margin-bottom: 6px; }
  .slider-val { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-weight: 700; color: #93c5fd; }

  /* Toasts */
  .toast-stack { position: fixed; right: 18px; bottom: 18px; z-index: 140; display: flex; flex-direction: column; gap: 8px; pointer-events: none; }
  .toast-item {
    background: #13223b; border: 1px solid #3b82f6; color: #f1f5f9; border-radius: 10px;
    padding: 9px 14px; font-size: 12.5px; font-weight: 600; box-shadow: var(--shadow);
    animation: toastIn .18s ease;
  }
  @keyframes toastIn { from { opacity: 0; transform: translateY(10px); } to { opacity: 1; transform: translateY(0); } }

  /* TradingView Terminal Layout */
  .tv-shell { display: grid; grid-template-columns: minmax(0, 1fr) 310px; gap: 14px; align-items: start; }
  .tv-toolbar { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 10px; }
  .tv-chart-wrap { width: 100%; height: 560px; border-radius: 12px; overflow: hidden; border: 1px solid var(--border-hi); background: #0b0f17; }
  .tv-ctx-bar {
    display: flex; flex-wrap: wrap; gap: 8px; align-items: center;
    padding: 8px 12px; border-radius: 10px; background: var(--panel-2);
    border: 1px solid var(--border); margin-bottom: 10px; font-size: 12px;
  }
  .wl-list { max-height: 540px; overflow-y: auto; margin-top: 8px; }
  .wl-item {
    display: flex; justify-content: space-between; align-items: center; gap: 8px;
    padding: 8px 10px; border-radius: 9px; cursor: pointer; border: 1px solid transparent; transition: background .12s;
  }
  .wl-item:hover { background: var(--panel-2); border-color: var(--border); }
  .wl-item.active { background: rgba(37,99,235,.18); border-color: rgba(59,130,246,.5); }
  .wl-sym { font-weight: 700; font-size: 13px; }
  .wl-sub { font-size: 12px; color: var(--muted); }
  .wl-px { text-align: right; font-variant-numeric: tabular-nums; }
  .tv-ticker-wrap { margin-bottom: 12px; border-radius: 12px; overflow: hidden; border: 1px solid var(--border); background: var(--panel); min-height: 46px; }

  /* WallstreetCN Intel Layout */
  .wscn-spotlight { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 210px), 1fr)); gap: 10px; margin-bottom: 6px; }
  .spot-card {
    background: linear-gradient(180deg, rgba(239,68,68,.09), var(--panel));
    border: 1px solid rgba(239,68,68,.32); border-radius: 13px; padding: 12px 13px; min-width: 0;
  }
  .spot-card.med { background: linear-gradient(180deg, rgba(245,158,11,.08), var(--panel)); border-color: rgba(245,158,11,.32); }
  .spot-title { font-size: 13px; font-weight: 700; margin: 6px 0 4px; color: #f8fafc; }
  .spot-cd { font-size: 17px; font-weight: 800; color: #fbbf24; font-variant-numeric: tabular-nums; margin: 4px 0; }
  .wscn-grid { display: grid; grid-template-columns: minmax(0, 44%) minmax(0, 56%); gap: 14px; align-items: start; }
  .news-stream { max-height: 900px; overflow-y: auto; padding-right: 4px; }
  .news-item {
    position: relative; padding: 10px 12px 10px 18px; border-left: 2px solid var(--border-hi);
    margin-left: 6px; margin-bottom: 9px; background: var(--panel-2); border-radius: 0 10px 10px 0;
  }
  .news-item.imp { border-left-color: #ef4444; background: rgba(239,68,68,.08); }
  .news-item::before {
    content: ""; position: absolute; left: -6px; top: 14px; width: 10px; height: 10px;
    border-radius: 50%; background: #475569; border: 2px solid var(--bg);
  }
  .news-item.imp::before { background: #ef4444; box-shadow: 0 0 8px rgba(239,68,68,.7); }
  .news-head { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 6px; margin-bottom: 4px; font-size: 12px; color: var(--muted); }
  .news-title { font-size: 13px; font-weight: 700; margin-bottom: 3px; color: #f1f5f9; }
  .news-item.imp .news-title, .news-item.imp .news-body-hl { color: #fca5a5; }
  .news-body { font-size: 12.5px; color: #cbd5e1; line-height: 1.5; white-space: pre-wrap; word-break: break-word; }
  .macro-scroll { max-height: 430px; overflow-y: auto; }
  .earn-scroll { max-height: 410px; overflow-y: auto; }
  .stars-4 { color: #ef4444; font-weight: 800; }
  .stars-3 { color: #f59e0b; font-weight: 700; }
  .stars-2 { color: #94a3b8; }

  @media (max-width: 980px) {
    .wscn-grid { grid-template-columns: minmax(0, 1fr); }
    .tv-shell { grid-template-columns: minmax(0, 1fr); }
    .dual-cmp-cols { grid-template-columns: 1fr; }
    .topbar-right { align-items: flex-start; width: 100%; }
    .quick-search-wrap { width: 100%; }
  }
  @media (max-width: 640px) {
    .wrap { padding: 10px 10px 48px; }
    .card { padding: 12px; border-radius: 12px; }
    .title { font-size: 17px; }
    .meta, .sub, .card-title, .badge, .fbtn, .btn { font-size: 12px; }
    .tab, .btn { min-height: 40px; }
    .btn-sm { min-height: 32px; }
    .fbtn { min-height: 36px; }
    table { font-size: 12px; }
    th, td { padding: 7px 8px; }
    .tbl-wrap::before {
      content: "← 左右滑动查看完整列 →";
      display: block; font-size: 11.5px; color: #64748b; padding: 2px 0 6px;
    }
    .tbl-wrap th:first-child, .tbl-wrap td:first-child {
      position: sticky; left: 0; background: var(--panel); z-index: 2;
      box-shadow: 2px 0 6px rgba(0,0,0,0.35);
    }
    tr.row-diff td:first-child { background: #261620; }
    .tv-chart-wrap { height: 420px; }
    .search-input, .filter-select { width: 100% !important; max-width: 100%; }
    .heat-row { grid-template-columns: 1fr 1fr; gap: 6px; }
    .detail-drawer { width: 100vw; max-width: 100vw; border-left: none; }
    .replay-backdrop { padding: 0; }
    .replay-modal { width: 100vw; max-width: 100vw; height: 100vh; max-height: 100vh; border-radius: 0; }
    .replay-chart-wrap { height: 260px; }
  }
</style>
</head>
<body>
<div class="wrap">
  <div class="topbar">
    <div style="min-width:0;max-width:100%;">
      <div class="title">
        📊 Paper #6 量化与行情情报终端
        <span class="pill pill-v4">v4.0 Showcase</span>
        <span class="pill pill-snap">📸 云端快照 · 实时倒计时</span>
        <span class="pill">1号路 #46C</span>
        <span class="pill pill-amber">2号路 Muse #6 v3.7</span>
      </div>
      <div class="meta" id="metaLine">正在加载双轨账本快照...</div>
      <div class="next-upd-strip" id="nextUpdateStrip">
        <span class="upd-chip"><span class="live-dot"></span><span id="t1NextCd">1号路下轮更新 计算中...</span></span>
        <span class="upd-chip"><span class="live-dot amber"></span><span id="t2NextCd">2号路下轮更新 计算中...</span></span>
      </div>
    </div>
    <div class="topbar-right">
      <div class="quick-search-wrap">
        <input id="quickSearchInput" placeholder="🔎 搜标的直达详情 / K线..." autocomplete="off" oninput="onQuickSearchInput()" onfocus="onQuickSearchInput()" />
        <span class="qs-kbd">/</span>
        <div id="quickSearchDrop" class="qs-dropdown hidden"></div>
      </div>
      <div class="meta" id="safetyLine">🛡️ 纯公开行情虚拟盘 · 零实盘密钥 · 双账本完全隔离</div>
    </div>
  </div>

  <!-- Fatal Boot Error Banner -->
  <div id="bootErrorBanner" class="err-boundary hidden"></div>

  <!-- Top Alert Banner -->
  <div id="topAlertBanner" class="alert-stack hidden"></div>

  <!-- Executive Hero Command Cockpit (Skeleton shown immediately on first paint) -->
  <div id="heroCockpit" class="hero-cockpit">
    <div class="skel skel-card"></div>
    <div class="skel skel-card"></div>
    <div class="skel skel-card"></div>
    <div class="skel skel-card"></div>
    <div class="skel skel-card"></div>
    <div class="skel skel-card"></div>
  </div>

  <div class="tabs">
    <button class="tab active" id="tabBtn-track1" onclick="switchTab('track1', this)">📈 1号路·日线趋势</button>
    <button class="tab" id="tabBtn-track2" onclick="switchTab('track2', this)">⚡ 2号路·Muse #6</button>
    <button class="tab" id="tabBtn-tv" onclick="switchTab('tv', this)">📺 行情终端 (TradingView)</button>
    <button class="tab" id="tabBtn-intel" onclick="switchTab('intel', this)">📰 华尔街见闻 · 财报与宏观</button>
    <button class="tab" id="tabBtn-radar" onclick="switchTab('radar', this)">🎯 动态突破雷达</button>
    <button class="tab" id="tabBtn-reviews" onclick="switchTab('reviews', this)">📝 逐笔复盘 & 流水</button>
    <button class="tab" id="tabBtn-copilot" onclick="switchTab('copilot', this)">🧮 Stage 1 计算器 & 台账</button>
    <button class="tab" id="tabBtn-health" onclick="switchTab('health', this)">🛡️ 风控与体检</button>
  </div>

  <!-- TAB 1: Track 1 Daily Trend (#46 Combo C) -->
  <div id="tab-track1">
    <div class="grid-4" id="kpiCards">
      <div class="skel skel-card"></div>
      <div class="skel skel-card"></div>
      <div class="skel skel-card"></div>
      <div class="skel skel-card"></div>
    </div>
    <div id="track1ConcStrip"></div>
    <div id="riskHeatmapCard" style="margin-bottom:14px;"></div>
    <div class="card" style="margin-bottom:14px;">
      <div class="section-h">
        <span>1号路在途持仓明细（点击行打开详情抽屉 · 点标的跳 TradingView）</span>
        <span class="meta" id="posCountMeta"></span>
      </div>
      <div class="tbl-wrap"><table>
        <thead><tr><th>标的</th><th>市场</th><th>方向</th><th>开仓价</th><th>现价</th><th>动态止损</th><th>距止损</th><th>名义仓位</th><th>初始预算</th><th>剩余风险</th><th>浮动盈亏</th><th>状态</th></tr></thead>
        <tbody id="posBody"></tbody>
      </table></div>
    </div>
    <div class="card" style="margin-bottom:14px;">
      <div class="section-h">
        <span>交互式净值曲线（悬停看权益/回撤/浮盈/持仓 · 拖拽缩放）</span>
        <div class="filter-row">
          <div class="filter-row" id="eqSeriesBtns">
            <button class="fbtn active" onclick="renderEquityChart('total', this)">三池合计 ($4,200)</button>
            <button class="fbtn" onclick="renderEquityChart('live_cand', this)">实盘候选 币+美 ($2,800)</button>
            <button class="fbtn" onclick="renderEquityChart('crypto', this)">币安日线 ($1,400)</button>
            <button class="fbtn" onclick="renderEquityChart('us', this)">美股日线 ($1,400)</button>
            <button class="fbtn" onclick="renderEquityChart('sim6_15m', this)">Muse #6 15m主 ($1,400)</button>
            <button class="fbtn" onclick="renderEquityChart('sim6_1m', this)">Muse #6 1m审计 ($1,400)</button>
          </div>
          <div class="filter-row" id="eqRangeBtns">
            <button class="fbtn active" onclick="setEqTimeframe('all', this)">全部</button>
            <button class="fbtn" onclick="setEqTimeframe('7d', this)">7天</button>
            <button class="fbtn" onclick="setEqTimeframe('72h', this)">72h</button>
            <button class="fbtn" onclick="setEqTimeframe('24h', this)">24h</button>
          </div>
          <button class="btn btn-sm hidden" id="eqZoomResetBtn" onclick="resetEqZoom()">🔄 重置缩放</button>
        </div>
      </div>
      <div class="meta" id="eqSeriesNote" style="margin-bottom:6px;"></div>
      <div class="chart-box" id="eqChart"></div>
    </div>
    <div id="track1ClosedSummary" style="margin-top:14px;"></div>
    <div id="track1RulesPanel" style="margin-top:14px;"></div>
  </div>

  <!-- TAB 2: Track 2 Muse #6 Counter-Limit Benchmark -->
  <div id="tab-track2" class="hidden">
    <div id="sim6Container"><div class="skel skel-card"></div></div>
  </div>

  <!-- TAB 3: TradingView Pro Market Terminal -->
  <div id="tab-tv" class="hidden">
    <div class="tv-ticker-wrap" id="tvTickerMount"></div>
    <div class="tv-shell">
      <div>
        <div class="card" style="padding:12px;">
          <div class="tv-toolbar">
            <div class="filter-row">
              <input id="tvCustomSym" class="search-input" style="width:220px;" placeholder="输入任意代码 如 NVDA / SOLUSDT / XAUUSD" onkeydown="if(event.key==='Enter') loadCustomTvSymbol()" />
              <button class="btn btn-primary" onclick="loadCustomTvSymbol()">加载 K 线</button>
              <span class="badge b-blue" id="tvActiveLabel">BINANCE:BTCUSDT</span>
            </div>
            <div class="filter-row" id="tvTfBtns">
              <button class="fbtn" onclick="setTvInterval('15', this)">15m</button>
              <button class="fbtn" onclick="setTvInterval('60', this)">1h</button>
              <button class="fbtn" onclick="setTvInterval('240', this)">4h</button>
              <button class="fbtn active" onclick="setTvInterval('D', this)">日线 1D</button>
              <button class="fbtn" onclick="setTvInterval('W', this)">周线 1W</button>
            </div>
          </div>
          <div class="tv-ctx-bar" id="tvStrategyCtx">选择右侧自选标的，可叠加显示系统 20H/20L 通道、ATR% 与在途止损位。</div>
          <div class="tv-chart-wrap" id="tvChartContainer"></div>
        </div>
        <div class="card" style="margin-top:14px;padding:13px;">
          <div class="section-h" style="margin-bottom:8px;">
            <span>📐 当前标的系统策略与通道参数</span>
            <span class="meta">基于本系统快照数据（零外部报错组件）</span>
          </div>
          <div id="tvStrategyPanel"></div>
        </div>
      </div>

      <div class="card" style="padding:12px;">
        <div class="section-h" style="margin-bottom:8px;"><span>📋 自选行情列表</span><span class="meta">点击切换主图</span></div>
        <div class="filter-row" style="margin-bottom:8px;" id="wlTabs">
          <button class="fbtn active" onclick="setWatchlistCat('active', this)">🔥 持仓/挂单</button>
          <button class="fbtn" onclick="setWatchlistCat('crypto', this)">🟡 币安</button>
          <button class="fbtn" onclick="setWatchlistCat('us', this)">🔵 美股</button>
          <button class="fbtn" onclick="setWatchlistCat('hk', this)">🟣 港股</button>
          <button class="fbtn" onclick="setWatchlistCat('macro', this)">🌍 宏观</button>
        </div>
        <input id="wlSearch" class="search-input" style="width:100%;" placeholder="🔍 过滤自选标的..." oninput="renderWatchlist()" />
        <div class="wl-list" id="wlList"></div>
      </div>
    </div>
  </div>

  <!-- TAB 4: WallstreetCN Market Intelligence -->
  <div id="tab-intel" class="hidden">
    <div class="card" style="margin-bottom:14px;padding:13px 15px;">
      <div class="section-h" style="margin-bottom:10px;">
        <span>🇺🇸 美国核心重磅数据倒计时（非农 NFP / CPI / 核心 PCE / 美联储 FOMC / 零售 / PMI）</span>
        <span class="meta" id="intelUpdatedMeta">加载中...</span>
      </div>
      <div class="wscn-spotlight" id="usSpotlightGrid"></div>
    </div>

    <div class="wscn-grid">
      <div class="card">
        <div class="section-h">
          <span>⚡ 7×24 全球实时快讯（华尔街见闻）</span>
          <button class="btn btn-sm btn-primary" id="btnRefreshLive" onclick="fetchBrowserLiveWscn()">🔄 实时刷新</button>
        </div>
        <div class="filter-row" style="margin-bottom:10px;">
          <button class="fbtn active" onclick="setNewsFilter('all', this)">全部</button>
          <button class="fbtn" onclick="setNewsFilter('imp', this)">🔴 仅看重磅</button>
          <input id="newsSearch" class="search-input" style="width:160px;" placeholder="🔍 搜关键词..." oninput="renderNewsStream()" />
        </div>
        <div class="meta" id="liveRefreshMsg" style="margin-bottom:8px;"></div>
        <div class="news-stream" id="newsStream"></div>
      </div>

      <div>
        <div class="card" style="margin-bottom:14px;">
          <div class="section-h">
            <span>📅 全球重磅宏观经济日历（北京时间）</span>
            <button class="btn btn-sm" id="btnToggleTvCal" onclick="toggleTvEconCalendar()">📊 切换 TradingView 实时日历</button>
          </div>
          <div id="wscnMacroPane">
            <div class="filter-row" style="margin-bottom:10px;">
              <button class="fbtn active" id="mFutureBtn" onclick="toggleMacroFutureOnly(this)">📅 仅看今日及未来</button>
              <button class="fbtn active" id="mImpBtn" onclick="toggleMacroHighOnly(this)">🔥 仅看重磅 (≥3★)</button>
              <button class="fbtn active" onclick="setMacroCountry('US', this)">🇺🇸 美国</button>
              <button class="fbtn" onclick="setMacroCountry('CN', this)">🇨🇳 中国</button>
              <button class="fbtn" onclick="setMacroCountry('ALL', this)">🌍 全球</button>
              <input id="macroSearch" class="search-input" style="width:140px;" placeholder="🔍 搜非农/CPI/PCE..." oninput="renderMacroCalendar()" />
            </div>
            <div class="tbl-wrap macro-scroll"><table>
              <thead><tr><th>时间 (北京)</th><th>国家</th><th>星级</th><th>事件 / 指标</th><th>前值</th><th>预期</th><th>今值</th></tr></thead>
              <tbody id="macroBody"></tbody>
            </table></div>
          </div>
          <div id="tvMacroPane" class="hidden" style="min-height:460px;"></div>
        </div>

        <div class="card">
          <div class="section-h">
            <span>📊 美股 & 港股重点财报日历（含策略 ≤3 天避雷预警）</span>
            <span class="meta" id="earnCountMeta"></span>
          </div>
          <div class="filter-row" style="margin-bottom:10px;">
            <button class="fbtn active" onclick="setEarnFilter('all', this)">全部</button>
            <button class="fbtn" onclick="setEarnFilter('US', this)">🇺🇸 美股</button>
            <button class="fbtn" onclick="setEarnFilter('HK', this)">🇭🇰 港股</button>
            <button class="fbtn" onclick="setEarnFilter('soon', this)">⚠️ 30天内</button>
            <button class="fbtn" onclick="setEarnFilter('pool', this)">📌 仅池内</button>
            <input id="earnSearch" class="search-input" style="width:130px;" placeholder="🔍 搜代码/公司..." oninput="renderEarningsCalendar()" />
          </div>
          <div class="tbl-wrap earn-scroll"><table id="earnTable">
            <thead id="earnHead"></thead>
            <tbody id="earnBody"></tbody>
          </table></div>
        </div>
      </div>
    </div>
  </div>

  <!-- TAB 5: Breakout Radar & Earnings -->
  <div id="tab-radar" class="hidden">
    <div id="earningsBanner"></div>
    <div class="card">
      <div class="section-h">
        <span>全市场动态突破雷达（点击标的直接看 TradingView K线）</span>
        <div class="filter-row">
          <input id="radarSearch" class="search-input" placeholder="🔍 搜索代码或名称..." oninput="renderRadar()" />
          <button class="fbtn active" onclick="setRadarMarket('all', this)">全部</button>
          <button class="fbtn" onclick="setRadarMarket('crypto', this)">币安</button>
          <button class="fbtn" onclick="setRadarMarket('us', this)">美股</button>
          <button class="fbtn" onclick="setRadarMarket('hk', this)">港股</button>
        </div>
      </div>
      <div class="tbl-wrap"><table>
        <thead><tr><th>标的</th><th>市场</th><th>现价</th><th>ATR%</th><th>目标通道(20H/20L)</th><th>触发进度</th><th>下次财报</th><th>信号 / 一致性校验</th></tr></thead>
        <tbody id="radarBody"></tbody>
      </table></div>
      <div id="radarAnomalyBar" style="margin-top:10px;"></div>
    </div>
  </div>

  <!-- TAB 6: Unified Trade Reviews & Ledger -->
  <div id="tab-reviews" class="hidden">
    <div class="card" style="margin-bottom:14px;">
      <div class="section-h">
        <span>双轨逐笔复盘总结（对齐 Muse 3 行格式：信号背景 / 持仓路径 / 结论）</span>
        <div class="filter-row">
          <button class="fbtn active" onclick="setReviewFilter('all', this)">全部</button>
          <button class="fbtn" onclick="setReviewFilter('track1', this)">1号路·日线</button>
          <button class="fbtn" onclick="setReviewFilter('sim6_15m', this)">2号路·#6(15m主)</button>
          <button class="fbtn" onclick="setReviewFilter('sim6_1m', this)">2号路·#6(1m审计)</button>
          <button class="fbtn" onclick="setReviewFilter('sim4', this)">2号路·#4信号源</button>
        </div>
      </div>
      <div id="reviewsList" class="review-grid"></div>
    </div>
    <div class="card">
      <div class="section-h">
        <span>统一历史平仓流水（点击行看详情抽屉 · 🎬 一键交易回放）</span>
        <div class="filter-row">
          <span class="meta" id="tradesCountMeta"></span>
          <button class="btn btn-sm" onclick="exportClosedTradesCSV()">⬇️ 导出 CSV</button>
          <button class="btn btn-sm" onclick="exportClosedTradesJSON()">⬇️ 导出 JSON</button>
        </div>
      </div>
      <div class="filter-row" style="margin-bottom:10px;">
        <input id="tradeSearch" class="search-input" placeholder="🔍 搜标的 / signal_id..." oninput="renderReviews()" />
        <select id="tradeBookSel" class="filter-select" onchange="renderReviews()">
          <option value="all">全部账本</option>
          <option value="track1">1号路·日线</option>
          <option value="sim6_15m">2号路·#6(15m主)</option>
          <option value="sim6_1m">2号路·#6(1m审计)</option>
          <option value="sim4">2号路·#4信号源</option>
          <option value="v36_legacy">旧归档·v3.6</option>
        </select>
        <select id="tradeSideSel" class="filter-select" onchange="renderReviews()">
          <option value="all">全部方向</option>
          <option value="LONG">LONG</option>
          <option value="SHORT">SHORT</option>
        </select>
        <select id="tradeOutcomeSel" class="filter-select" onchange="renderReviews()">
          <option value="all">全部结果</option>
          <option value="win">仅盈利</option>
          <option value="loss">仅亏损</option>
        </select>
        <select id="tradeRangeSel" class="filter-select" onchange="renderReviews()">
          <option value="all">全部时间</option>
          <option value="24h">近 24h</option>
          <option value="7d">近 7 天</option>
          <option value="30d">近 30 天</option>
        </select>
      </div>
      <div class="tbl-wrap"><table>
        <thead><tr>
          <th>标的</th>
          <th class="sortable sort-active" id="thTr-closed" onclick="sortTradesBy('closed')">平仓时间 ▼</th>
          <th>账本</th>
          <th>方向</th>
          <th>入场</th>
          <th>出场</th>
          <th class="sortable" id="thTr-pnl" onclick="sortTradesBy('pnl')">净盈亏</th>
          <th class="sortable" id="thTr-r" onclick="sortTradesBy('r')">R倍数</th>
          <th class="sortable" id="thTr-hold" onclick="sortTradesBy('hold')">持仓时长</th>
          <th>出场原因</th>
          <th>操作</th>
        </tr></thead>
        <tbody id="tradesBody"></tbody>
      </table></div>
    </div>
  </div>

  <!-- TAB 7: Stage 1 Manual Calculator & localStorage Ledger -->
  <div id="tab-copilot" class="hidden">
    <div class="card" style="margin-bottom:14px;">
      <div class="section-h">
        <span>Stage 1 手动交易风控校验器（师傅规矩硬编码）</span>
        <span class="badge b-amber">默认风险 $14 · 上限 $21 (1.5%) · TP2 ≥ 2:1</span>
      </div>
      <div class="form-grid">
        <div><label>标的</label><input id="cSym" value="BTCUSDT" oninput="calcCopilot()" /></div>
        <div><label>方向</label><select id="cSide" onchange="calcCopilot()"><option value="LONG">做多 LONG</option><option value="SHORT">做空 SHORT</option></select></div>
        <div><label>账户总资金 ($)</label><input id="cEq" type="number" step="10" value="1400" oninput="calcCopilot()" /></div>
        <div><label>单笔风险预算 ($)</label><input id="cRisk" type="number" step="1" value="14" oninput="calcCopilot()" /></div>
        <div><label>计划入场价</label><input id="cEntry" type="number" step="any" value="50200" oninput="calcCopilot()" /></div>
        <div><label>止损价 (SL)</label><input id="cSL" type="number" step="any" value="48700" oninput="calcCopilot()" /></div>
        <div><label>TP1 (减仓 1/3)</label><input id="cTP1" type="number" step="any" value="52000" oninput="calcCopilot()" /></div>
        <div><label>TP2 主目标 (剩余 2/3)</label><input id="cTP2" type="number" step="any" value="53500" oninput="calcCopilot()" /></div>
      </div>
      <div class="result-box" id="copilotResult"></div>
    </div>

    <div class="card" style="margin-bottom:14px;">
      <div class="section-h">
        <span>📒 Stage 1 手动练习台账（浏览器本地永久保存）</span>
        <div class="filter-row">
          <button class="btn btn-primary" onclick="exportManualCSV()">⬇️ 导出 CSV</button>
          <button class="btn btn-danger" onclick="clearManualLedger()">清空台账</button>
        </div>
      </div>
      <div class="grid-4" id="manualKpis" style="margin-bottom:12px;"></div>
      <div class="tbl-wrap"><table>
        <thead><tr><th>标的</th><th>时间</th><th>方向</th><th>入场 / SL / TP2</th><th>风险($)</th><th>TP2 盈亏比</th><th>状态</th><th>实结盈亏($)</th><th>R倍数</th><th>操作</th></tr></thead>
        <tbody id="manualLedgerBody"></tbody>
      </table></div>
    </div>

    <!-- Isolated Parameter Sandbox -->
    <div class="card" id="sandboxCard" style="border-color:rgba(245,158,11,.42);"></div>
  </div>

  <!-- TAB 8: Risk & System Health -->
  <div id="tab-health" class="hidden">
    <div id="healthContainer"></div>
  </div>
</div>

<!-- Global Slide-Over Detail Drawer -->
<div id="drawerBackdrop" class="drawer-backdrop" onclick="closeDetailDrawer()"></div>
<aside id="detailDrawer" class="detail-drawer" role="dialog" aria-modal="true" aria-label="交易与信号详情">
  <div class="drawer-head" id="drawerHead"></div>
  <div class="drawer-body" id="drawerBody"></div>
  <div class="drawer-foot" id="drawerFoot"></div>
</aside>

<!-- Global Trade Replay Modal -->
<div id="replayBackdrop" class="replay-backdrop" onclick="if(event.target===this) closeTradeReplay()">
  <div id="replayModal" class="replay-modal" role="dialog" aria-modal="true" aria-label="交易路径回放"></div>
</div>

<!-- Toast Notifications -->
<div id="toastStack" class="toast-stack"></div>

<script>
window.__PAPER_DATA__ = __PAPER_DATA_JSON__;
const D = window.__PAPER_DATA__ || { state: { sleeves: { crypto: {}, us: {}, hk: {} } }, equity_history: [], trades: [], sim46: { available: false }, market_intel: {} };
const S = D.state || { sleeves: { crypto: {}, us: {}, hk: {} } };
const SIM = D.sim46 || { available: false };
const INTEL = D.market_intel || { available: false, lives: [], macro_events: [], us_core_spotlight: [], earnings: [] };

const MUSE_COMPARE_KEY = 'paper6_muse_compare_v1';
const MANUAL_KEY = 'paper6_stage1_manual_ledger_v1';

// v4.0 Showcase interactive state
const DRAWER_REGISTRY = {};
let currentDrawerKey = null;
let currentRadarMarket = 'all';
let showAnomalies = false;
let currentReviewFilter = 'all';
let currentAlignFilter = 'all';
let alignViewMode = 'table'; // 'table' | 'dual'
let alignSortCol = 'signal_epoch';
let alignSortDir = 'desc';
let tradeSortCol = 'closed';
let tradeSortDir = 'desc';
let currentBdBook = '15m';
let showLegacyV36Trades = false;
let expandedAlignIds = {};
let showTrack1Rules = true;
let currentEqSeries = 'total';
let eqTimeframe = 'all'; // 'all' | '7d' | '72h' | '24h'
let eqZoomRange = null; // { start, end }
let dualEqZoomRange = null;
let lastCalcPlan = null;
let sandboxSeed = 42;
let replayState = {
  item: null,
  bars: [],
  idx: 0,
  playing: false,
  speed: 1,
  timer: null,
  source: 'offline',
  keyMarkers: [],
};
let liveTickerId = null;
let eqDragState = null;

// TradingView terminal state
let tvBootstrapped = false;
let tvScriptLoaded = false;
let tvCurrentSym = 'BINANCE:BTCUSDT';
let tvCurrentRawSym = 'BTCUSDT';
let tvCurrentInterval = 'D';
let currentWlCat = 'active';

// WallstreetCN intel state
let liveNewsItems = (INTEL.lives || []).slice();
let currentNewsFilter = 'all';
let macroHighOnly = true;
let macroFutureOnly = true;
let macroCountry = 'US';
let tvCalMounted = false;
let currentEarnFilter = 'all';

const US_EQUITY_BASES = new Set([
  'NVDA','AAPL','MSFT','TSLA','META','AMZN','GOOGL','AMD','PLTR','COIN','QQQ','SPY',
  'AVGO','NFLX','ORCL','CRM','UBER','TSM','ARM','MSTR','HOOD','MU','CRWD','SHOP',
  'IWM','INTC','BABA','PDD','JPM'
]);

function fmtUtcToCst(utcStr, shortMode) {
  const s = String(utcStr || '').trim();
  if (!s) return '-';
  if (s.includes('CST')) return s;
  const ep = parseUtcStrEpoch(s);
  if (!ep) return s;
  const d = new Date((ep + 8 * 3600) * 1000);
  const pad = n => String(n).padStart(2, '0');
  const yr = d.getUTCFullYear();
  const mo = pad(d.getUTCMonth() + 1);
  const da = pad(d.getUTCDate());
  const hh = pad(d.getUTCHours());
  const mm = pad(d.getUTCMinutes());
  return shortMode ? `${mo}-${da} ${hh}:${mm} CST` : `${yr}-${mo}-${da} ${hh}:${mm} CST`;
}

function esc(str) {
  return String(str == null ? '' : str)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}

function fmtMoney(v) {
  const n = Number(v) || 0;
  const sign = n > 0 ? '+' : (n < 0 ? '-' : '');
  return sign + '$' + Math.abs(n).toFixed(2);
}

function fmtPx(v) {
  if (v == null || v === '' || isNaN(Number(v))) return '-';
  const n = Number(v);
  if (n >= 1000) return n.toFixed(2);
  if (n >= 10) return n.toFixed(3);
  if (n >= 1) return n.toFixed(4);
  return n.toFixed(5);
}

function downloadFile(filename, content, mime) {
  const blob = new Blob([content], { type: mime });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = filename;
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 1500);
}

function parseUtcStrEpoch(str) {
  const m = String(str || '').match(/(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})(?::(\d{2}))?/);
  if (!m) return 0;
  return Date.UTC(+m[1], +m[2] - 1, +m[3], +m[4], +m[5], +(m[6] || 0)) / 1000;
}

function getTrack1AgeMin() {
  const ep = S.last_updated_epoch || parseUtcStrEpoch(S.last_updated);
  if (!ep) return null;
  return Math.max(0, Math.round((Date.now() / 1000 - ep) / 60));
}

function getTrack2AgeMin() {
  if (!SIM.available || !SIM.state) return null;
  const ep = SIM.state.last_updated_epoch || (parseUtcStrEpoch(String(SIM.state.last_updated || '').replace(' CST', '')) - 8 * 3600);
  if (!ep) return null;
  return Math.max(0, Math.round((Date.now() / 1000 - ep) / 60));
}

// P0 #2: Free, verified TradingView symbols (no perpetual suffix or restricted index codes)
function toTvSymbol(raw) {
  const s = String(raw || '').trim().toUpperCase();
  if (!s) return 'BINANCE:BTCUSDT';
  if (s.includes(':')) return s;
  if (s === 'XAUUSDT' || s === 'XAUUSD') return 'OANDA:XAUUSD';
  if (s === 'XAGUSDT' || s === 'XAGUSD') return 'OANDA:XAGUSD';
  if (s === 'DXY' || s === 'UUP') return 'AMEX:UUP';
  if (s === 'US10Y' || s === 'TLT') return 'NASDAQ:TLT';
  if (s === 'SPX' || s === 'SPY') return 'AMEX:SPY';
  if (s === 'NDX' || s === 'QQQ') return 'NASDAQ:QQQ';
  if (s === 'HSI' || s === 'EWH') return 'AMEX:EWH';
  if (s.endsWith('USDT')) return `BINANCE:${s}`;
  if (s.endsWith('.HK')) {
    const code = parseInt(s.replace('.HK', ''), 10);
    return `HKEX:${isNaN(code) ? s.replace('.HK', '') : code}`;
  }
  const amex = new Set(['SPY', 'IWM', 'GLD', 'SLV', 'UUP', 'EWH']);
  const nasdaqFixed = new Set(['TLT']);
  const nyse = new Set(['ORCL', 'CRM', 'UBER', 'TSM', 'SHOP', 'JPM', 'GS', 'WFC', 'BAC', 'C', 'MS', 'BLK', 'UNH', 'JNJ', 'PG', 'LLY', 'BABA', 'WMT', 'V', 'MA', 'XOM', 'CVX', 'IBM', 'GE', 'CAT']);
  if (nasdaqFixed.has(s)) return `NASDAQ:${s}`;
  if (amex.has(s)) return `AMEX:${s}`;
  if (nyse.has(s)) return `NYSE:${s}`;
  return `NASDAQ:${s}`;
}

function switchTab(id, btn) {
  ['track1','track2','tv','intel','radar','reviews','copilot','health'].forEach(t => {
    document.getElementById('tab-' + t).classList.add('hidden');
  });
  document.getElementById('tab-' + id).classList.remove('hidden');
  document.querySelectorAll('.tab').forEach(b => b.classList.remove('active'));
  if (btn) btn.classList.add('active');
  else {
    const b = document.getElementById('tabBtn-' + id);
    if (b) b.classList.add('active');
  }
  if (id === 'tv') bootstrapTradingView();
}

function openChart(rawSym) {
  tvCurrentRawSym = String(rawSym || 'BTCUSDT').trim().toUpperCase();
  tvCurrentSym = toTvSymbol(tvCurrentRawSym);
  switchTab('tv');
  if (tvBootstrapped) {
    mountTvChart(tvCurrentSym, tvCurrentInterval);
    renderTvStrategyCtx(tvCurrentRawSym);
    renderTvStrategyPanel(tvCurrentRawSym);
    renderWatchlist();
  }
}

// =============================================================================
// HEADER, FRESHNESS & P3 #20 TOP ALERT BANNER
// =============================================================================
function delayBadgeHtml(ageMin, label) {
  if (ageMin == null) return `<span class="badge b-gray">${esc(label || '时间未知')}</span>`;
  if (ageMin > 30) return `<span class="badge b-red">🔴 延迟 ${ageMin}m</span>`;
  if (ageMin > 15) return `<span class="badge b-amber">🟡 延迟 ${ageMin}m</span>`;
  return `<span class="badge b-gray">${ageMin}m前</span>`;
}

// v4.0 Core Interactive Helpers: Toast, Copy, signal_id Chip, Error Boundary, Countdowns
function showToast(msg, ms) {
  const stack = document.getElementById('toastStack');
  if (!stack) return;
  const el = document.createElement('div');
  el.className = 'toast-item';
  el.textContent = msg;
  stack.appendChild(el);
  setTimeout(() => { if (el.parentNode) el.parentNode.removeChild(el); }, ms || 2200);
}

function copyText(text, label) {
  const val = String(text || '');
  if (!val) return;
  const done = () => showToast(`✅ 已复制${label ? ' ' + label : ''}`);
  if (typeof navigator !== 'undefined' && navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(val).then(done).catch(() => fallbackCopy(val, done));
  } else {
    fallbackCopy(val, done);
  }
}

function fallbackCopy(val, cb) {
  try {
    const ta = document.createElement('textarea');
    ta.value = val;
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    document.body.appendChild(ta);
    ta.select();
    if (document.execCommand) document.execCommand('copy');
    document.body.removeChild(ta);
  } catch (e) {}
  if (cb) cb();
}

function formatReadableSigId(sid) {
  const s = String(sid || '').trim();
  if (!s) return '-';
  const m = s.match(/(\d{4})(\d{2})(\d{2})[_-](\d{2})(\d{2})[_-]([A-Za-z0-9]+)/);
  if (m) return `${m[2]}-${m[3]} ${m[4]}:${m[5]} · ${m[6]}`;
  if (s.length <= 22) return s;
  return `${s.slice(0, 8)}…${s.slice(-10)}`;
}

function renderSigIdChip(sid, fullMode) {
  const s = String(sid || '').trim();
  if (!s) return '<span class="meta">-</span>';
  const label = fullMode ? s : formatReadableSigId(s);
  const escFull = esc(s).replace(/'/g, '&#39;');
  return `<span class="sig-chip ${fullMode ? 'sig-chip-full' : ''}" title="点击复制完整 signal_id: ${esc(s)}" onclick="copySignalId('${escFull}', event)"><span>${esc(label)}</span><span>📋</span></span>`;
}

function copySignalId(sid, ev) {
  if (ev && ev.stopPropagation) ev.stopPropagation();
  copyText(sid, '完整 signal_id');
}

function registerDrawerItem(key, obj) {
  DRAWER_REGISTRY[key] = obj;
  return key;
}

function safeRender(hostId, fn, label) {
  try {
    fn();
  } catch (err) {
    const msg = (err && err.message) ? err.message : String(err);
    console.error(`[v4.0 safeRender:${label || hostId}]`, err);
    const host = document.getElementById(hostId);
    if (host) {
      host.innerHTML = `<div class="err-boundary">
        <div style="font-weight:700;margin-bottom:6px;">⚠️ ${esc(label || hostId)} 渲染异常（已隔离，不影响其他页签）</div>
        <div class="mono" style="font-size:12px;margin-bottom:10px;opacity:.9;">${esc(msg)}</div>
        <button class="btn btn-sm btn-primary" onclick="retrySafeRender('${esc(hostId)}')">🔄 重试渲染</button>
      </div>`;
    }
  }
}

const RENDER_RETRY_MAP = {};
function retrySafeRender(hostId) {
  const entry = RENDER_RETRY_MAP[hostId];
  if (entry) safeRender(hostId, entry.fn, entry.label);
}

function getNextUpdateInfo(nowSec) {
  const d = new Date(nowSec * 1000);
  const pad = n => String(n).padStart(2, '0');
  // Track 1: hourly at :05
  const next1 = new Date(d.getTime());
  if (next1.getUTCMinutes() >= 5) next1.setUTCHours(next1.getUTCHours() + 1);
  next1.setUTCMinutes(5, 0, 0);
  const rem1 = Math.max(0, Math.floor((next1.getTime() - d.getTime()) / 1000));
  const cst1 = new Date(next1.getTime() + 8 * 3600 * 1000);

  // Track 2: every 15m (:00, :15, :30, :45)
  const next2 = new Date(d.getTime());
  const nextQ = Math.floor(next2.getUTCMinutes() / 15) * 15 + 15;
  next2.setUTCMinutes(nextQ, 0, 0);
  const rem2 = Math.max(0, Math.floor((next2.getTime() - d.getTime()) / 1000));
  const cst2 = new Date(next2.getTime() + 8 * 3600 * 1000);

  const fmtMMSS = s => `${pad(Math.floor(s / 60))}:${pad(s % 60)}`;
  return {
    t1Label: `${pad(cst1.getUTCHours())}:${pad(cst1.getUTCMinutes())} CST`,
    t1Cd: fmtMMSS(rem1),
    t1Rem: rem1,
    t2Label: `${pad(cst2.getUTCHours())}:${pad(cst2.getUTCMinutes())} CST`,
    t2Cd: fmtMMSS(rem2),
    t2Rem: rem2,
  };
}

function tickLiveCountdowns() {
  const nowSec = Math.floor(Date.now() / 1000);
  const info = getNextUpdateInfo(nowSec);
  const pad = n => String(n).padStart(2, '0');

  const t1El = document.getElementById('t1NextCd');
  if (t1El) t1El.textContent = `1号路下次预计 ${info.t1Label} · 倒计时 ${info.t1Cd}`;
  const t2El = document.getElementById('t2NextCd');
  if (t2El) t2El.textContent = `2号路下次预计 ${info.t2Label} · 倒计时 ${info.t2Cd}`;
  const hc1 = document.getElementById('heroT1Countdown');
  if (hc1) hc1.textContent = `1号路 ${info.t1Label} (${info.t1Cd})`;
  const hc2 = document.getElementById('heroT2Countdown');
  if (hc2) hc2.textContent = `2号路 ${info.t2Label} (${info.t2Cd})`;

  // Real-time pending order wall-clock expiry check
  let liveActive = 0, liveExpired = 0;
  const nodes = document.querySelectorAll('[data-expires-epoch]');
  nodes.forEach(card => {
    const expEp = Number(card.getAttribute('data-expires-epoch') || 0);
    const totalSec = Math.max(60, Number(card.getAttribute('data-window-sec') || 1800));
    const rem = expEp - nowSec;
    const badge = card.querySelector('.js-pend-badge');
    const bar = card.querySelector('.js-pend-bar');
    const txt = card.querySelector('.js-pend-txt');
    if (rem <= 0) {
      liveExpired++;
      card.classList.add('is-expired');
      card.classList.remove('is-urgent');
      if (badge) { badge.className = 'badge b-red js-pend-badge'; badge.textContent = '🔴 已过期（待云端核销）'; }
      if (bar) { bar.style.width = '100%'; bar.style.background = '#ef4444'; }
      if (txt) {
        const overM = Math.max(1, Math.round(Math.abs(rem) / 60));
        txt.textContent = `已超过 30m 有效期 ${overM} 分钟，待下轮云端核销`;
        txt.className = 'meta neg js-pend-txt';
      }
    } else {
      liveActive++;
      card.classList.remove('is-expired');
      const pct = Math.min(100, Math.max(2, (rem / totalSec) * 100));
      const mm = Math.floor(rem / 60), ss = rem % 60;
      const urgent = rem <= 300;
      card.classList.toggle('is-urgent', urgent);
      if (badge) { badge.className = `badge ${urgent ? 'b-red' : 'b-amber'} js-pend-badge`; badge.textContent = `⏱ 剩 ${pad(mm)}:${pad(ss)}`; }
      if (bar) { bar.style.width = `${pct.toFixed(1)}%`; bar.style.background = urgent ? '#ef4444' : (rem <= 600 ? '#f59e0b' : '#10b981'); }
      if (txt) { txt.textContent = `实时倒计时剩余 ${mm}m ${ss}s（有效期内）`; txt.className = 'meta js-pend-txt'; }
    }
  });
  const pendHeader = document.getElementById('pendHeaderTitle');
  if (pendHeader && nodes.length > 0) {
    if (liveExpired > 0 && liveActive === 0) {
      pendHeader.textContent = `⏳ #6 挂单状态：当前 0 笔有效（${liveExpired} 笔已超 30m 有效期，待下轮云端核销）`;
    } else if (liveExpired > 0) {
      pendHeader.textContent = `⏳ #6 挂单状态：有效 ${liveActive} 笔 · 已过期待核销 ${liveExpired} 笔`;
    } else {
      pendHeader.textContent = `⏳ #6 当前有效反向限价挂单（共 ${liveActive} 笔 · 实时校验均未过期）`;
    }
  }
}

function collectAllOpenPositions() {
  const list = [];
  ['crypto', 'us', 'hk'].forEach(k => {
    const sl = (S.sleeves && S.sleeves[k]) || {};
    const eq = Number(sl.cash_equity || 1400);
    Object.values(sl.positions || {}).forEach(p => {
      const dist = p.side === 'LONG'
        ? (p.last_price > 0 ? (p.last_price - p.stop_price) / p.last_price * 100 : 0)
        : (p.last_price > 0 ? (p.stop_price - p.last_price) / p.last_price * 100 : 0);
      const locked = (p.side === 'LONG' && p.stop_price > p.entry_price)
        || (p.side === 'SHORT' && p.stop_price < p.entry_price);
      const remRisk = computePosRemainingRisk(p);
      const dKey = registerDrawerItem(`t1pos_${k}_${p.symbol}`, {
        kind: 't1_pos', trackLabel: `1号路·${k.toUpperCase()}`, badgeCls: 'b-blue',
        symbol: p.symbol, side: p.side, status: locked ? '已保本锁利' : '在途持仓',
        entry: Number(p.entry_price || 0), last: Number(p.last_price || 0),
        sl: Number(p.stop_price || 0), tp: null, notional: Number(p.notional || 0),
        risk: Number(p.planned_risk || 0), remRisk, distSl: dist, locked,
        feeIn: Number(p.fee_in || 0), fundingFee: Number(p.funding_fee || 0),
        netPnl: Number(p.unrealized_pnl || 0),
        openedAt: fmtUtcToCst(p.opened_at || '', false),
        ctx: { market: k.toUpperCase(), regime: (sl.regime_info || {}).regime || '-', leader: (sl.regime_info || {}).leader || '-', atr: p.atr_pct || p.entry_atr_pct || '-' },
        raw: p,
      });
      list.push({
        drawerKey: dKey, track: `1号路·${k.toUpperCase()}`, badgeCls: 'b-blue',
        symbol: p.symbol, side: p.side, distSl: dist, locked,
        riskUsd: Number(p.planned_risk || 0), remRisk,
        riskPct: eq > 0 ? (Number(p.planned_risk || 0) / eq * 100) : 0,
        upnl: Number(p.unrealized_pnl || 0),
      });
    });
  });

  if (SIM.available && SIM.state) {
    [['sim6_15m', '2号路·15m主', 'b-amber'], ['sim6_1m', '2号路·1m审', 'b-green'], ['sim4', '2号路·#4信号源', 'b-purple']].forEach(([bk, lbl, cls]) => {
      const book = SIM.state[bk] || {};
      Object.values(book.positions || {}).forEach(p => {
        const mult = p.side === 'LONG' ? 1 : -1;
        const upnl = p.entry > 0 ? p.notional * mult * (p.last_price - p.entry) / p.entry : 0;
        const dist = p.side === 'LONG'
          ? (p.last_price > 0 ? (p.last_price - p.sl) / p.last_price * 100 : 0)
          : (p.last_price > 0 ? (p.sl - p.last_price) / p.last_price * 100 : 0);
        const riskUsd = Number(p.risk || (p.notional ? p.notional * 0.02 : 5));
        const dKey = registerDrawerItem(`t2pos_${bk}_${p.symbol}_${p.signal_id || ''}`, {
          kind: 't2_pos', trackLabel: lbl, badgeCls: cls,
          signalId: p.signal_id || '', symbol: p.symbol, side: p.side, status: '在途持仓',
          signalPrice: Number(p.signal_entry || 0), limitPrice: Number(p.limit || p.entry || 0),
          entry: Number(p.entry || 0), last: Number(p.last_price || 0),
          tp: Number(p.tp || 0), sl: Number(p.sl || 0), notional: Number(p.notional || 0),
          risk: riskUsd, remRisk: riskUsd, distSl: dist, locked: false,
          feeIn: Number(p.fee_in || 0), netPnl: upnl,
          openedAt: p.opened_at || '-', priceUpdatedAt: p.price_updated_at || '-',
          ctx: { tier: p.tier || 'mid', mode: p.mode || 'normal', fillModel: bk === 'sim6_1m' ? 'strict_1m' : (bk === 'sim6_15m' ? '15m_touch' : 'signal_src') },
          raw: p,
        });
        list.push({
          drawerKey: dKey, track: lbl, badgeCls: cls,
          symbol: p.symbol, side: p.side, distSl: dist, locked: false,
          riskUsd, remRisk: riskUsd,
          riskPct: 1400 > 0 ? (riskUsd / 1400 * 100) : 0,
          upnl,
        });
      });
    });
  }
  return list;
}

function renderHeroCockpit() {
  const el = document.getElementById('heroCockpit');
  if (!el) return;
  const t1sum = (D.track1_summary && D.track1_summary.sleeves) || {};
  const tot = t1sum.total || {};
  const gTot = tot.total_equity != null ? tot.total_equity : 4200;
  const gPnl = tot.total_pnl != null ? tot.total_pnl : 0;
  const gRet = tot.total_ret_pct != null ? tot.total_ret_pct : 0;
  const gReal = tot.realized_pnl != null ? tot.realized_pnl : 0;
  const gUpnl = tot.unrealized_pnl != null ? tot.unrealized_pnl : 0;
  const t1Dd = (D.track1_summary && D.track1_summary.max_dd_by_series && D.track1_summary.max_dd_by_series.total) || {};
  const candTot = ((t1sum.crypto && t1sum.crypto.total_equity) || 1400) + ((t1sum.us && t1sum.us.total_equity) || 1400);
  const candRet = (candTot / 2800 - 1) * 100;

  const m15 = (SIM.available && SIM.metrics_15m) || null;
  const m1 = (SIM.available && SIM.metrics_1m) || null;
  const allPos = collectAllOpenPositions();
  const dangerCount = allPos.filter(p => !p.locked && p.distSl < 3.0).length;
  const totalRemRisk = allPos.filter(p => p.track.startsWith('1号路')).reduce((a, b) => a + b.remRisk, 0);
  const t1RemRiskPct = gTot > 0 ? (totalRemRisk / gTot * 100) : 0;
  const t2Prog = m15 ? Math.min(100, Number(m15.closed_progress_pct || 0)) : 0;

  el.innerHTML = `
    <div class="hc-card">
      <div class="hc-label"><span>💼 1号路总权益</span><span class="badge b-blue">三池隔离</span></div>
      <div class="hc-val">$${gTot.toFixed(2)}</div>
      <div class="hc-sub"><span class="${gPnl >= 0 ? 'pos' : 'neg'}"><b>${fmtMoney(gPnl)}</b> (${gRet >= 0 ? '+' : ''}${gRet.toFixed(2)}%)</span> · 币+美 ${candRet >= 0 ? '+' : ''}${candRet.toFixed(2)}%</div>
    </div>
    <div class="hc-card">
      <div class="hc-label"><span>⚡ 2号路双账本净值</span><span class="badge b-amber">v3.7</span></div>
      <div class="hc-val">${m15 ? `$${m15.mtm_eq.toFixed(2)}` : '待启用'}</div>
      <div class="hc-sub">15m主 <b class="${m15 && m15.net_pnl >= 0 ? 'pos' : 'neg'}">${m15 ? fmtMoney(m15.net_pnl) : '-'}</b> ｜ 1m审 <b class="${m1 ? 'mono' : ''}">${m1 ? `$${m1.mtm_eq.toFixed(2)}` : '-'}</b></div>
    </div>
    <div class="hc-card">
      <div class="hc-label"><span>📊 浮盈 / 已实现 (分轨)</span><span class="badge b-gray">绝不混算</span></div>
      <div class="hc-val" style="font-size:16px;">1路: <span class="${gUpnl >= 0 ? 'pos' : 'neg'}">${fmtMoney(gUpnl)}</span> 浮</div>
      <div class="hc-sub">1路已实现 <b>${fmtMoney(gReal)}</b> ｜ 2路15m浮盈 <b>${m15 ? fmtMoney(m15.open_upnl) : '$0.00'}</b></div>
    </div>
    <div class="hc-card">
      <div class="hc-label"><span>📉 最大回撤监控</span><span class="badge b-gray">峰谷回撤</span></div>
      <div class="hc-val ${Number(t1Dd.dd_pct || 0) < -3 ? 'neg' : ''}">${Number(t1Dd.dd_pct || 0).toFixed(2)}%</div>
      <div class="hc-sub">1路 ${fmtMoney(t1Dd.dd_usd || 0)} ｜ 2路15m ${m15 ? `${m15.max_drawdown_pct.toFixed(2)}%` : '-'}</div>
    </div>
    <div class="hc-card ${dangerCount > 0 ? 'hc-danger' : ''}">
      <div class="hc-label"><span>🛡️ 当前风险 & 危险仓</span>${dangerCount > 0 ? `<span class="badge b-red">⚠️ ${dangerCount} 危险</span>` : '<span class="badge b-green">安全</span>'}</div>
      <div class="hc-val">${t1RemRiskPct.toFixed(2)}%</div>
      <div class="hc-sub">1路剩险 $${totalRemRisk.toFixed(1)} · 全站共 <b>${allPos.length}</b> 仓在途</div>
    </div>
    <div class="hc-card">
      <div class="hc-label"><span>🎯 v3.7 样本 & 倒计时</span><span class="badge b-purple">${m15 ? `${m15.closed_sample}/${m15.target_trades}` : '0/100'}</span></div>
      <div class="hc-sub" style="margin-top:0;"><span id="heroT2Countdown" class="mono">2号路 计算中...</span></div>
      <div class="hc-sub"><span id="heroT1Countdown" class="mono">1号路 计算中...</span></div>
      <div class="hc-mini-bar"><div class="hc-mini-fill" style="width:${Math.max(2, t2Prog)}%;background:linear-gradient(90deg,#f59e0b,#10b981);"></div></div>
    </div>
  `;
  tickLiveCountdowns();
}

function renderRiskHeatmap() {
  const host = document.getElementById('riskHeatmapCard');
  if (!host) return;
  const allPos = collectAllOpenPositions();
  if (!allPos.length) {
    host.innerHTML = `<div class="card">
      <div class="section-h"><span>🔥 全局在途风险热力总览</span><span class="badge b-gray">0 仓在途</span></div>
      <div class="empty-state"><div class="es-icon">🛡️</div><div class="es-title">暂无在途持仓</div><div class="es-sub">1号路与2号路当前均无持仓暴露，新开仓后将自动展示风险占比、距止损热力条与多空集中度。</div></div>
    </div>`;
    return;
  }
  const nLong = allPos.filter(p => p.side === 'LONG').length;
  const nShort = allPos.length - nLong;
  const longPct = Math.round(nLong / allPos.length * 100);
  const shortPct = 100 - longPct;
  const dangerCnt = allPos.filter(p => !p.locked && p.distSl < 3.0).length;
  const sorted = allPos.slice().sort((a, b) => (a.locked ? 999 : a.distSl) - (b.locked ? 999 : b.distSl));

  const rowsHtml = sorted.map(p => {
    const danger = !p.locked && p.distSl < 3.0;
    const warn = !p.locked && p.distSl >= 3.0 && p.distSl < 6.0;
    const barColor = p.locked ? '#10b981' : (danger ? '#ef4444' : (warn ? '#f59e0b' : '#3b82f6'));
    const barW = p.locked ? 100 : Math.min(100, Math.max(8, (1 - Math.min(12, Math.max(0, p.distSl)) / 12) * 100));
    const statusTxt = p.locked ? '🔒 已锁利' : (danger ? '🔴 危险 <3%' : (warn ? '🟡 警戒' : '🟢 安全'));
    return `<div class="heat-row ${danger ? 'is-danger' : ''}" onclick="openDetailDrawer('${esc(p.drawerKey)}')" title="点击打开详情抽屉">
      <div style="display:flex;align-items:center;gap:6px;min-width:0;">
        <b class="mono">${esc(p.symbol)}</b>
        <span class="badge ${p.badgeCls}" style="font-size:10px;">${esc(p.track)}</span>
      </div>
      <div>
        <span class="badge ${p.side === 'LONG' ? 'b-green' : 'b-red'}">${p.side}</span>
        <span class="mono meta"> ${p.riskPct.toFixed(2)}%</span>
      </div>
      <div>
        <div style="display:flex;justify-content:space-between;font-size:11px;margin-bottom:3px;">
          <span>距止损 <b class="mono ${danger ? 'neg' : (warn ? 'warn' : 'pos')}">${p.distSl.toFixed(1)}%</b></span>
          <span>${statusTxt}</span>
        </div>
        <div class="heat-bar-track"><div class="heat-bar-fill" style="width:${barW.toFixed(0)}%;background:${barColor};"></div></div>
      </div>
      <div style="text-align:right;">
        <div class="mono ${p.upnl >= 0 ? 'pos' : 'neg'}"><b>${fmtMoney(p.upnl)}</b></div>
        <div class="meta mono">风险 $${p.remRisk.toFixed(1)}</div>
      </div>
    </div>`;
  }).join('');

  host.innerHTML = `<div class="card">
    <div class="section-h">
      <span>🔥 全局在途风险热力总览（按距止损紧迫度排序 · 点击打开详情抽屉）</span>
      <div class="filter-row">
        <span class="badge b-green">LONG ${nLong} (${longPct}%)</span>
        <span class="badge b-red">SHORT ${nShort} (${shortPct}%)</span>
        ${dangerCnt > 0 ? `<span class="badge b-red">🚨 ${dangerCnt} 危险仓位标红</span>` : '<span class="badge b-green">无紧止损危险仓</span>'}
      </div>
    </div>
    <div class="dir-split-bar" title="方向集中度：LONG ${longPct}% / SHORT ${shortPct}%">
      <div style="width:${longPct}%;background:#10b981;"></div>
      <div style="width:${shortPct}%;background:#ef4444;"></div>
    </div>
    <div class="heat-list">${rowsHtml}</div>
  </div>`;
}

// Topbar Quick Search
function buildQuickSearchIndex() {
  const map = new Map();
  const add = (sym, tag, actionType, key) => {
    const s = String(sym || '').trim().toUpperCase();
    if (!s) return;
    if (!map.has(s)) map.set(s, { sym: s, tags: new Set(), drawerKey: null });
    const entry = map.get(s);
    entry.tags.add(tag);
    if (actionType === 'drawer' && key && !entry.drawerKey) entry.drawerKey = key;
  };
  Object.entries(DRAWER_REGISTRY).forEach(([k, obj]) => {
    if (obj && obj.symbol) add(obj.symbol, obj.status || obj.trackLabel, 'drawer', k);
  });
  ['crypto', 'us', 'hk'].forEach(m => {
    ((S.sleeves && S.sleeves[m] && S.sleeves[m].scan) || []).forEach(r => add(r.symbol, `${m.toUpperCase()}雷达`, 'chart', null));
  });
  ((SIM.pool_snapshot) || []).forEach(s => add(s, '40币池', 'chart', null));
  return Array.from(map.values());
}

function onQuickSearchInput() {
  const inp = document.getElementById('quickSearchInput');
  const drop = document.getElementById('quickSearchDrop');
  if (!inp || !drop) return;
  const q = inp.value.trim().toUpperCase();
  if (!q) { drop.classList.add('hidden'); return; }
  const hits = buildQuickSearchIndex().filter(it => it.sym.includes(q)).slice(0, 8);
  if (!hits.length) {
    drop.innerHTML = `<div class="qs-item" style="color:var(--muted);cursor:default;">未找到 “${esc(q)}”</div>`;
  } else {
    drop.innerHTML = hits.map(it => {
      const tagsTxt = Array.from(it.tags).slice(0, 2).join(' · ');
      const act = it.drawerKey ? `jumpToQuickSearchItem('${esc(it.sym)}','${esc(it.drawerKey)}')` : `jumpToQuickSearchItem('${esc(it.sym)}','')`;
      return `<div class="qs-item" onclick="${act}">
        <span class="mono"><b>${esc(it.sym)}</b></span>
        <span class="meta">${esc(tagsTxt)} · ${it.drawerKey ? '看详情' : '看K线'}</span>
      </div>`;
    }).join('');
  }
  drop.classList.remove('hidden');
}

function jumpToQuickSearchItem(sym, drawerKey) {
  const drop = document.getElementById('quickSearchDrop');
  if (drop) drop.classList.add('hidden');
  if (drawerKey && DRAWER_REGISTRY[drawerKey]) {
    openDetailDrawer(drawerKey);
  } else {
    openChart(sym);
  }
}

function renderHeaderAndAlerts() {
  const t1Age = getTrack1AgeMin();
  const t2Age = getTrack2AgeMin();
  const t1Ep = S.last_updated_epoch || parseUtcStrEpoch(S.last_updated);
  const t2Ep = (SIM.available && SIM.state) ? (SIM.state.last_updated_epoch || (parseUtcStrEpoch(String(SIM.state.last_updated || '').replace(' CST', '')) - 8 * 3600)) : 0;
  const crossGapMin = (t1Ep && t2Ep) ? Math.abs(Math.round((t1Ep - t2Ep) / 60)) : null;

  const genTxt = D.generated_at_cst ? ` ｜ 页面生成 ${D.generated_at_cst}` : '';
  const gapTxt = crossGapMin != null ? ` ｜ 两路时差 ${crossGapMin}m` : '';
  const simInfo = SIM.available && SIM.state
    ? ` ｜ 2号路 ${esc(SIM.ledger_version || 'v3.7')} #${SIM.state.cycles} 数据 ${SIM.state.last_updated} (${t2Age != null ? t2Age + 'm前' : '-'})`
    : '';
  document.getElementById('metaLine').textContent =
    `1号路 #${S.cycles} 数据 ${fmtUtcToCst(S.last_updated, false)} (${t1Age != null ? t1Age + 'm前' : '-'})${simInfo}${gapTxt}${genTxt}`;

  const alerts = [];
  ['crypto','us','hk'].forEach(k => {
    if (S.sleeves[k] && S.sleeves[k].halted_today) {
      alerts.push({ cls: 'alert-red', text: `🚨 1号路 ${k.toUpperCase()} 触发日亏 -3% 熔断，今日已暂停新开仓。` });
    }
  });
  if (SIM.available && SIM.state) {
    if (SIM.state.sim4 && SIM.state.sim4.halted_day) {
      alerts.push({ cls: 'alert-red', text: '🚨 2号路 #4 信号源触发日亏 -3% 熔断：#4 已暂停自身开仓，继续以 signal_only_熔断 模式扫描并向 #6 推送反向限价单。' });
    }
    if (SIM.metrics_1m && SIM.metrics_1m.lookahead_violations > 0) {
      alerts.push({ cls: 'alert-red', text: `🚨 审计告警：v3.7-audit-1m 检测到 ${SIM.metrics_1m.lookahead_violations} 笔时间顺序异常，请立即核查。` });
    }
    if ((SIM.metrics_15m && SIM.metrics_15m.stale_pending_count > 0) || (SIM.metrics_1m && SIM.metrics_1m.stale_pending_count > 0)) {
      alerts.push({ cls: 'alert-red', text: `🚨 过期挂单告警：检测到 ${(SIM.metrics_15m.stale_pending_count || 0) + (SIM.metrics_1m.stale_pending_count || 0)} 笔挂单 expires_at ≤ 数据快照时间，请检查过期执行逻辑。` });
    }
    if (t2Age != null && t2Age > 30) {
      alerts.push({ cls: 'alert-red', text: `🔴 2号路数据延迟告警：快照距今 ${t2Age} 分钟（>30m 红色阈值），请检查 GitHub Actions。` });
    } else if (t2Age != null && t2Age > 15) {
      alerts.push({ cls: 'alert-amber', text: `🟡 2号路数据延迟提示：快照距今 ${t2Age} 分钟（>15m 黄色阈值），非实时报价。` });
    }
    const lastEvs = (SIM.state.recent_events || []).slice(-4);
    const lastTs = String(SIM.state.last_updated || '').slice(0, 16);
    const freshAction = lastEvs.find(e => (e.includes('成交') || e.includes('平仓')) && e.includes(lastTs));
    if (freshAction) {
      alerts.push({ cls: 'alert-blue', text: `⚡ 本轮新动作：${freshAction}` });
    }
  }
  if (t1Age != null && t1Age > 30) {
    alerts.push({ cls: 'alert-red', text: `🔴 1号路数据延迟提示：日线工作流快照距今 ${t1Age} 分钟（每小时 :05 UTC 更新，当前已超 30m 红色阈值）。` });
  } else if (t1Age != null && t1Age > 15) {
    alerts.push({ cls: 'alert-amber', text: `🟡 1号路数据延迟提示：快照距今 ${t1Age} 分钟（>15m 黄色阈值）。` });
  }
  if (crossGapMin != null && crossGapMin >= 10) {
    alerts.push({ cls: 'alert-amber', text: `ℹ️ 横向时点提示：1号路与2号路数据快照相差 ${crossGapMin} 分钟，对比时请勿视作同一时刻价格。` });
  }

  const stack = document.getElementById('topAlertBanner');
  if (alerts.length) {
    stack.classList.remove('hidden');
    stack.innerHTML = alerts.map(a => `<div class="alert-bar ${a.cls}"><span>${esc(a.text)}</span></div>`).join('');
  } else {
    stack.classList.add('hidden');
    stack.innerHTML = '';
  }
}

function toggleTrack1Rules() {
  showTrack1Rules = !showTrack1Rules;
  const el = document.getElementById('track1RulesBody');
  const btn = document.getElementById('track1RulesBtn');
  if (el) el.classList.toggle('hidden', !showTrack1Rules);
  if (btn) btn.textContent = showTrack1Rules ? '收起策略规则' : '展开策略规则';
}

function computePosRemainingRisk(p) {
  const entry = Number(p.entry_price || 0);
  const stop = Number(p.stop_price || 0);
  const qty = Number(p.qty || 0);
  if (qty <= 0 || entry <= 0 || stop <= 0) return 0;
  return p.side === 'LONG' ? Math.max(0, (entry - stop) * qty) : Math.max(0, (stop - entry) * qty);
}

function renderTrack1() {
  const t1Age = getTrack1AgeMin();
  const staleBadge = delayBadgeHtml(t1Age, fmtUtcToCst(S.last_updated, true));
  const t1sum = (D.track1_summary && D.track1_summary.sleeves) || {};
  const totSum = t1sum.total || {};

  const defs = [
    ['crypto', '🟡 币安加密 (5x多空)', '实盘候选'],
    ['us', '🔵 美股 (1x做多)', '实盘候选'],
    ['hk', '🟣 港股 (1x对照)', '观察对照'],
  ];
  let totalPos = 0, anyFullSleeve = false, anyRiskBreach = false;
  let cardsHtml = '';

  defs.forEach(([k, name, role]) => {
    const sl = S.sleeves[k];
    const sm = t1sum[k] || {};
    const posList = Object.values(sl.positions || {});
    const tot = sm.total_equity != null ? sm.total_equity : (sl.cash_equity + posList.reduce((a, p) => a + (p.unrealized_pnl || 0), 0));
    const init = sm.initial_equity != null ? sm.initial_equity : sl.initial_equity;
    const totPnl = sm.total_pnl != null ? sm.total_pnl : (tot - init);
    const ret = sm.total_ret_pct != null ? sm.total_ret_pct : ((tot / init - 1) * 100);
    const real = sm.realized_pnl != null ? sm.realized_pnl : (sl.realized_pnl || 0);
    const upnl = sm.unrealized_pnl != null ? sm.unrealized_pnl : posList.reduce((a, p) => a + (p.unrealized_pnl || 0), 0);
    const openCosts = sm.open_costs != null ? sm.open_costs : 0;
    const diff = sm.reconcile_diff != null ? sm.reconcile_diff : 0;

    totalPos += posList.length;
    if (posList.length >= 4) anyFullSleeve = true;
    const remRiskUsd = posList.reduce((a, p) => a + computePosRemainingRisk(p), 0);
    const remRiskPct = tot > 0 ? (remRiskUsd / tot * 100) : 0;
    if (remRiskPct > 3.005) anyRiskBreach = true;

    const ri = sl.regime_info || {};
    let regBadge = '<span class="badge b-gray">大盘待刷新</span>';
    if (ri.regime === 'BULL') regBadge = `<span class="badge b-green">● ${esc(ri.leader)} BULL</span>`;
    else if (ri.regime === 'BEAR') regBadge = `<span class="badge b-red">● ${esc(ri.leader)} BEAR</span>`;

    const rCls = totPnl > 0 ? 'pos' : (totPnl < 0 ? 'neg' : '');
    const riskBarW = Math.min(100, Math.max(0, (remRiskPct / 3.0) * 100));
    const riskBarColor = remRiskPct > 3.0 ? '#ef4444' : (remRiskPct >= 2.3 ? '#f59e0b' : '#10b981');

    cardsHtml += `
      <div class="card">
        <div class="card-title"><span>${name}</span>${regBadge}</div>
        <div class="big">$${tot.toFixed(2)}</div>
        <div class="sub"><span class="${rCls}">总盈亏 <b>${fmtMoney(totPnl)}</b> (${ret >= 0 ? '+' : ''}${ret.toFixed(2)}%)</span><span>${role} · ${posList.length}/4仓</span></div>
        <div class="sub"><span>已实现 <b class="${real >= 0 ? 'pos' : 'neg'}">${fmtMoney(real)}</b></span><span>浮盈 <b class="${upnl >= 0 ? 'pos' : 'neg'}">${fmtMoney(upnl)}</b></span></div>
        <div class="sub"><span>在途费/资 -$${openCosts.toFixed(2)} · 剩险 <b>${remRiskPct.toFixed(2)}%</b></span><span class="badge ${Math.abs(diff) <= 0.01 ? 'b-green' : 'b-red'}">差 ${fmtMoney(diff)}</span></div>
        <div class="risk-track"><div class="bar-fg" style="width:${riskBarW}%;background:${riskBarColor};"></div></div>
      </div>`;
  });

  const gInit = totSum.initial_equity || 4200;
  const gTot = totSum.total_equity || gInit;
  const gPnl = totSum.total_pnl != null ? totSum.total_pnl : (gTot - gInit);
  const gRet = totSum.total_ret_pct != null ? totSum.total_ret_pct : 0;
  const gReal = totSum.realized_pnl || 0;
  const gUpnl = totSum.unrealized_pnl || 0;
  const gOpenCost = totSum.open_costs || 0;
  const gDiff = totSum.reconcile_diff || 0;
  const gCls = gPnl > 0 ? 'pos' : (gPnl < 0 ? 'neg' : '');
  const candTot = ((t1sum.crypto && t1sum.crypto.total_equity) || 1400) + ((t1sum.us && t1sum.us.total_equity) || 1400);
  const candRet = ((candTot / 2800 - 1) * 100);
  const summaryCard = `
    <div class="card card-hi">
      <div class="card-title"><span>💼 1号路三池总净值</span>${staleBadge}</div>
      <div class="big">$${gTot.toFixed(2)}</div>
      <div class="sub"><span class="${gCls}">总盈亏 <b>${fmtMoney(gPnl)}</b> (${gRet >= 0 ? '+' : ''}${gRet.toFixed(2)}%)</span><span>初始 $${gInit.toFixed(0)}</span></div>
      <div class="sub"><span>已实现 <b class="${gReal >= 0 ? 'pos' : 'neg'}">${fmtMoney(gReal)}</b></span><span>浮盈 <b class="${gUpnl >= 0 ? 'pos' : 'neg'}">${fmtMoney(gUpnl)}</b></span></div>
      <div class="sub"><span>在途费/资 -$${gOpenCost.toFixed(2)} · 实盘候选 ${candRet >= 0 ? '+' : ''}${candRet.toFixed(2)}%</span><span class="badge ${Math.abs(gDiff) <= 0.01 ? 'b-green' : 'b-red'}">差 ${fmtMoney(gDiff)}</span></div>
      <div class="risk-track"><div class="bar-fg" style="width:100%;background:linear-gradient(90deg,#3b82f6,#10b981);"></div></div>
    </div>`;

  document.getElementById('kpiCards').innerHTML = summaryCard + cardsHtml;
  document.getElementById('posCountMeta').textContent = `在途 ${totalPos} 仓 ｜ 勾稽公式：当前权益 - 初始资金 = 已实现 + 浮盈 - 在途开仓费与资金费`;

  const pRows = [];
  let sumInitRisk = 0, sumRemRisk = 0, nLong = 0, nShort = 0, tightest = null;
  ['crypto','us','hk'].forEach(k => {
    Object.values(S.sleeves[k].positions || {}).forEach(p => {
      const dist = p.side === 'LONG'
        ? (p.last_price - p.stop_price) / p.last_price * 100
        : (p.stop_price - p.last_price) / p.last_price * 100;
      const locked = (p.side === 'LONG' && p.stop_price > p.entry_price)
        || (p.side === 'SHORT' && p.stop_price < p.entry_price);
      const remR = computePosRemainingRisk(p);
      sumInitRisk += Number(p.planned_risk || 0);
      sumRemRisk += remR;
      if (p.side === 'LONG') nLong++; else nShort++;
      if (!tightest || dist < tightest.dist) tightest = { sym: p.symbol, dist, side: p.side, locked };

      const cls = (p.unrealized_pnl || 0) >= 0 ? 'pos' : 'neg';
      const statusBadge = locked
        ? '<span class="badge b-green">🔒 已保本锁利</span>'
        : '<span class="badge b-blue">在途跟踪</span>';
      const dKey = `t1pos_${k}_${p.symbol}`;
      pRows.push(`<tr class="clickable" onclick="openDetailDrawer('${esc(dKey)}')" title="点击查看完整持仓详情抽屉">
        <td class="mono"><span class="sym-link" onclick="event.stopPropagation();openChart('${esc(p.symbol)}')">📈 ${esc(p.symbol)}</span></td>
        <td><span class="badge b-gray">${k.toUpperCase()}</span></td>
        <td><span class="badge ${p.side === 'LONG' ? 'b-green' : 'b-red'}">${p.side}</span></td>
        <td class="mono">${fmtPx(p.entry_price)}</td>
        <td class="mono">${fmtPx(p.last_price)}</td>
        <td class="mono">${fmtPx(p.stop_price)}</td>
        <td class="mono ${dist < 3 ? 'neg' : (dist < 6 ? 'warn' : '')}">${dist.toFixed(1)}%${dist < 3 && !locked ? ' 🔴' : ''}</td>
        <td class="mono">$${Number(p.notional || 0).toFixed(1)}</td>
        <td class="mono">$${Number(p.planned_risk || 0).toFixed(2)}</td>
        <td class="mono ${remR <= 0.01 ? 'pos' : ''}">${remR <= 0.01 ? '$0.00 🔒' : '$' + remR.toFixed(2)}</td>
        <td class="mono ${cls}"><b>${fmtMoney(p.unrealized_pnl || 0)}</b></td>
        <td>${statusBadge}</td>
      </tr>`);
    });
  });

  const concEl = document.getElementById('track1ConcStrip');
  if (totalPos > 0) {
    const initRiskPct = gTot > 0 ? (sumInitRisk / gTot * 100) : 0;
    const remRiskPct = gTot > 0 ? (sumRemRisk / gTot * 100) : 0;
    const domSide = nLong >= nShort ? 'LONG' : 'SHORT';
    const domPct = Math.round(Math.max(nLong, nShort) / totalPos * 100);
    let badgeHtml, warnCls = '';
    if (domPct >= 80 || anyRiskBreach) {
      warnCls = 'warn-box';
      badgeHtml = `<span class="badge b-red">🔴 高集中度警告 (${domSide} ${domPct}%${anyRiskBreach ? ' · 单池超3%' : ''})</span>`;
    } else if (domPct >= 60 || anyFullSleeve) {
      warnCls = 'warn-box';
      badgeHtml = `<span class="badge b-amber">🟡 偏集中 (${domSide} ${domPct}%${anyFullSleeve ? ' · 单池4/4满仓' : ''})</span>`;
    } else {
      badgeHtml = '<span class="badge b-green">🟢 多空分散均衡</span>';
    }
    concEl.innerHTML = `<div class="conc-strip ${warnCls}">
      <div class="filter-row">
        <b>⚖️ 在途组合集中度：</b>
        <span>初始预算 <b class="mono">$${sumInitRisk.toFixed(2)}</b> (${initRiskPct.toFixed(2)}%)</span>
        <span>· 剩余风险 <b class="mono">$${sumRemRisk.toFixed(2)}</b> (${remRiskPct.toFixed(2)}%)</span>
        <span>· <b>LONG ${nLong} / SHORT ${nShort}</b> (${domSide} 占 ${domPct}%)</span>
        ${tightest ? `<span>· 最紧止损：<b class="mono">${esc(tightest.sym)}</b> (${tightest.dist.toFixed(1)}%${tightest.locked ? ' 🔒' : ''})</span>` : ''}
      </div>
      ${badgeHtml}
      <div class="meta" style="width:100%;">判定阈值：&lt;60%且无满仓且单池≤3%=均衡 ｜ ≥60%或单池4/4满仓=偏集中 ｜ ≥80%或单池剩余风险&gt;3%=高集中</div>
    </div>`;
  } else {
    concEl.innerHTML = '';
  }

  document.getElementById('posBody').innerHTML = pRows.length
    ? pRows.join('')
    : '<tr><td colspan="12" style="color:var(--muted);text-align:center;padding:22px;">当前无在途持仓 — 等待日线收盘顺大盘 EMA50 突破信号</td></tr>';

  // Checklist Item 9: Closed Trades Summary Table (per sleeve + total)
  const csHost = document.getElementById('track1ClosedSummary');
  if (csHost) {
    const mkRow = (key, label) => {
      const sm = t1sum[key] || { closed: {}, max_dd: {} };
      const c = sm.closed || {};
      const dd = sm.max_dd || {};
      const ddPeriod = (dd.peak_ts && dd.trough_ts) ? `${fmtUtcToCst(dd.peak_ts, true).slice(0, 11)}→${fmtUtcToCst(dd.trough_ts, true).slice(0, 11)}` : '-';
      return `<tr>
        <td><b>${label}</b></td>
        <td class="mono">${c.n || 0}</td>
        <td class="mono">${c.wins || 0}W / ${c.losses || 0}L (${c.win_rate_pct || 0}%)</td>
        <td class="mono">${fmtMoney(c.avg_win || 0)} / ${fmtMoney(c.avg_loss || 0)}</td>
        <td class="mono">${c.rr_ratio || 0}</td>
        <td class="mono ${(c.expectancy || 0) >= 0 ? 'pos' : 'neg'}">${fmtMoney(c.expectancy || 0)}</td>
        <td class="mono">${c.profit_factor || 0}</td>
        <td class="mono ${(c.net_pnl_sum || 0) >= 0 ? 'pos' : 'neg'}"><b>${fmtMoney(c.net_pnl_sum || 0)}</b></td>
        <td class="mono neg">${fmtMoney(dd.dd_usd || 0)} (${(dd.dd_pct || 0).toFixed(2)}%)<div class="meta">${esc(ddPeriod)}</div></td>
      </tr>`;
    };
    const nTot = (totSum.closed && totSum.closed.n) || 0;
    csHost.innerHTML = `<div class="card">
      <div class="section-h">
        <span>📊 1号路已平仓统计汇总（与 2号路及手动台账彻底隔离）</span>
        <span class="badge ${nTot < 30 ? 'b-amber' : 'b-green'}">${nTot < 30 ? `⚠️ 样本不足 (n=${nTot}<30)，不能判断策略有效性` : '样本达标'}</span>
      </div>
      <div class="meta" style="margin-bottom:8px;">当前在途持仓浮盈不能代替已实现成绩；以下严格仅统计 <code>state/trades.csv</code> 中 1 号路已平仓记录（费用与资金费已扣净）。</div>
      <div class="tbl-wrap"><table>
        <thead><tr><th>资金池</th><th>已平仓</th><th>胜/负 (胜率)</th><th>均盈 / 均亏</th><th>盈亏比</th><th>期望/笔</th><th>PF</th><th>已实现净盈亏</th><th>曲线最大回撤 (起止)</th></tr></thead>
        <tbody>
          ${mkRow('crypto', '🟡 Crypto 加密')}
          ${mkRow('us', '🔵 US 美股')}
          ${mkRow('hk', '🟣 HK 港股')}
          ${mkRow('total', '📦 三池合计')}
        </tbody>
      </table></div>
    </div>`;
  }

  // Checklist Item 7: Strategy Rules Spec exported directly from code config
  const rulesHost = document.getElementById('track1RulesPanel');
  const rules = D.track1_rules;
  if (rulesHost && rules) {
    const rCard = (rk, title) => {
      const r = rules[rk];
      if (!r) return '';
      return `<div class="card" style="background:var(--panel-2);padding:12px;">
        <div class="section-h" style="font-size:13.5px;margin-bottom:6px;"><span>${title}</span><span class="badge b-blue">${esc(r.direction)} · ${esc(r.interval)}</span></div>
        <div class="kv-row"><span>候选池</span><span class="meta" style="text-align:right;">${esc(r.pool_desc)}</span></div>
        <div class="kv-row"><span>趋势/入场</span><span class="meta" style="text-align:right;">${esc(r.entry_cond)}</span></div>
        <div class="kv-row"><span>仓位/风险</span><span class="meta" style="text-align:right;">${esc(r.sizing_risk)}</span></div>
        <div class="kv-row"><span>初始/动态止损</span><span class="meta" style="text-align:right;">${esc(r.init_stop)} → ${esc(r.trail_stop)}</span></div>
        <div class="kv-row"><span>保本锁利</span><span class="meta" style="text-align:right;">${esc(r.breakeven_lock)}</span></div>
        <div class="kv-row"><span>退出/频率</span><span class="meta" style="text-align:right;">${esc(r.exit_cond)} ｜ ${esc(r.frequency)}</span></div>
        <div class="kv-row"><span>状态过滤</span><span class="meta" style="text-align:right;">${esc(r.regime_filter)}</span></div>
        <div class="kv-row"><span>仓数/风控上限</span><span class="meta" style="text-align:right;">最多 ${r.max_positions} 仓 ｜ ${esc(r.sleeve_risk_cap)}</span></div>
        <div class="kv-row"><span>成本口径</span><span class="meta" style="text-align:right;">${esc(r.fees_funding)}</span></div>
        <div class="meta" style="margin-top:6px;line-height:1.45;"><b>标的名单：</b><code>${esc((r.symbols || []).join(', '))}</code></div>
      </div>`;
    };
    rulesHost.innerHTML = `<div class="card">
      <div class="section-h">
        <span>📖 1号路日线趋势策略规则原文（直接导出自代码配置）</span>
        <button class="btn btn-sm" id="track1RulesBtn" onclick="toggleTrack1Rules()">${showTrack1Rules ? '收起策略规则' : '展开策略规则'}</button>
      </div>
      <div id="track1RulesBody" class="${showTrack1Rules ? '' : 'hidden'}">
        <div class="callout" style="margin-bottom:10px;">${esc(rules.spy_bear_note || '')}</div>
        <div class="grid-3" style="margin-bottom:0;">
          ${rCard('crypto', '🟡 币安加密池')}
          ${rCard('us', '🔵 美股池')}
          ${rCard('hk', '🟣 港股观察池')}
        </div>
      </div>
    </div>`;
  }

  renderHeroCockpit();
  renderRiskHeatmap();
  renderEquityChart(currentEqSeries);
}

function setEqTimeframe(tf, btn) {
  eqTimeframe = tf || 'all';
  eqZoomRange = null;
  if (btn) {
    document.querySelectorAll('#eqRangeBtns .fbtn').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
  }
  renderEquityChart(currentEqSeries);
}

function resetEqZoom() {
  eqZoomRange = null;
  renderEquityChart(currentEqSeries);
}

function renderEquityChart(seriesKey, btn) {
  const prevSeries = currentEqSeries;
  currentEqSeries = seriesKey || 'total';
  if (currentEqSeries !== prevSeries) eqZoomRange = null;
  if (btn) {
    document.querySelectorAll('#eqSeriesBtns .fbtn').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
  }
  const box = document.getElementById('eqChart');
  const noteEl = document.getElementById('eqSeriesNote');
  const resetBtn = document.getElementById('eqZoomResetBtn');
  if (resetBtn) resetBtn.classList.toggle('hidden', !eqZoomRange);
  if (!box) return;

  let fullPts = [];
  let base = 4200;
  const nowEp = Math.floor(Date.now() / 1000);

  if (currentEqSeries === 'sim6_15m' || currentEqSeries === 'sim6_1m') {
    base = 1400;
    const raw = (SIM.available && SIM.state && SIM.state[currentEqSeries] && SIM.state[currentEqSeries].equity_curve) || [];
    const openNowCnt = Object.keys((SIM.state && SIM.state[currentEqSeries] && SIM.state[currentEqSeries].positions) || {}).length;
    fullPts = raw.map(p => ({
      ts: p.ts + ' CST',
      epoch: p.epoch || (parseUtcStrEpoch(String(p.ts || '')) - 8 * 3600) || 0,
      v: Number(p.eq),
      cash: p.cash != null ? Number(p.cash) : null,
      upnl: p.upnl != null ? Number(p.upnl) : null,
      pos: openNowCnt,
      isTrack2: true,
    }));
    if (noteEl) noteEl.textContent = '注：当前曲线为 2号路（每 15 分钟采样），与 1号路（每小时 :05 UTC）数据时点不同；悬停看详情，拖拽可放大任意区间。';
  } else {
    const hist = D.equity_history || [];
    base = currentEqSeries === 'total' ? 4200 : (currentEqSeries === 'live_cand' ? 2800 : 1400);
    fullPts = hist.map(p => ({
      ts: fmtUtcToCst(p.ts, true),
      epoch: Number(p.epoch || parseUtcStrEpoch(p.ts) || 0),
      v: Number(p[currentEqSeries] ?? base),
      cash: p[currentEqSeries + '_cash'] != null ? Number(p[currentEqSeries + '_cash']) : null,
      upnl: p[currentEqSeries + '_upnl'] != null ? Number(p[currentEqSeries + '_upnl']) : null,
      pos: p[currentEqSeries + '_pos'] != null ? Number(p[currentEqSeries + '_pos']) : null,
      isTrack2: false,
    }));
    const ddMap = (D.track1_summary && D.track1_summary.max_dd_by_series) || {};
    const dd = ddMap[currentEqSeries];
    if (noteEl) {
      noteEl.textContent = dd && dd.peak_ts
        ? `当前曲线最大回撤：${fmtMoney(dd.dd_usd)} (${dd.dd_pct.toFixed(2)}%)，区间 ${fmtUtcToCst(dd.peak_ts, true)} → ${fmtUtcToCst(dd.trough_ts, true)} ｜ 悬停看权益/回撤/浮盈/持仓 · 拖拽缩放`
        : '1号路每小时采样一次；悬停查看权益、回撤、已实现/浮盈与持仓数，拖拽曲线可局部缩放。';
    }
  }

  // Apply timeframe slice
  let pts = fullPts;
  if (eqTimeframe !== 'all' && fullPts.length) {
    const winSec = eqTimeframe === '24h' ? 86400 : (eqTimeframe === '72h' ? 259200 : 604800);
    const cutoff = (fullPts[fullPts.length - 1].epoch || nowEp) - winSec;
    const sliced = fullPts.filter(p => !p.epoch || p.epoch >= cutoff);
    if (sliced.length >= 2) pts = sliced;
  }
  // Apply drag-zoom slice
  if (eqZoomRange && pts.length > 3) {
    const s = Math.max(0, Math.min(pts.length - 2, eqZoomRange.start));
    const e = Math.max(s + 1, Math.min(pts.length - 1, eqZoomRange.end));
    pts = pts.slice(s, e + 1);
  }

  if (pts.length < 2) {
    box.innerHTML = '<div class="empty-state" style="margin-top:20px;"><div class="es-icon">📈</div><div class="es-title">采样点不足</div><div class="es-sub">当前区间不足 2 个采样点，待下一轮云端同步后自动绘制。</div></div>';
    return;
  }

  const W = 960, H = 232, padL = 66, padR = 18, padT = 18, padB = 28;
  const vals = pts.map(p => p.v);
  const minV = Math.min(...vals, base * 0.996);
  const maxV = Math.max(...vals, base * 1.004);
  const span = Math.max(1, maxV - minV);
  const x = i => padL + (i / (pts.length - 1)) * (W - padL - padR);
  const y = v => padT + (1 - (v - minV) / span) * (H - padT - padB);

  // Compute running peak & drawdown at EVERY point for hover tooltip
  let runPeak = pts[0].v, runPeakI = 0, ddU = 0, ddPkI = 0, ddTrI = 0;
  pts.forEach((p, i) => {
    if (p.v > runPeak) { runPeak = p.v; runPeakI = i; }
    p._ddUsd = p.v - runPeak;
    p._ddPct = runPeak > 0 ? ((p.v - runPeak) / runPeak * 100) : 0;
    if (p._ddUsd < ddU) { ddU = p._ddUsd; ddPkI = runPeakI; ddTrI = i; }
  });

  const ddOverlay = ddU < -0.5
    ? `<line x1="${x(ddPkI).toFixed(1)}" y1="${y(pts[ddPkI].v).toFixed(1)}" x2="${x(ddTrI).toFixed(1)}" y2="${y(pts[ddTrI].v).toFixed(1)}" stroke="#f87171" stroke-width="1.5" stroke-dasharray="3 3"/>
       <circle cx="${x(ddTrI).toFixed(1)}" cy="${y(pts[ddTrI].v).toFixed(1)}" r="3.5" fill="#f87171"/>
       <text x="${Math.min(W - 190, Math.max(padL, x(ddTrI) - 40)).toFixed(1)}" y="${Math.max(14, y(pts[ddTrI].v) + 14).toFixed(1)}" fill="#fca5a5" font-size="10">MaxDD ${fmtMoney(ddU)}</text>`
    : '';

  const path = pts.map((p, i) => (i === 0 ? 'M' : 'L') + x(i).toFixed(1) + ',' + y(p.v).toFixed(1)).join(' ');
  const area = path + ` L${x(pts.length - 1).toFixed(1)},${H - padB} L${x(0).toFixed(1)},${H - padB} Z`;
  const last = pts[pts.length - 1];
  const color = last.v >= base ? '#10b981' : '#ef4444';
  const baseY = y(base).toFixed(1);
  const retPct = ((last.v / base - 1) * 100).toFixed(2);
  const gradId = `eqGradMain_${currentEqSeries}`;

  box.innerHTML = `<svg id="eqMainSvg" viewBox="0 0 ${W} ${H}" style="width:100%;height:100%;cursor:crosshair;">
    <defs><linearGradient id="${gradId}" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0%" stop-color="${color}" stop-opacity="0.30"/>
      <stop offset="100%" stop-color="${color}" stop-opacity="0"/>
    </linearGradient></defs>
    <line x1="${padL}" y1="${baseY}" x2="${W - padR}" y2="${baseY}" stroke="#475569" stroke-dasharray="4 4"/>
    <text x="${W - padR - 86}" y="${Math.max(14, Number(baseY) - 5)}" fill="#64748b" font-size="11">基准 $${base}</text>
    <path d="${area}" fill="url(#${gradId})"/>
    <path d="${path}" fill="none" stroke="${color}" stroke-width="2.5" stroke-linejoin="round"/>
    ${ddOverlay}
    <circle cx="${x(pts.length - 1).toFixed(1)}" cy="${y(last.v).toFixed(1)}" r="4" fill="${color}"/>
    <line id="eqCrossLine" x1="0" y1="${padT}" x2="0" y2="${H - padB}" stroke="#93c5fd" stroke-width="1" stroke-dasharray="3 3" style="display:none;"/>
    <circle id="eqCrossDot" cx="0" cy="0" r="4.5" fill="#fff" stroke="${color}" stroke-width="2" style="display:none;"/>
    <rect id="eqZoomSel" x="0" y="${padT}" width="0" height="${H - padT - padB}" fill="rgba(59,130,246,0.2)" stroke="#60a5fa" stroke-width="1" style="display:none;"/>
    <text x="6" y="${padT + 6}" fill="#94a3b8" font-size="11">$${maxV.toFixed(1)}</text>
    <text x="6" y="${H - padB}" fill="#94a3b8" font-size="11">$${minV.toFixed(1)}</text>
    <text x="${padL}" y="${H - 6}" fill="#94a3b8" font-size="11">${esc(pts[0].ts)}</text>
    <text x="${W - padR - 200}" y="${H - 6}" fill="${color}" font-size="11" font-weight="700">${esc(last.ts)} · $${last.v.toFixed(2)} (${Number(retPct) >= 0 ? '+' : ''}${retPct}%)</text>
  </svg>
  <div id="eqTooltip" class="eq-tooltip hidden"></div>`;

  // Bind interactive hover crosshair & drag-to-zoom
  const svg = document.getElementById('eqMainSvg');
  const tip = document.getElementById('eqTooltip');
  const cLine = document.getElementById('eqCrossLine');
  const cDot = document.getElementById('eqCrossDot');
  const zRect = document.getElementById('eqZoomSel');
  if (!svg || !svg.addEventListener) return;

  const clientToIdx = ev => {
    const r = svg.getBoundingClientRect ? svg.getBoundingClientRect() : { left: 0, width: W };
    const cx = ev.touches && ev.touches[0] ? ev.touches[0].clientX : ev.clientX;
    const svgX = ((cx - r.left) / Math.max(1, r.width)) * W;
    const t = Math.max(0, Math.min(1, (svgX - padL) / (W - padL - padR)));
    return Math.round(t * (pts.length - 1));
  };

  svg.addEventListener('mousedown', ev => {
    eqDragState = { startIdx: clientToIdx(ev), curIdx: clientToIdx(ev) };
  });
  svg.addEventListener('mousemove', ev => {
    const idx = clientToIdx(ev);
    const p = pts[idx];
    if (!p) return;
    const pxX = x(idx), pxY = y(p.v);
    if (cLine) { cLine.setAttribute('x1', pxX); cLine.setAttribute('x2', pxX); cLine.style.display = 'inline'; }
    if (cDot) { cDot.setAttribute('cx', pxX); cDot.setAttribute('cy', pxY); cDot.style.display = 'inline'; }
    if (eqDragState && zRect) {
      eqDragState.curIdx = idx;
      const rx = Math.min(x(eqDragState.startIdx), x(idx));
      const rw = Math.abs(x(idx) - x(eqDragState.startIdx));
      zRect.setAttribute('x', rx); zRect.setAttribute('width', rw); zRect.style.display = 'inline';
    }
    if (tip) {
      const rPct = ((p.v / base - 1) * 100);
      tip.classList.remove('hidden');
      const rect = svg.getBoundingClientRect ? svg.getBoundingClientRect() : { width: 600 };
      const leftPx = Math.min(rect.width - 210, Math.max(8, (pxX / W) * rect.width + 12));
      tip.style.left = `${leftPx}px`;
      tip.style.top = '10px';
      tip.innerHTML = `<div style="font-weight:700;color:#e2e8f0;margin-bottom:3px;">${esc(p.ts)}</div>
        <div class="eq-tooltip-row"><span class="meta">总权益</span><b class="${p.v >= base ? 'pos' : 'neg'}">$${p.v.toFixed(2)} (${rPct >= 0 ? '+' : ''}${rPct.toFixed(2)}%)</b></div>
        <div class="eq-tooltip-row"><span class="meta">回撤</span><span class="neg">${fmtMoney(p._ddUsd)} (${p._ddPct.toFixed(2)}%)</span></div>
        ${p.cash != null ? `<div class="eq-tooltip-row"><span class="meta">已实现/现金</span><span>$${p.cash.toFixed(2)}</span></div>` : ''}
        ${p.upnl != null ? `<div class="eq-tooltip-row"><span class="meta">浮动盈亏</span><span class="${p.upnl >= 0 ? 'pos' : 'neg'}">${fmtMoney(p.upnl)}</span></div>` : ''}
        ${p.pos != null ? `<div class="eq-tooltip-row"><span class="meta">当时持仓</span><span>${p.pos} 仓</span></div>` : ''}`;
    }
  });
  svg.addEventListener('mouseup', () => {
    if (eqDragState && Math.abs(eqDragState.curIdx - eqDragState.startIdx) >= 2) {
      const baseOff = eqZoomRange ? eqZoomRange.start : 0;
      const a = Math.min(eqDragState.startIdx, eqDragState.curIdx);
      const b = Math.max(eqDragState.startIdx, eqDragState.curIdx);
      eqZoomRange = { start: baseOff + a, end: baseOff + b };
      eqDragState = null;
      renderEquityChart(currentEqSeries);
    } else {
      eqDragState = null;
      if (zRect) zRect.style.display = 'none';
    }
  });
  svg.addEventListener('mouseleave', () => {
    eqDragState = null;
    if (tip) tip.classList.add('hidden');
    if (cLine) cLine.style.display = 'none';
    if (cDot) cDot.style.display = 'none';
    if (zRect) zRect.style.display = 'none';
  });
}

// =============================================================================
// TAB 2: Track 2 Muse #4/#6 v3.7 Dual-Book Aligned Console
// =============================================================================
function loadMuseCompareMap() {
  try { return JSON.parse(localStorage.getItem(MUSE_COMPARE_KEY) || '{}'); } catch (e) { return {}; }
}

function saveMuseCompareMap(mp) {
  localStorage.setItem(MUSE_COMPARE_KEY, JSON.stringify(mp));
  renderSignalAlignmentTable();
}

function editMuseRow(sigId) {
  const mp = loadMuseCompareMap();
  const cur = mp[sigId] || {};
  const status = prompt('输入 Muse 侧该信号状态（填写：成交 / 过期 / 持仓 / 跳过，留空清除）：', cur.status || '');
  if (status === null) return;
  if (!status.trim()) {
    delete mp[sigId];
    saveMuseCompareMap(mp);
    return;
  }
  const pnlStr = prompt('输入 Muse 侧净盈亏 (USD，扣双边费后，如 +3.50 或 -5.25，未平仓留空)：', cur.pnl != null ? String(cur.pnl) : '');
  const pnl = (pnlStr && pnlStr.trim() !== '' && !isNaN(parseFloat(pnlStr))) ? parseFloat(pnlStr) : null;
  mp[sigId] = { status: status.trim(), pnl };
  saveMuseCompareMap(mp);
}

function importMuseCsv(input) {
  const file = input.files && input.files[0];
  if (!file) return;
  const reader = new FileReader();
  reader.onload = () => {
    const lines = String(reader.result || '').split(/\r?\n/).filter(l => l.trim());
    if (lines.length < 2) { alert('CSV 内容为空'); return; }
    const header = lines[0].split(',').map(h => h.trim().toLowerCase());
    const idxSym = header.findIndex(h => h.includes('sym') || h.includes('标的'));
    const idxTime = header.findIndex(h => h.includes('time') || h.includes('时间'));
    const idxStat = header.findIndex(h => h.includes('stat') || h.includes('状态') || h.includes('结果'));
    const idxPnl = header.findIndex(h => h.includes('pnl') || h.includes('盈亏'));
    if (idxSym < 0) { alert('CSV 至少需要包含 symbol 或 标的 列'); return; }

    const mp = loadMuseCompareMap();
    const rows = SIM.signal_alignment || [];
    let matched = 0;

    lines.slice(1).forEach(line => {
      const cols = line.split(',').map(c => c.trim());
      const sym = (cols[idxSym] || '').toUpperCase();
      const tStr = idxTime >= 0 ? cols[idxTime] : '';
      const tEp = parseUtcStrEpoch(tStr) - 8 * 3600;
      const stVal = idxStat >= 0 ? cols[idxStat] : '';
      const pnlVal = (idxPnl >= 0 && cols[idxPnl] !== '' && !isNaN(parseFloat(cols[idxPnl]))) ? parseFloat(cols[idxPnl]) : null;
      const hit = rows.find(r => {
        if (r.symbol !== sym) return false;
        if (!tEp) return true;
        const rEp = parseUtcStrEpoch(String(r.signal_time || '').replace(' CST', '')) - 8 * 3600;
        return Math.abs(rEp - tEp) <= 1800;
      });
      if (hit) {
        mp[hit.signal_id] = { status: stVal || '已录', pnl: pnlVal };
        matched++;
      }
    });
    saveMuseCompareMap(mp);
    alert(`已导入并自动匹配 ${matched} 条 Muse 侧记录`);
    input.value = '';
  };
  reader.readAsText(file, 'utf-8');
}

function setAlignFilter(f, btn) {
  currentAlignFilter = f;
  if (btn) {
    btn.parentElement.querySelectorAll('.fbtn').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
  }
  renderSignalAlignmentTable();
}

function setBdBook(bk, btn) {
  currentBdBook = bk;
  if (btn) {
    btn.parentElement.querySelectorAll('.fbtn').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
  }
  renderTrack2Breakdowns();
}

function toggleLegacyTrades() {
  showLegacyV36Trades = !showLegacyV36Trades;
  const el = document.getElementById('legacyV36TradesWrap');
  const btn = document.getElementById('legacyToggleBtn');
  if (el) el.classList.toggle('hidden', !showLegacyV36Trades);
  if (btn) btn.textContent = showLegacyV36Trades ? '收起历史明细' : '展开全部 v3.6 历史交易';
}

function renderDualEquityChart() {
  const box = document.getElementById('simDualEqChart');
  const ddBox = document.getElementById('simDrawdownChart');
  if (!box || !ddBox || !SIM.available || !SIM.state) return;

  const c4 = (SIM.state.sim4 && SIM.state.sim4.equity_curve) || [];
  const c15 = (SIM.state.sim6_15m && SIM.state.sim6_15m.equity_curve) || [];
  const c1 = (SIM.state.sim6_1m && SIM.state.sim6_1m.equity_curve) || [];
  const n = Math.min(c4.length, c15.length, c1.length);
  if (n < 1) {
    box.innerHTML = '<div style="color:var(--muted);text-align:center;padding-top:80px;">v3.7 双账本刚刚启用，待下一轮 15 分钟采样后绘制三线净值。</div>';
    ddBox.innerHTML = '';
    return;
  }

  // Always prepend shared $1,400 starting anchor so even 1 live cycle renders cleanly
  const pts4 = [{ ts: '起点', v: 1400 }, ...c4.slice(-n).map(p => ({ ts: p.ts, v: Number(p.eq) }))];
  const pts15 = [{ ts: '起点', v: 1400 }, ...c15.slice(-n).map(p => ({ ts: p.ts, v: Number(p.eq) }))];
  const pts1 = [{ ts: '起点', v: 1400 }, ...c1.slice(-n).map(p => ({ ts: p.ts, v: Number(p.eq) }))];
  const W = 940, H = 215, padL = 62, padR = 18, padT = 24, padB = 28;
  const allVals = [...pts4.map(p => p.v), ...pts15.map(p => p.v), ...pts1.map(p => p.v), 1395, 1405];
  const minV = Math.min(...allVals), maxV = Math.max(...allVals);
  const span = Math.max(1, maxV - minV);
  const x = i => padL + (i / Math.max(1, pts15.length - 1)) * (W - padL - padR);
  const y = v => padT + (1 - (v - minV) / span) * (H - padT - padB);

  const mkPath = arr => arr.map((p, i) => (i === 0 ? 'M' : 'L') + x(i).toFixed(1) + ',' + y(p.v).toFixed(1)).join(' ');
  const last4 = pts4[pts4.length - 1], last15 = pts15[pts15.length - 1], last1 = pts1[pts1.length - 1];

  box.innerHTML = `<svg id="dualEqSvg" viewBox="0 0 ${W} ${H}" style="width:100%;height:100%;cursor:crosshair;">
    <line x1="${padL}" y1="${y(1400).toFixed(1)}" x2="${W - padR}" y2="${y(1400).toFixed(1)}" stroke="#64748b" stroke-width="1.2" stroke-dasharray="4 4"/>
    <text x="${W - padR - 72}" y="${Math.max(18, y(1400) - 5).toFixed(1)}" fill="#94a3b8" font-size="10.5">基线 $1,400</text>
    <path d="${mkPath(pts4)}" fill="none" stroke="#3b82f6" stroke-width="1.9" stroke-dasharray="6 4"/>
    <path d="${mkPath(pts15)}" fill="none" stroke="#f59e0b" stroke-width="2.6" stroke-linejoin="round"/>
    <path d="${mkPath(pts1)}" fill="none" stroke="#10b981" stroke-width="2.4" stroke-linejoin="round"/>
    <circle cx="${x(pts4.length - 1).toFixed(1)}" cy="${y(last4.v).toFixed(1)}" r="3.2" fill="#3b82f6"/>
    <circle cx="${x(pts15.length - 1).toFixed(1)}" cy="${y(last15.v).toFixed(1)}" r="3.8" fill="#f59e0b"/>
    <circle cx="${x(pts1.length - 1).toFixed(1)}" cy="${y(last1.v).toFixed(1)}" r="3.8" fill="#10b981"/>
    <line id="dualCrossLine" x1="0" y1="${padT}" x2="0" y2="${H - padB}" stroke="#93c5fd" stroke-width="1" stroke-dasharray="3 3" style="display:none;"/>
    <text x="${padL}" y="14" fill="#f59e0b" font-size="11" font-weight="700">● 15m主账本 $${last15.v.toFixed(2)}</text>
    <text x="${padL + 175}" y="14" fill="#10b981" font-size="11" font-weight="700">● 1m审计账本 $${last1.v.toFixed(2)}</text>
    <text x="${padL + 355}" y="14" fill="#60a5fa" font-size="11" font-weight="700">--- #4信号源 $${last4.v.toFixed(2)}</text>
    <text x="6" y="${padT + 6}" fill="#94a3b8" font-size="11">$${maxV.toFixed(1)}</text>
    <text x="6" y="${H - padB}" fill="#94a3b8" font-size="11">$${minV.toFixed(1)}</text>
    <text x="${padL}" y="${H - 6}" fill="#94a3b8" font-size="11">v3.7 起点</text>
    <text x="${W - padR - 140}" y="${H - 6}" fill="#94a3b8" font-size="11">${esc(last15.ts)} CST</text>
  </svg>
  <div id="dualEqTooltip" class="eq-tooltip hidden"></div>`;

  const dSvg = document.getElementById('dualEqSvg');
  const dTip = document.getElementById('dualEqTooltip');
  const dLine = document.getElementById('dualCrossLine');
  if (dSvg && dSvg.addEventListener) {
    dSvg.addEventListener('mousemove', ev => {
      const r = dSvg.getBoundingClientRect ? dSvg.getBoundingClientRect() : { left: 0, width: W };
      const svgX = ((ev.clientX - r.left) / Math.max(1, r.width)) * W;
      const t = Math.max(0, Math.min(1, (svgX - padL) / (W - padL - padR)));
      const idx = Math.round(t * (pts15.length - 1));
      const p15 = pts15[idx], p1 = pts1[idx], p4 = pts4[idx];
      if (!p15) return;
      if (dLine) { dLine.setAttribute('x1', x(idx)); dLine.setAttribute('x2', x(idx)); dLine.style.display = 'inline'; }
      if (dTip) {
        dTip.classList.remove('hidden');
        const leftPx = Math.min(r.width - 210, Math.max(8, (x(idx) / W) * r.width + 12));
        dTip.style.left = `${leftPx}px`;
        dTip.style.top = '16px';
        dTip.innerHTML = `<div style="font-weight:700;color:#e2e8f0;margin-bottom:3px;">${esc(p15.ts)}</div>
          <div class="eq-tooltip-row"><span style="color:#f59e0b;">15m主</span><b>$${p15.v.toFixed(2)} (${fmtMoney(p15.v - 1400)})</b></div>
          <div class="eq-tooltip-row"><span style="color:#10b981;">1m审</span><b>$${(p1 ? p1.v : 1400).toFixed(2)} (${fmtMoney((p1 ? p1.v : 1400) - 1400)})</b></div>
          <div class="eq-tooltip-row"><span style="color:#60a5fa;">#4源</span><b>$${(p4 ? p4.v : 1400).toFixed(2)} (${fmtMoney((p4 ? p4.v : 1400) - 1400)})</b></div>`;
      }
    });
    dSvg.addEventListener('mouseleave', () => {
      if (dTip) dTip.classList.add('hidden');
      if (dLine) dLine.style.display = 'none';
    });
  }

  const calcDd = arr => {
    let peak = arr[0].v;
    return arr.map(p => {
      if (p.v > peak) peak = p.v;
      return { ts: p.ts, dd: peak > 0 ? (p.v - peak) / peak * 100 : 0 };
    });
  };
  const dd4 = calcDd(pts4), dd15 = calcDd(pts15), dd1 = calcDd(pts1);
  const minDd = Math.min(-0.5, ...dd4.map(d => d.dd), ...dd15.map(d => d.dd), ...dd1.map(d => d.dd));
  const H2 = 112, padT2 = 16, padB2 = 22;
  const yd = v => padT2 + (1 - (v - minDd) / Math.max(0.5, 0 - minDd)) * (H2 - padT2 - padB2);
  const mkDd = arr => arr.map((d, i) => (i === 0 ? 'M' : 'L') + x(i).toFixed(1) + ',' + yd(d.dd).toFixed(1)).join(' ');

  ddBox.innerHTML = `<svg viewBox="0 0 ${W} ${H2}" style="width:100%;height:100%;">
    <line x1="${padL}" y1="${yd(0).toFixed(1)}" x2="${W - padR}" y2="${yd(0).toFixed(1)}" stroke="#334155"/>
    <path d="${mkDd(dd4)}" fill="none" stroke="#3b82f6" stroke-width="1.4" stroke-dasharray="5 4"/>
    <path d="${mkDd(dd15)}" fill="none" stroke="#f59e0b" stroke-width="2" stroke-linejoin="round"/>
    <path d="${mkDd(dd1)}" fill="none" stroke="#10b981" stroke-width="1.9" stroke-linejoin="round"/>
    <text x="${padL}" y="11" fill="#cbd5e1" font-size="11" font-weight="600">账户回撤 (%) — 15m主 ${Math.min(...dd15.map(d => d.dd)).toFixed(2)}% ｜ 1m审 ${Math.min(...dd1.map(d => d.dd)).toFixed(2)}% ｜ #4 ${Math.min(...dd4.map(d => d.dd)).toFixed(2)}%</text>
    <text x="8" y="${padT2 + 6}" fill="#94a3b8" font-size="10.5">0.0%</text>
    <text x="8" y="${H2 - padB2}" fill="#94a3b8" font-size="10.5">${minDd.toFixed(1)}%</text>
  </svg>`;
}

function fmtBookCell(bk, isStrict1m) {
  if (!bk) return '<span class="meta">-</span>';
  const st = bk.fill_status || 'pending';
  if (st === 'skipped_duplicate') {
    return `<span class="badge b-purple">去重跳过</span><div class="meta">${esc(bk.skip_reason || '同币已存在')}</div>`;
  }
  if (st === 'expired') {
    return `<span class="badge b-gray">已过期</span><div class="meta">30m未触价</div>`;
  }
  if (st === 'pending') {
    return `<span class="badge b-blue">挂单中</span>`;
  }
  const dMin = bk.fill_minus_signal_min;
  let dHtml = '-';
  if (dMin != null) {
    if (dMin < 0 && isStrict1m) dHtml = `<span class="badge b-red">${dMin}m ⚠️违规</span>`;
    else if (dMin < 0) dHtml = `<span class="badge b-amber">${dMin}m (15m重叠)</span>`;
    else dHtml = `<span class="badge b-green">+${dMin}m</span>`;
  }
  const fillTs = bk.filled_at ? esc(String(bk.filled_at).slice(5, 16)) : '-';
  if (bk.is_closed) {
    const net = Number(bk.net_pnl_after_all_fees || 0);
    const exTs = bk.exit_at ? esc(String(bk.exit_at).slice(5, 16)) : '-';
    const exCls = bk.exit_reason === 'TP' ? 'b-green' : 'b-red';
    return `<div><span class="badge ${exCls}">${esc(bk.exit_reason || '平仓')}</span> <b class="mono ${net >= 0 ? 'pos' : 'neg'}">${fmtMoney(net)}</b> ${dHtml}</div>
      <div class="meta mono">成 ${fillTs} → 平 ${exTs}</div>`;
  }
  return `<div><span class="badge b-amber">持仓中</span> ${dHtml}</div><div class="meta mono">成 ${fillTs}</div>`;
}

function toggleAlignDetail(sigId) {
  expandedAlignIds[sigId] = !expandedAlignIds[sigId];
  renderSignalAlignmentTable();
}

function setAlignViewMode(mode, btn) {
  alignViewMode = mode === 'dual' ? 'dual' : 'table';
  if (btn) {
    btn.parentElement.querySelectorAll('.fbtn').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
  }
  const tw = document.getElementById('alignTableWrap');
  const dw = document.getElementById('alignDualWrap');
  if (tw) tw.classList.toggle('hidden', alignViewMode !== 'table');
  if (dw) dw.classList.toggle('hidden', alignViewMode !== 'dual');
  renderSignalAlignmentTable();
}

function sortAlignBy(col) {
  if (alignSortCol === col) alignSortDir = alignSortDir === 'desc' ? 'asc' : 'desc';
  else { alignSortCol = col; alignSortDir = 'desc'; }
  renderSignalAlignmentTable();
}

function registerAlignDrawer(r) {
  const b15 = r.book_15m || {}, b1 = r.book_1m || {};
  const ctx = r.entry_ctx || {};
  const status = b15.is_closed ? `${b15.exit_reason || '已平仓'}` : (b15.fill_status || b1.fill_status || 'pending');
  return registerDrawerItem(`align_${r.signal_id}`, {
    kind: 't2_align', trackLabel: '2号路·#4/#6对照', badgeCls: 'b-amber',
    signalId: r.signal_id || '', symbol: r.symbol, side: r.sim6_side || r.sim4_side,
    status, signalPrice: Number(r.sim4_entry || 0), limitPrice: Number(r.sim6_limit || 0),
    offsetPct: r.offset_pct != null ? Number(r.offset_pct) : null,
    entry: Number(b15.fill_price || b1.fill_price || r.sim6_limit || 0),
    tp: b15.tp != null ? Number(b15.tp) : (b1.tp != null ? Number(b1.tp) : null),
    sl: b15.sl != null ? Number(b15.sl) : (b1.sl != null ? Number(b1.sl) : null),
    exit: b15.exit_price != null ? Number(b15.exit_price) : (b1.exit_price != null ? Number(b1.exit_price) : null),
    notional: Number(r.notional || 250), risk: Number(r.risk || 5),
    feeIn: Number(b15.fee_in ?? b1.fee_in ?? 0), feeOut: Number(b15.fee_out ?? b1.fee_out ?? 0),
    grossPnl: b15.gross_pnl != null ? Number(b15.gross_pnl) : null,
    netPnl: b15.net_pnl_after_all_fees != null ? Number(b15.net_pnl_after_all_fees) : (b1.net_pnl_after_all_fees != null ? Number(b1.net_pnl_after_all_fees) : null),
    signalTime: r.signal_time || '-', placedAt: r.placed_at || r.signal_time || '-', expiresAt: r.expires_at || '-',
    book15m: b15, book1m: b1,
    ctx: {
      universeRank: r.universe_rank, tier: r.tier || 'mid', mode: r.mode || 'normal',
      chg1h: ctx.chg_1h_pct ?? r.chg_1h_pct, chg15m: ctx.chg_15m_pct ?? r.chg_15m_pct,
      k1h: ctx.kline_1h_open_time || r.kline_1h_open_time, k15m: ctx.kline_15m_open_time || r.kline_15m_open_time,
      btc4h: ctx.btc_4h_pct ?? r.btc_4h_pct, btcTrend: ctx.btc_trend ?? r.btc_trend,
      corr48h: ctx.corr_48h ?? r.corr_48h, corrNote: ctx.corr_note || r.corr_note,
      atrPct: ctx.atr_pct ?? r.atr_pct, costPct: ctx.cost_pct ?? r.cost_pct, costRatio: ctx.cost_ratio ?? r.cost_ratio,
    },
    raw: r,
  });
}

function renderDualBookCompareCards(rows) {
  const dw = document.getElementById('alignDualWrap');
  if (!dw) return;
  if (!rows.length) {
    dw.innerHTML = '<div class="empty-state"><div class="es-icon">⚖️</div><div class="es-title">当前筛选下无对照信号</div><div class="es-sub">请放宽搜索条件或等待下一轮 15m 信号采集。</div></div>';
    return;
  }
  dw.innerHTML = `<div class="dual-cmp-grid">${rows.map(r => {
    const b15 = r.book_15m || {}, b1 = r.book_1m || {};
    const fillDiff = b15.fill_status !== b1.fill_status;
    const exitDiff = (b15.is_closed && b1.is_closed && b15.exit_reason !== b1.exit_reason);
    const pnl15 = b15.net_pnl_after_all_fees != null ? Number(b15.net_pnl_after_all_fees) : null;
    const pnl1 = b1.net_pnl_after_all_fees != null ? Number(b1.net_pnl_after_all_fees) : null;
    const pnlDiff = (pnl15 != null && pnl1 != null && Math.abs(pnl15 - pnl1) > 0.05);
    const hasDiff = fillDiff || exitDiff || pnlDiff;
    const dKey = registerAlignDrawer(r);
    const colHtml = (bk, label, badgeCls) => {
      const st = bk.fill_status || 'pending';
      const stTxt = st === 'filled' ? (bk.is_closed ? `已平(${bk.exit_reason || '-'})` : '持仓中') : (st === 'expired' ? '已过期' : (st === 'skipped_duplicate' ? '去重跳过' : '挂单中'));
      const pnl = bk.net_pnl_after_all_fees != null ? Number(bk.net_pnl_after_all_fees) : null;
      return `<div class="dual-side-col ${hasDiff ? 'is-diff' : ''}">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:4px;">
          <span class="badge ${badgeCls}">${label}</span>
          <b class="${st === 'filled' ? 'pos' : 'meta'}">${esc(stTxt)}</b>
        </div>
        <div class="meta mono">成交: ${esc(bk.filled_at ? String(bk.filled_at).slice(5, 16) : '-')}</div>
        <div class="meta mono">出场: ${esc(bk.exit_at ? String(bk.exit_at).slice(5, 16) : '-')} (${esc(bk.exit_reason || '-')})</div>
        <div style="margin-top:4px;font-weight:700;" class="mono ${pnl == null ? 'meta' : (pnl >= 0 ? 'pos' : 'neg')}">双费净盈亏: ${pnl != null ? fmtMoney(pnl) : '-'}</div>
      </div>`;
    };
    return `<div class="dual-cmp-card ${hasDiff ? 'has-diff' : ''}" onclick="openDetailDrawer('${esc(dKey)}')">
      <div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:6px;">
        <div style="display:flex;align-items:center;gap:6px;">
          <b class="mono">${esc(r.symbol)}</b>
          <span class="badge ${r.sim6_side === 'LONG' ? 'b-green' : 'b-red'}">${esc(r.sim6_side || r.sim4_side)}</span>
          ${renderSigIdChip(r.signal_id)}
        </div>
        <div>
          ${fillDiff ? '<span class="badge b-red">成交分歧</span>' : ''}
          ${exitDiff ? '<span class="badge b-red">出场分歧</span>' : ''}
          ${pnlDiff ? `<span class="badge b-amber">差 ${fmtMoney(pnl15 - pnl1)}</span>` : ''}
          ${!hasDiff ? '<span class="badge b-green">✅ 双账本一致</span>' : ''}
        </div>
      </div>
      <div class="meta mono" style="margin-top:4px;">信号 ${esc(String(r.signal_time || '').slice(5, 16))} · #4 @ ${fmtPx(r.sim4_entry)} → 挂单 ${fmtPx(r.sim6_limit)} (${r.offset_pct != null ? (Number(r.offset_pct) >= 0 ? '+' : '') + Number(r.offset_pct).toFixed(2) + '%' : '-'})</div>
      <div class="dual-cmp-cols">
        ${colHtml(b15, '15m主', 'b-amber')}
        ${colHtml(b1, '1m审计', 'b-green')}
      </div>
    </div>`;
  }).join('')}</div>`;
}

function renderSignalAlignmentTable() {
  const body = document.getElementById('alignBody');
  const tw = document.getElementById('alignTableWrap');
  const dw = document.getElementById('alignDualWrap');
  if (tw) tw.classList.toggle('hidden', alignViewMode !== 'table');
  if (dw) dw.classList.toggle('hidden', alignViewMode !== 'dual');

  let rows = (SIM.signal_alignment || []).slice();
  const mp = loadMuseCompareMap();

  const q = ((document.getElementById('alignSearch') || {}).value || '').trim().toUpperCase();
  const sideF = ((document.getElementById('alignSideSel') || {}).value || 'all');
  const rangeF = ((document.getElementById('alignRangeSel') || {}).value || 'all');
  const nowSec = Math.floor(Date.now() / 1000);

  if (q) rows = rows.filter(r => String(r.symbol || '').toUpperCase().includes(q) || String(r.signal_id || '').toUpperCase().includes(q));
  if (sideF !== 'all') rows = rows.filter(r => (r.sim6_side || r.sim4_side) === sideF || r.sim4_side === sideF);
  if (rangeF !== 'all') {
    const win = rangeF === '24h' ? 86400 : 604800;
    rows = rows.filter(r => {
      const ep = Number(r.signal_epoch || (parseUtcStrEpoch(String(r.signal_time || '').replace(' CST', '')) - 8 * 3600) || 0);
      return !ep || (nowSec - ep <= win);
    });
  }

  if (currentAlignFilter === 'signal_only') {
    rows = rows.filter(r => String(r.mode || '').startsWith('signal_only'));
  } else if (currentAlignFilter === 'filled') {
    rows = rows.filter(r => (r.book_15m && r.book_15m.fill_status === 'filled') || (r.book_1m && r.book_1m.fill_status === 'filled'));
  } else if (currentAlignFilter === 'pending') {
    rows = rows.filter(r => (r.book_15m && r.book_15m.fill_status === 'pending') || (r.book_1m && r.book_1m.fill_status === 'pending'));
  } else if (currentAlignFilter === 'skipped_dup') {
    rows = rows.filter(r => (r.book_15m && r.book_15m.fill_status === 'skipped_duplicate') || (r.book_1m && r.book_1m.fill_status === 'skipped_duplicate'));
  } else if (currentAlignFilter === 'expired') {
    rows = rows.filter(r => (r.book_15m && r.book_15m.fill_status === 'expired') || (r.book_1m && r.book_1m.fill_status === 'expired'));
  } else if (currentAlignFilter === 'diverge') {
    rows = rows.filter(r => {
      const b15 = r.book_15m || {}, b1 = r.book_1m || {};
      return b15.fill_status !== b1.fill_status || b15.exit_reason !== b1.exit_reason;
    });
  }

  // Sort
  const dir = alignSortDir === 'asc' ? 1 : -1;
  rows.sort((a, b) => {
    if (alignSortCol === 'symbol') return dir * String(a.symbol || '').localeCompare(String(b.symbol || ''));
    if (alignSortCol === 'offset_pct') return dir * ((Number(a.offset_pct) || 0) - (Number(b.offset_pct) || 0));
    if (alignSortCol === 'pnl_15m') {
      const pa = Number((a.book_15m && a.book_15m.net_pnl_after_all_fees) ?? -99999);
      const pb = Number((b.book_15m && b.book_15m.net_pnl_after_all_fees) ?? -99999);
      return dir * (pa - pb);
    }
    const ea = Number(a.signal_epoch || 0), eb = Number(b.signal_epoch || 0);
    return dir * (ea - eb);
  });

  if (dw) renderDualBookCompareCards(rows);
  if (!body) return;

  const modeBadge = m => {
    if (!m || m === 'normal') return '<span class="badge b-blue">normal</span>';
    return `<span class="badge b-amber">${esc(m)}</span>`;
  };

  body.innerHTML = rows.length ? rows.map(r => {
    const m = mp[r.signal_id];
    const b15 = r.book_15m || {};
    const b1 = r.book_1m || {};
    const diverge = b15.fill_status !== b1.fill_status || (b15.is_closed && b1.is_closed && b15.exit_reason !== b1.exit_reason);
    const tpSl15 = (b15.tp != null && b15.sl != null) ? `${fmtPx(b15.tp)} / ${fmtPx(b15.sl)}` : ((b1.tp != null && b1.sl != null) ? `${fmtPx(b1.tp)} / ${fmtPx(b1.sl)}` : '-');
    const offPct = r.offset_pct != null ? Number(r.offset_pct) : (r.sim4_entry > 0 ? (Number(r.sim6_limit) / Number(r.sim4_entry) - 1) * 100 : 0);
    const offOk = r.offset_valid !== false && Math.abs(Math.abs(offPct) - 1.0) <= 0.01;
    const offHtml = offOk
      ? `<span class="badge b-green">${offPct >= 0 ? '+' : ''}${offPct.toFixed(2)}%</span>`
      : `<span class="badge b-red">${offPct >= 0 ? '+' : ''}${offPct.toFixed(2)}% ⚠️参数异常</span>`;
    const rankTxt = r.universe_rank != null ? `#${r.universe_rank}` : '-';
    const museTxt = m && m.status
      ? `<span>${esc(m.status)}${m.pnl != null ? ' ' + fmtMoney(m.pnl) : ''}</span>`
      : '<span class="meta">点击录入</span>';
    let cmpBadge = '<span class="meta">待填</span>';
    if (m && m.status) {
      const t = String(m.status);
      const mFilled = t.includes('成') || t.includes('平') || t.includes('持');
      const b15Filled = b15.fill_status === 'filled';
      const stDiff = (t.includes('过') && b15Filled) || (mFilled && b15.fill_status === 'expired');
      const pnlDiff = (m.pnl != null && b15.net_pnl_after_all_fees != null && Math.abs(Number(m.pnl) - Number(b15.net_pnl_after_all_fees)) > 0.35);
      cmpBadge = (stDiff || pnlDiff)
        ? `<span class="badge b-red">⚠️ 差异${stDiff ? '(状态)' : '(净盈亏)'}</span>`
        : '<span class="badge b-green">✅ 一致</span>';
    }
    const dKey = registerAlignDrawer(r);

    return `<tr class="clickable ${(diverge || !offOk) ? 'row-diff' : ''}" onclick="openDetailDrawer('${esc(dKey)}')" title="点击打开详情抽屉与双账本对照">
      <td>${renderSigIdChip(r.signal_id)}</td>
      <td class="mono">${esc(String(r.signal_time || '').slice(5, 16))}</td>
      <td class="mono"><span class="badge b-gray">${rankTxt}</span> <span class="sym-link" onclick="event.stopPropagation();openChart('${esc(r.symbol)}')">${esc(r.symbol)}</span></td>
      <td><span class="badge ${r.sim4_side === 'LONG' ? 'b-green' : 'b-red'}">${esc(r.sim4_side)}</span> <span class="mono">${fmtPx(r.sim4_entry)}</span></td>
      <td>${modeBadge(r.mode)}</td>
      <td class="mono">${esc(r.sim6_side)} @ ${fmtPx(r.sim6_limit)}</td>
      <td>${offHtml}</td>
      <td>${fmtBookCell(b15, false)}</td>
      <td>${fmtBookCell(b1, true)}</td>
      <td class="mono">${tpSl15}</td>
      <td style="cursor:pointer;" onclick="event.stopPropagation();editMuseRow('${esc(r.signal_id)}')" title="点击编辑 Muse 侧结果">${museTxt}</td>
      <td>${cmpBadge}</td>
    </tr>`;
  }).join('') : '<tr><td colspan="12" style="color:var(--muted);text-align:center;padding:18px;">当前筛选下暂无 #4 信号记录（v3.7 启用后每 15 分钟自动采集）</td></tr>';
}

function exportAlignmentCSV() {
  const rows = SIM.signal_alignment || [];
  const mp = loadMuseCompareMap();
  const header = ['signal_id,signal_time,symbol,universe_rank,sim4_side,sim4_entry,mode,tier,is_extra,chg_1h_pct,chg_15m_pct,kline_1h_open_time,kline_15m_open_time,btc_4h_pct,corr_48h,cost_ratio,sim6_side,sim6_limit,offset_pct,offset_valid,placed_at,expires_at,fill_model,fill_status,skip_reason,filled_at,fill_kline_open_time,fill_minus_signal_min,tp,sl,exit_at,exit_kline_open_time,exit_price,exit_reason,fee_in,fee_out,gross_pnl,pnl_after_exit_fee,net_pnl_after_all_fees,muse_status,muse_pnl'];
  rows.forEach(r => {
    const m = mp[r.signal_id] || {};
    [['15m_touch', r.book_15m || {}], ['strict_1m', r.book_1m || {}]].forEach(([fm, b]) => {
      header.push([
        r.signal_id, r.signal_time, r.symbol, r.universe_rank ?? '', r.sim4_side, r.sim4_entry, r.mode || 'normal',
        r.tier || '', r.is_extra ? '1' : '0', r.chg_1h_pct ?? '', r.chg_15m_pct ?? '',
        r.kline_1h_open_time || '', r.kline_15m_open_time || '',
        r.btc_4h_pct ?? '', r.corr_48h ?? '', r.cost_ratio ?? '',
        r.sim6_side, r.sim6_limit, r.offset_pct ?? '', r.offset_valid !== false ? '1' : '0',
        r.placed_at || r.signal_time, r.expires_at || '',
        fm, b.fill_status || '', (b.skip_reason || '').replace(/,/g, ' '), b.filled_at || '',
        b.fill_kline_open_time || '', b.fill_minus_signal_min ?? '', b.tp ?? '', b.sl ?? '',
        b.exit_at || '', b.exit_kline_open_time || '', b.exit_price ?? '',
        b.exit_reason || '', b.fee_in ?? '', b.fee_out ?? '', b.gross_pnl ?? '',
        b.pnl_after_exit_fee ?? '', b.net_pnl_after_all_fees ?? '',
        (m.status || '').replace(/,/g, ' '), m.pnl ?? ''
      ].join(','));
    });
  });
  downloadFile('sim6_v37_signal_alignment.csv', header.join('\n'), 'text/csv;charset=utf-8;');
}

function exportSim6RawJSON() {
  const bundle = {
    exported_at: new Date().toISOString(),
    ledger_version: SIM.ledger_version,
    metrics_15m: SIM.metrics_15m,
    metrics_1m: SIM.metrics_1m,
    pool_snapshot_time: SIM.pool_snapshot_time,
    pool_snapshot: SIM.pool_snapshot,
    signal_alignment: SIM.signal_alignment,
    pending_15m: (SIM.state && SIM.state.sim6_15m && SIM.state.sim6_15m.pending_orders) || [],
    pending_1m: (SIM.state && SIM.state.sim6_1m && SIM.state.sim6_1m.pending_orders) || [],
    positions_15m: (SIM.state && SIM.state.sim6_15m && SIM.state.sim6_15m.positions) || {},
    positions_1m: (SIM.state && SIM.state.sim6_1m && SIM.state.sim6_1m.positions) || {},
    positions_sim4: (SIM.state && SIM.state.sim4 && SIM.state.sim4.positions) || {},
    trades_15m: SIM.trades_15m || [],
    trades_1m: SIM.trades_1m || [],
    trades_sim4: SIM.trades_sim4 || [],
    legacy_v36: SIM.legacy_v36 || null,
    events: (SIM.state && SIM.state.recent_events) || [],
  };
  downloadFile('sim6_v37_dual_book_snapshot.json', JSON.stringify(bundle, null, 2), 'application/json;charset=utf-8;');
}

function exportClosedTradesCSV() {
  const trs = SIM.trades || [];
  const t1 = D.trades || [];
  const lines = ['book,fill_model,closed_at,symbol,side,entry,exit,net_pnl_after_all_fees,fee_in,fee_out,risk,r_multiple,hold_min,mfe_pct,mae_pct,reason'];
  t1.forEach(t => lines.push(['track1_' + t.market, 'daily', t.closed_at, t.symbol, t.side, t.entry_price, t.exit_price, t.net_pnl, '', '', t.planned_risk || '', t.r_multiple || '', '', '', '', t.exit_reason || ''].join(',')));
  trs.forEach(t => lines.push([t.book, t.fill_model || '', t.closed_at, t.symbol, t.side, t.entry, t.exit, t.net_pnl_after_all_fees ?? t.pnl, t.fee_in ?? '', t.fee_out ?? '', t.risk || '', t.r_multiple ?? '', t.hold_min || '', t.mfe_pct ?? '', t.mae_pct ?? '', t.reason || ''].join(',')));
  downloadFile('dual_track_closed_trades.csv', lines.join('\n'), 'text/csv;charset=utf-8;');
}

function exportClosedTradesJSON() {
  downloadFile('dual_track_closed_trades.json', JSON.stringify({ track1: D.trades || [], track2_v37: SIM.trades || [], legacy_v36: (SIM.legacy_v36 && SIM.legacy_v36.trades) || [] }, null, 2), 'application/json;charset=utf-8;');
}

function renderTrack2Breakdowns() {
  const host = document.getElementById('sim6BdGrid');
  if (!host) return;
  const bd = (currentBdBook === '1m' ? SIM.breakdowns_1m : SIM.breakdowns_15m) || { by_side: { LONG: {}, SHORT: {} }, by_symbol: [], hold_buckets: {}, mfe_mae: {} };
  const lbl = currentBdBook === '1m' ? '1m 审计账本' : '15m 主账本';
  host.innerHTML = `
    <div class="card">
      <div class="card-title"><span>🧭 多 / 空拆分（${lbl}）</span></div>
      <div class="kv-row"><span><b>LONG</b> (${bd.by_side.LONG.n || 0}笔)</span><span class="mono">${bd.by_side.LONG.win_rate_pct || 0}% · <b class="${(bd.by_side.LONG.net_pnl || 0) >= 0 ? 'pos' : 'neg'}">${fmtMoney(bd.by_side.LONG.net_pnl || 0)}</b></span></div>
      <div class="kv-row"><span><b>SHORT</b> (${bd.by_side.SHORT.n || 0}笔)</span><span class="mono">${bd.by_side.SHORT.win_rate_pct || 0}% · <b class="${(bd.by_side.SHORT.net_pnl || 0) >= 0 ? 'pos' : 'neg'}">${fmtMoney(bd.by_side.SHORT.net_pnl || 0)}</b></span></div>
      <div class="meta" style="margin-top:6px;">多均 MFE +${bd.by_side.LONG.avg_mfe || 0}% / 空均 MFE +${bd.by_side.SHORT.avg_mfe || 0}%</div>
    </div>
    <div class="card">
      <div class="card-title"><span>🎯 MFE / MAE 分布（${lbl}）</span></div>
      <div class="kv-row"><span>最大有利 MFE</span><span class="mono">均 +${bd.mfe_mae.avg_mfe || 0}% · 中位 +${bd.mfe_mae.median_mfe || 0}%</span></div>
      <div class="kv-row"><span>MAE（整根极值）</span><span class="mono">均 ${bd.mfe_mae.avg_mae || 0}% · 中位 ${bd.mfe_mae.median_mae || 0}%</span></div>
      <div class="kv-row"><span>MAE（SL -2% 截断）</span><span class="mono">均 ${bd.mfe_mae.avg_mae_capped || 0}% · ≥1.5%: <b>${bd.mfe_mae.pct_mfe_ge_1_5 || 0}%</b></span></div>
    </div>
    <div class="card">
      <div class="card-title"><span>⏱️ 持仓时长分布</span><span class="meta">均 ${bd.avg_hold_min || 0}m</span></div>
      <div class="kv-row"><span>&lt;30 分钟</span><span class="mono">${bd.hold_buckets['<30m'] || 0} 笔</span></div>
      <div class="kv-row"><span>30–120 分钟</span><span class="mono">${bd.hold_buckets['30-120m'] || 0} 笔</span></div>
      <div class="kv-row"><span>2–6 小时 / &gt;6 小时</span><span class="mono">${bd.hold_buckets['2-6h'] || 0} / ${bd.hold_buckets['>6h'] || 0} 笔</span></div>
    </div>
    <div class="card">
      <div class="card-title"><span>🪙 按标的拆分（Top）</span></div>
      ${(bd.by_symbol || []).length
        ? bd.by_symbol.slice(0, 4).map(s => `<div class="kv-row"><span class="mono"><b>${esc(s.symbol)}</b> (${s.wins}W/${s.losses}L)</span><span class="mono ${s.net_pnl >= 0 ? 'pos' : 'neg'}">${fmtMoney(s.net_pnl)}</span></div>`).join('')
        : '<div class="meta" style="padding:10px 0;">暂无已平仓样本</div>'}
    </div>`;
}

function renderDualBookCard(m, title, scopeTag, accentClass, isStrict1m) {
  const wrGood = m.closed_sample > 0 && m.win_rate_pct >= m.breakeven_wr_pct;
  const wrBadge = m.closed_sample === 0
    ? '<span class="badge b-gray">待积累样本</span>'
    : (wrGood ? '<span class="badge b-green">≥ 58.6% 平衡线</span>' : '<span class="badge b-red">&lt; 58.6% 平衡线</span>');
  const ciText = (m.ci95_low != null && m.ci95_high != null)
    ? `95% CI [${fmtMoney(m.ci95_low)}, ${fmtMoney(m.ci95_high)}]`
    : '≥2 笔估算区间';
  const auditBadge = isStrict1m
    ? `<span class="badge ${m.lookahead_violations === 0 ? 'b-green' : 'b-red'}">前视检查 ${m.lookahead_violations === 0 ? '0 违规' : m.lookahead_violations + ' 违规'}</span>`
    : `<span class="badge b-amber">15m重叠 ${m.pre_signal_15m_bars || 0} 笔 · 出场早于成交 ${m.exit_before_fill_violations || 0}</span>`;
  const progColor = isStrict1m ? '#10b981' : '#f59e0b';

  return `<div class="card ${accentClass}">
    <div class="section-h" style="margin-bottom:6px;">
      <span>${title}</span>
      <div class="filter-row">
        <span class="badge b-gray">${scopeTag}</span>
        ${auditBadge}
      </div>
    </div>
    <div class="sub" style="margin-top:0;margin-bottom:4px;">
      <span>已平仓进度：<b>${m.closed_sample} / ${m.target_trades} 笔</b>（${m.closed_progress_pct}%）</span>
      <span>${m.closed_sample < 100 ? '⚠️ 小样本 &lt;100 仅供参考' : '✅ 达评判线'}</span>
    </div>
    <div class="prog-track" style="margin-top:4px;margin-bottom:10px;"><div class="prog-fill" style="width:${Math.max(2, m.closed_progress_pct)}%;background:${progColor};"></div></div>
    <div class="grid-2" style="margin-bottom:8px;gap:8px;">
      <div>
        <div class="meta">胜率（${m.wins}W / ${m.losses}L）</div>
        <div class="big" style="font-size:24px;">${m.win_rate_pct}% ${wrBadge}</div>
        <div class="meta">盈亏平衡线 58.6% ｜ 盈亏比 ${m.rr_ratio}</div>
      </div>
      <div>
        <div class="meta">扣双边费净盈亏</div>
        <div class="big ${m.net_pnl > 0 ? 'pos' : (m.net_pnl < 0 ? 'neg' : '')}" style="font-size:24px;">${fmtMoney(m.net_pnl)}</div>
        <div class="meta">期望 ${fmtMoney(m.expectancy_u)}/笔 ｜ PF <b>${m.profit_factor}</b></div>
      </div>
    </div>
    <div class="kv-row"><span>挂 / 成 / 过 / 去重跳过</span><span class="mono"><b>${m.orders_placed}</b> / ${m.orders_filled} / ${m.orders_expired} / ${m.orders_skipped_dup}（成 ${m.fill_rate_pct}% · 过 ${m.expired_rate_pct}%）</span></div>
    <div class="kv-row"><span>账户净值 / 在途持仓 / 待成交</span><span class="mono"><b>$${m.mtm_eq.toFixed(2)}</b> ｜ 持仓 ${m.open_now} ｜ 挂单 ${m.pending_now} ｜ 浮盈 ${fmtMoney(m.open_upnl)}</span></div>
    <div class="kv-row"><span>最大回撤（已实现双费）</span><span class="mono">${fmtMoney(m.max_drawdown_u)} (${m.max_drawdown_pct.toFixed(2)}%) ｜ ${ciText}</span></div>
    <div class="kv-row"><span>净值勾稽（7项完整拆解）</span><span class="mono"><span class="badge ${Math.abs(m.reconcile_diff) <= 0.02 ? 'b-green' : 'b-red'}">差 ${fmtMoney(m.reconcile_diff)}</span></span></div>
    <div class="meta" style="line-height:1.55;padding:4px 0 2px;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;">
      初始 $${m.init_eq.toFixed(2)} + 已平毛利 ${fmtMoney(m.gross_pnl_closed || 0)} - 已平入费 $${Number(m.fee_in_closed || 0).toFixed(2)} - 已平出费 $${Number(m.fee_out_closed || 0).toFixed(2)} - 在途入费 $${Number(m.fee_in_open || 0).toFixed(2)} + 浮盈 ${fmtMoney(m.open_upnl || 0)} - 资金费 $${Number(m.funding_closed || 0).toFixed(2)} = <b>$${m.mtm_eq.toFixed(2)}</b><br/>
      注：pending 挂单不冻结保证金、未成交不扣费；v3.7 干净重启于 $1,400.00（未结转旧账本）。
    </div>
  </div>`;
}

function renderTrack2() {
  const el = document.getElementById('sim6Container');
  if (!SIM.available || !SIM.state || !SIM.metrics_15m || !SIM.metrics_1m) {
    el.innerHTML = `<div class="card"><div class="section-h">⚡ 2号路 · Muse #4/#6 v3.7 双账本</div>
      <div style="color:var(--muted);padding:16px 0;">尚未检测到 v3.7 双账本状态文件。</div></div>`;
    return;
  }

  const st = SIM.state;
  const m15 = SIM.metrics_15m;
  const m1 = SIM.metrics_1m;
  const s15 = st.sim6_15m || {};
  const s1 = st.sim6_1m || {};
  const s4 = st.sim4 || {};
  const bctx = st.btc_ctx || {};
  const t2Age = getTrack2AgeMin();
  const freshBadge = delayBadgeHtml(t2Age, String(st.last_updated || '').slice(5, 16));
  const btcBadge = bctx.trend === 'UP'
    ? `<span class="badge b-green">BTC 4h ${bctx.chg_4h >= 0 ? '+' : ''}${bctx.chg_4h}% (上升)</span>`
    : (bctx.trend === 'DOWN'
      ? `<span class="badge b-red">BTC 4h ${bctx.chg_4h}% (下降)</span>`
      : `<span class="badge b-gray">BTC 4h ${bctx.chg_4h >= 0 ? '+' : ''}${bctx.chg_4h || 0}% (无趋势)</span>`);
  const s4Mode = st.sim4_mode || 'normal';
  const latestSig = (SIM.signal_alignment && SIM.signal_alignment[0]) ? SIM.signal_alignment[0].signal_time : '暂无';

  // Pending orders across both #6 books evaluated against REAL CURRENT WALL-CLOCK TIME (never claim "均未过期" if past expires_epoch!)
  const nowWallEp = Math.floor(Date.now() / 1000);
  const allPendsRaw = [
    ...(s15.pending_orders || []).map(o => ({ ...o, _bk: '15m主', _bkKey: 'sim6_15m', _cls: 'b-amber' })),
    ...(s1.pending_orders || []).map(o => ({ ...o, _bk: '1m审计', _bkKey: 'sim6_1m', _cls: 'b-green' })),
  ];
  const liveExpiredCount = allPendsRaw.filter(o => Number(o.expires_epoch || 0) <= nowWallEp).length;
  const liveActiveCount = allPendsRaw.length - liveExpiredCount;

  let pendHtml = '';
  if (!allPendsRaw.length) {
    pendHtml = `<div class="collapsed-bar"><span>⏳ #6 双账本当前均无待成交挂单（等待 #4 新信号自动镜像 1% 反向限价单）</span><span class="meta">数据 ${esc(st.last_updated)} ｜ 有效期 30 分钟</span></div>`;
  } else {
    const pendHeaderTxt = (liveExpiredCount > 0 && liveActiveCount === 0)
      ? `⏳ #6 挂单状态：当前 0 笔有效（${liveExpiredCount} 笔已超 30m 有效期，待下轮云端核销）`
      : (liveExpiredCount > 0
        ? `⏳ #6 挂单状态：有效 ${liveActiveCount} 笔 · 已过期待核销 ${liveExpiredCount} 笔`
        : `⏳ #6 当前有效反向限价挂单（共 ${liveActiveCount} 笔 · 实时校验均未过期）`);

    const pendCards = allPendsRaw.map((o, idx) => {
      const expEp = Number(o.expires_epoch || 0);
      const placedEp = Number(o.placed_epoch || (expEp - 1800));
      const winSec = Math.max(60, expEp - placedEp);
      const rem = expEp - nowWallEp;
      const isExp = rem <= 0;
      const urgent = !isExp && rem <= 300;
      const lp = Number(o.last_price || o.signal_entry || 0);
      const lim = Number(o.limit || 0);
      const distPct = (lp > 0 && lim > 0) ? Math.abs(lim - lp) / lp * 100 : null;
      const offP = o.offset_pct != null ? Number(o.offset_pct) : (Number(o.signal_entry) > 0 ? (lim / Number(o.signal_entry) - 1) * 100 : 0);
      const pctLeft = isExp ? 100 : Math.min(100, Math.max(2, (rem / winSec) * 100));
      const barColor = isExp ? '#ef4444' : (urgent ? '#ef4444' : (rem <= 600 ? '#f59e0b' : '#10b981'));
      const pad = n => String(n).padStart(2, '0');
      const badgeTxt = isExp
        ? '🔴 已过期（待云端核销）'
        : `⏱ 剩 ${pad(Math.floor(rem / 60))}:${pad(rem % 60)}`;
      const statusTxt = isExp
        ? `已超过 30m 有效期 ${Math.max(1, Math.round(Math.abs(rem) / 60))} 分钟，待下轮云端核销`
        : `实时倒计时剩余 ${Math.floor(rem / 60)}m ${rem % 60}s（有效期内）`;

      const dKey = registerDrawerItem(`pend_${o._bkKey}_${o.symbol}_${o.signal_id || idx}`, {
        kind: 't2_pend', trackLabel: `2号路·${o._bk}挂单`, badgeCls: o._cls,
        signalId: o.signal_id || '', symbol: o.symbol, side: o.side,
        status: isExp ? '已过期(待核销)' : '挂单等待成交',
        signalPrice: Number(o.signal_entry || 0), limitPrice: lim, last: lp, offsetPct: offP,
        tp: o.tp != null ? Number(o.tp) : null, sl: o.sl != null ? Number(o.sl) : null,
        notional: Number(o.notional || 0), risk: Number(o.risk || 5),
        placedAt: o.placed_at || '-', expiresAt: o.expires_at || '-',
        ctx: { tier: o.tier || 'mid', mode: o.mode || 'normal', distPct: distPct != null ? distPct.toFixed(2) + '%' : '-' },
        raw: o,
      });

      return `<div class="pend-card ${isExp ? 'is-expired' : (urgent ? 'is-urgent' : '')}" data-expires-epoch="${expEp}" data-window-sec="${winSec}" onclick="openDetailDrawer('${esc(dKey)}')">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;">
          <div style="display:flex;align-items:center;gap:6px;">
            <b class="mono" style="font-size:14px;">${esc(o.symbol)}</b>
            <span class="badge ${o._cls}">${o._bk}</span>
            <span class="badge ${o.side === 'LONG' ? 'b-green' : 'b-red'}">反向 ${o.side}</span>
          </div>
          <span class="badge ${isExp || urgent ? 'b-red' : 'b-amber'} js-pend-badge">${badgeTxt}</span>
        </div>
        <div style="display:flex;justify-content:space-between;align-items:center;margin-top:8px;font-size:12.3px;" class="mono">
          <span>限价 <b>${fmtPx(lim)}</b> <span class="badge b-green" style="font-size:10px;">${offP >= 0 ? '+' : ''}${offP.toFixed(2)}%</span></span>
          <span class="${distPct != null && distPct < 0.35 ? 'pos' : 'warn'}">${distPct != null ? `距成交 ${distPct.toFixed(2)}%` : '现价待更新'}</span>
        </div>
        <div class="meta mono" style="margin-top:3px;">快照现价 ${lp > 0 ? fmtPx(lp) : '-'} ｜ 名义 $${Number(o.notional || 0).toFixed(0)} (${esc(o.tier || 'mid')})</div>
        <div class="pend-prog-track"><div class="pend-prog-fill js-pend-bar" style="width:${pctLeft.toFixed(1)}%;background:${barColor};"></div></div>
        <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;">
          <span class="meta ${isExp ? 'neg' : ''} js-pend-txt">${statusTxt}</span>
          ${renderSigIdChip(o.signal_id)}
        </div>
      </div>`;
    }).join('');

    pendHtml = `<div class="card" style="margin-bottom:14px;">
      <div class="section-h">
        <span id="pendHeaderTitle">${pendHeaderTxt}</span>
        <span class="meta">快照 ${esc(st.last_updated)} ｜ 按浏览器实时时间判定过期</span>
      </div>
      <div class="pend-grid">${pendCards}</div>
    </div>`;
  }

  // Strictly separated Open Positions: Table A (#6) vs Table B (#4)
  const buildPosRow = (p, bkKey, bkLabel, bkBadge) => {
    const mult = p.side === 'LONG' ? 1 : -1;
    const upnl = p.entry > 0 ? p.notional * mult * (p.last_price - p.entry) / p.entry : 0;
    const pxTs = p.price_updated_at ? String(p.price_updated_at).slice(11, 16) + ' CST' : '-';
    const dKey = `t2pos_${bkKey}_${p.symbol}_${p.signal_id || ''}`;
    return `<tr class="clickable" onclick="openDetailDrawer('${esc(dKey)}')" title="点击打开详情抽屉">
      <td class="mono"><span class="sym-link" onclick="event.stopPropagation();openChart('${esc(p.symbol)}')">📈 ${esc(p.symbol)}</span></td>
      <td><span class="badge ${bkBadge}">${bkLabel}</span></td>
      <td><span class="badge ${p.side === 'LONG' ? 'b-green' : 'b-red'}">${p.side}</span></td>
      <td class="mono">${fmtPx(p.entry)}</td>
      <td class="mono">${fmtPx(p.last_price)}</td>
      <td class="mono meta">${esc(pxTs)}</td>
      <td class="mono pos">${fmtPx(p.tp)}</td>
      <td class="mono neg">${fmtPx(p.sl)}</td>
      <td class="mono">$${Number(p.notional || 0).toFixed(0)}</td>
      <td class="mono ${upnl >= 0 ? 'pos' : 'neg'}"><b>${fmtMoney(upnl)}</b></td>
      <td class="mono">${esc(p.opened_at)}</td>
    </tr>`;
  };
  const pos6Rows = [
    ...Object.values(s15.positions || {}).map(p => buildPosRow(p, 'sim6_15m', '15m主', 'b-amber')),
    ...Object.values(s1.positions || {}).map(p => buildPosRow(p, 'sim6_1m', '1m审计', 'b-green')),
  ];
  const pos4Rows = Object.values(s4.positions || {}).map(p => buildPosRow(p, 'sim4', '#4信号源', 'b-blue'));
  const eq4 = (s4.equity_curve && s4.equity_curve.length) ? s4.equity_curve[s4.equity_curve.length - 1].eq : (s4.cash || 1400);
  const s4st = s4.stats || {};

  // Dynamic 40-coin universe snapshot chips
  const poolMeta = SIM.pool_snapshot_meta || (SIM.pool_snapshot || []).map(sym => ({ symbol: sym, tier: 'mid', is_extra: false }));
  const poolChips = poolMeta.map((p, idx) => {
    const cls = p.is_extra ? 'is-extra' : (p.tier === 'wild' ? 'is-wild' : (p.tier === 'major' ? 'is-major' : ''));
    const tag = p.is_extra ? '免门' : (p.tier === 'wild' ? 'wild' : (p.tier === 'major' ? 'maj' : ''));
    return `<span class="pool-chip ${cls}" title="24h成交额约 $${Math.round((p.quote_volume || 0) / 1e6)}M">#${idx + 1} ${esc(p.symbol)}${tag ? ` <i>${tag}</i>` : ''}</span>`;
  }).join('');

  // Archived legacy v3.6 section (Checklist Item 5: 3 cards Raw / Clean / Isolated + changelog)
  const leg = SIM.legacy_v36 || { available: false };
  let legacyHtml = '';
  if (leg.available) {
    const iso = leg.isolated_stats || { n: 0, wins: 0, losses: 0, win_rate_pct: 0, pnl_exit_fee: 0, net_pnl_dual: 0, expectancy_dual: 0, pf_dual: 0 };
    const laRows = (leg.isolated_lookahead || []).map(x => `
      <div class="kv-row">
        <span class="mono"><b>${esc(x.symbol)}</b> (<code>${esc(x.signal_id || '')}</code>) · 信号 ${esc(String(x.signal_time || '').slice(5, 16))} → 成交 ${esc(String(x.fill_time || '').slice(5, 16))} (<span class="neg">${x.delta_min}m</span>)</span>
        <span class="mono">${esc(x.status)} ${esc(x.exit_reason || '')} ｜ 出场费口径 ${x.pnl_exit_fee != null ? fmtMoney(x.pnl_exit_fee) : '-'} ｜ 双费 ${x.net_pnl_dual != null ? fmtMoney(x.net_pnl_dual) : '-'}</span>
      </div>`).join('');
    const clItems = (leg.reconcile_changelog || []).map(line => `<li>${esc(line)}</li>`).join('');
    const legTradeRows = (leg.trades || []).map(t => {
      const dual = Number(t.net_pnl_after_all_fees != null ? t.net_pnl_after_all_fees : (Number(t.pnl || 0) - Number(t.fee_in || 0)));
      return `<tr>
        <td class="mono">${esc(t.symbol)}</td>
        <td class="mono">${esc(String(t.opened_at || '').slice(5, 16))}</td>
        <td class="mono">${esc(String(t.closed_at || '').slice(5, 16))}</td>
        <td><span class="badge ${t.side === 'LONG' ? 'b-green' : 'b-red'}">${esc(t.side)}</span></td>
        <td class="mono">${fmtPx(t.entry)} → ${fmtPx(t.exit)}</td>
        <td>${esc(t.reason || '')}</td>
        <td class="mono ${Number(t.pnl || 0) >= 0 ? 'pos' : 'neg'}">${fmtMoney(t.pnl || 0)}</td>
        <td class="mono ${dual >= 0 ? 'pos' : 'neg'}"><b>${fmtMoney(dual)}</b></td>
      </tr>`;
    }).join('');
    const card3 = (title, badgeCls, stObj) => `<div class="card" style="background:var(--panel-2);padding:10px 12px;">
      <div class="card-title"><span>${title}</span><span class="badge ${badgeCls}">${stObj.n} 笔</span></div>
      <div class="mono" style="font-size:13px;"><b>${stObj.wins}W / ${stObj.losses}L (${stObj.win_rate_pct}%)</b></div>
      <div class="meta">仅扣出场费：<b>${fmtMoney(stObj.pnl_exit_fee)}</b> (PF ${stObj.pf_exit_fee})</div>
      <div class="meta">扣双边费净额：<b>${fmtMoney(stObj.net_pnl_dual)}</b> (期望 ${fmtMoney(stObj.expectancy_dual)}, PF ${stObj.pf_dual})</div>
    </div>`;
    legacyHtml = `<div class="legacy-box">
      <div class="section-h" style="margin-bottom:6px;">
        <span>📦 旧账本归档：v3.6 历史样本（已只读隔离，不计入 v3.7）</span>
        <div class="filter-row">
          <span class="badge b-gray">快照 ${esc(leg.last_updated || '')} · #${leg.cycles || 0}</span>
          <button class="btn btn-sm" id="legacyToggleBtn" onclick="toggleLegacyTrades()">展开全部 v3.6 历史交易</button>
        </div>
      </div>
      <div class="meta" style="margin-bottom:8px;">归档文件：<code>state/sim46_legacy_v36.json</code> &amp; <code>state/sim46_trades_legacy_v36.jsonl</code> ｜ ${esc(leg.original_eval_note || '')}</div>
      <div class="grid-3" style="gap:10px;margin-bottom:8px;">
        ${card3(`原始全量（挂${leg.orders_placed}/成${leg.orders_filled}/过${leg.orders_expired}）`, 'b-gray', leg.raw)}
        ${card3('洁净样本（剔除前视单）', 'b-amber', leg.clean)}
        ${card3('隔离样本（历史前视）', 'b-red', iso)}
      </div>
      <div class="callout" style="margin-bottom:8px;padding:10px 12px;">
        <b>🧾 口径变更记录（逐笔可追溯，无重复记账）</b>
        <ul>${clItems}</ul>
      </div>
      ${laRows ? `<div style="margin-bottom:6px;"><div class="meta" style="color:#fca5a5;margin-bottom:3px;"><b>已隔离的历史前视单明细：</b></div>${laRows}</div>` : ''}
      <div id="legacyV36TradesWrap" class="hidden tbl-wrap" style="margin-top:8px;">
        <table>
          <thead><tr><th>标的</th><th>成交时间</th><th>平仓时间</th><th>方向</th><th>入→出</th><th>原因</th><th>出场费盈亏</th><th>扣双费净盈亏</th></tr></thead>
          <tbody>${legTradeRows}</tbody>
        </table>
      </div>
    </div>`;
  }

  const div = SIM.divergence || { filled_15m_not_1m_count: 0, filled_1m_not_15m_count: 0, both_filled_diff_exit_count: 0, total_divergent_count: 0, net_pnl_diff_15m_minus_1m: 0, divergent_rows: [] };
  const divHtml = `<div class="card" style="margin-bottom:14px;">
    <div class="section-h">
      <span>🔬 15m 主账本 vs 1m 审计账本 独立判定与不一致明细</span>
      <span class="badge ${div.total_divergent_count > 0 ? 'b-amber' : 'b-gray'}">共 ${div.total_divergent_count} 笔分歧 ｜ 双费净差额 ${fmtMoney(div.net_pnl_diff_15m_minus_1m)}</span>
    </div>
    <div class="grid-4" style="margin-bottom:${div.divergent_rows.length ? '10px' : '0'};gap:8px;">
      <div class="kv-row"><span>15m 成交但 1m 未成</span><b class="mono">${div.filled_15m_not_1m_count}</b></div>
      <div class="kv-row"><span>1m 成交但 15m 未成</span><b class="mono">${div.filled_1m_not_15m_count}</b></div>
      <div class="kv-row"><span>双成但出场原因不同</span><b class="mono">${div.both_filled_diff_exit_count}</b></div>
      <div class="kv-row"><span>独立判定说明</span><span class="meta">同一 signal_id，各自拉取 K 线</span></div>
    </div>
    ${div.divergent_rows.length ? `<div class="tbl-wrap"><table>
      <thead><tr><th>signal_id</th><th>标的</th><th>信号时间</th><th>差异原因</th><th>15m 净盈亏</th><th>1m 净盈亏</th></tr></thead>
      <tbody>${div.divergent_rows.map(d => `<tr><td class="mono">${esc(d.signal_id)}</td><td class="mono">${esc(d.symbol)}</td><td class="mono">${esc(String(d.signal_time || '').slice(5, 16))}</td><td>${esc(d.reason)}</td><td class="mono">${d.pnl_15m != null ? fmtMoney(d.pnl_15m) : '-'}</td><td class="mono">${d.pnl_1m != null ? fmtMoney(d.pnl_1m) : '-'}</td></tr>`).join('')}</tbody>
    </table></div>` : '<div class="meta">当前两本账本均独立拉取各自 K 线路径；暂无已成交分歧样本，待成交平仓后自动列出每一笔差异。</div>'}
  </div>`;

  const evs = (st.recent_events || []).slice().reverse().slice(0, 24);
  const changelog = SIM.param_changelog || [];

  el.innerHTML = `
    <!-- v3.7 Version & Alignment Header -->
    <div class="card card-amber" style="margin-bottom:14px;">
      <div class="section-h" style="margin-bottom:4px;">
        <span>⚡ Muse #4 / #6 对齐实验 — <code>${esc(SIM.ledger_version || 'v3.7')}</code> 双账本并行（绝不混算）</span>
        <div class="filter-row">
          ${btcBadge}
          <span class="badge b-blue">动态池 ${st.pool_size || 0} 币</span>
          <span class="badge b-purple">#4模式: ${esc(s4Mode)}</span>
          ${freshBadge}
        </div>
      </div>
      <div class="sub">
        <span>启用时间：<b>${esc(st.v37_started_at || st.created_at || '-')}</b> ｜ 最新信号：<b>${esc(latestSig)}</b> ｜ 评判线：每本账本 <b>100 笔限价成交平仓</b></span>
        <span>轮次 #${st.cycles} · ${esc(st.last_updated)}</span>
      </div>
    </div>

    <!-- Side-by-side Dual-Book Comparison (NEVER mixed!) -->
    <div class="grid-2">
      ${renderDualBookCard(m15, '📘 主账本 v3.7-aligned-15m', 'Muse 15m 触价口径', 'card-amber', false)}
      ${renderDualBookCard(m1, '🔬 审计账本 v3.7-audit-1m', '严格信号后 1m 路径口径', 'card-green', true)}
    </div>

    ${divHtml}

    <!-- Triple-line Equity & Drawdown Chart -->
    <div class="card" style="margin-bottom:14px;">
      <div class="section-h">
        <span>三线净值 &amp; 回撤曲线（同起 $1,400 · 双账本对照 #4 信号源）</span>
        <span class="meta">#4 权益 $${Number(eq4).toFixed(2)} (${s4st.closed_trades || 0}平: ${s4st.wins || 0}W/${s4st.losses || 0}L · 今日开 ${s4.entries_today || 0}/20 · 持仓 ${Object.keys(s4.positions || {}).length}/4)</span>
      </div>
      <div class="chart-box" id="simDualEqChart"></div>
      <div class="chart-box-sm" id="simDrawdownChart"></div>
    </div>

    ${pendHtml}

    <!-- Separated Open Positions: #6 vs #4 -->
    <div class="card" style="margin-bottom:14px;">
      <div class="section-h"><span>📊 #6 反向限价在途持仓（按账本区分：15m主 vs 1m审计）</span><span class="meta">TP +1.5% / SL -2.0% · 双触先算 SL</span></div>
      <div class="tbl-wrap"><table>
        <thead><tr><th>标的</th><th>账本</th><th>方向</th><th>开仓价</th><th>快照现价</th><th>现价时间</th><th>止盈 TP</th><th>止损 SL</th><th>名义</th><th>浮盈</th><th>成交时间 (CST)</th></tr></thead>
        <tbody>${pos6Rows.length ? pos6Rows.join('') : '<tr><td colspan="11" style="color:var(--muted);text-align:center;padding:14px;">当前 #6 双账本均无在途持仓</td></tr>'}</tbody>
      </table></div>
    </div>

    <div class="card" style="margin-bottom:14px;">
      <div class="section-h"><span>🧭 #4 动量信号源在途持仓（仅供对照，不计入 #6 收益）</span><span class="badge b-blue">当前模式: ${esc(s4Mode)}</span></div>
      <div class="tbl-wrap"><table>
        <thead><tr><th>标的</th><th>账本</th><th>方向</th><th>开仓价</th><th>快照现价</th><th>现价时间</th><th>止盈 TP</th><th>止损 SL</th><th>名义</th><th>浮盈</th><th>开仓时间 (CST)</th></tr></thead>
        <tbody>${pos4Rows.length ? pos4Rows.join('') : '<tr><td colspan="11" style="color:var(--muted);text-align:center;padding:14px;">当前 #4 信号源无在途持仓</td></tr>'}</tbody>
      </table></div>
    </div>

    <!-- Full Auditable Signal Alignment Table + Dual-Book Side-by-Side Compare -->
    <div class="card" style="margin-bottom:14px;">
      <div class="section-h">
        <span>🔁 逐单审计对齐表（#4 signal_id → 15m主账本 / 1m审计账本 / Muse侧）</span>
        <div class="filter-row">
          <button class="fbtn ${alignViewMode === 'table' ? 'active' : ''}" onclick="setAlignViewMode('table', this)">📋 表格视图</button>
          <button class="fbtn ${alignViewMode === 'dual' ? 'active' : ''}" onclick="setAlignViewMode('dual', this)">⚖️ 双账本并排对照</button>
          <label class="btn btn-sm" style="margin:0;cursor:pointer;">📥 导入 Muse CSV<input type="file" accept=".csv,text/csv" class="hidden" onchange="importMuseCsv(this)" /></label>
          <button class="btn btn-sm" onclick="exportAlignmentCSV()">⬇️ 导出对齐 CSV</button>
          <button class="btn btn-sm" onclick="exportSim6RawJSON()">⬇️ 导出原始 JSON</button>
        </div>
      </div>
      <div class="filter-row" style="margin-bottom:8px;">
        <input id="alignSearch" class="search-input" placeholder="🔍 搜标的 / signal_id..." oninput="renderSignalAlignmentTable()" />
        <select id="alignSideSel" class="filter-select" onchange="renderSignalAlignmentTable()">
          <option value="all">全部方向</option>
          <option value="LONG">LONG</option>
          <option value="SHORT">SHORT</option>
        </select>
        <select id="alignRangeSel" class="filter-select" onchange="renderSignalAlignmentTable()">
          <option value="all">全部时间</option>
          <option value="24h">近 24h</option>
          <option value="7d">近 7 天</option>
        </select>
        <button class="fbtn ${currentAlignFilter === 'all' ? 'active' : ''}" onclick="setAlignFilter('all', this)">全部</button>
        <button class="fbtn ${currentAlignFilter === 'filled' ? 'active' : ''}" onclick="setAlignFilter('filled', this)">已成交</button>
        <button class="fbtn ${currentAlignFilter === 'pending' ? 'active' : ''}" onclick="setAlignFilter('pending', this)">挂单中</button>
        <button class="fbtn ${currentAlignFilter === 'expired' ? 'active' : ''}" onclick="setAlignFilter('expired', this)">已过期</button>
        <button class="fbtn ${currentAlignFilter === 'signal_only' ? 'active' : ''}" onclick="setAlignFilter('signal_only', this)">仅信号</button>
        <button class="fbtn ${currentAlignFilter === 'skipped_dup' ? 'active' : ''}" onclick="setAlignFilter('skipped_dup', this)">去重跳过</button>
        <button class="fbtn ${currentAlignFilter === 'diverge' ? 'active' : ''}" onclick="setAlignFilter('diverge', this)">15m≠1m</button>
      </div>
      <div class="meta" style="margin-bottom:8px;">点击任意行打开右侧详情抽屉；点击 <code>signal_id</code> 一键复制完整 ID；可切换「⚖️ 双账本并排对照」高亮同一信号在 15m/1m 的成交与盈亏差异。</div>
      <div id="alignTableWrap" class="tbl-wrap ${alignViewMode === 'table' ? '' : 'hidden'}"><table>
        <thead><tr>
          <th>signal_id (点复制)</th>
          <th class="sortable" onclick="sortAlignBy('signal_epoch')">信号时间 ⇅</th>
          <th class="sortable" onclick="sortAlignBy('symbol')">排名 / 标的 ⇅</th>
          <th>#4 方向/信号价</th>
          <th>#4 模式</th>
          <th>#6 挂单价</th>
          <th class="sortable" onclick="sortAlignBy('offset_pct')">偏移% ⇅</th>
          <th class="sortable" onclick="sortAlignBy('pnl_15m')">15m 主账本 ⇅</th>
          <th>1m 审计账本</th>
          <th>TP / SL</th>
          <th>Muse 侧结果</th>
          <th>比对</th>
        </tr></thead>
        <tbody id="alignBody"></tbody>
      </table></div>
      <div id="alignDualWrap" class="${alignViewMode === 'dual' ? '' : 'hidden'}"></div>
    </div>

    <!-- Dynamic 40-Coin Universe Snapshot -->
    <div class="card" style="margin-bottom:14px;">
      <div class="section-h">
        <span>🌐 当轮动态 40 币池快照（严格按 24h 成交额降序 = 扫描优先级）</span>
        <span class="meta">快照 ${esc(SIM.pool_snapshot_time || '-')} ｜ 黑名单空 ｜ 蓝=major 黄=wild 紫=免门extra</span>
      </div>
      <div class="pool-grid">${poolChips || '<span class="meta">待首次抓取币池快照</span>'}</div>
    </div>

    <!-- Breakdowns with Book Switcher -->
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;flex-wrap:wrap;gap:8px;">
      <span style="font-size:14px;font-weight:700;">📐 分项诊断（双账本切换，绝不混算）</span>
      <div class="filter-row">
        <button class="fbtn ${currentBdBook === '15m' ? 'active' : ''}" onclick="setBdBook('15m', this)">15m 主账本</button>
        <button class="fbtn ${currentBdBook === '1m' ? 'active' : ''}" onclick="setBdBook('1m', this)">1m 审计账本</button>
      </div>
    </div>
    <div class="grid-4" id="sim6BdGrid" style="margin-bottom:14px;"></div>

    <!-- Frozen Spec + Events + Optimistic Biases -->
    <div class="grid-3">
      <div class="spec-freeze">
        <div style="font-weight:700;color:#93c5fd;margin-bottom:6px;">🔒 规格参数冻结声明（v3.7 仅修对齐，不调参）</div>
        <div class="kv-row"><span>反向限价偏移 / 有效期</span><span class="mono">1.0% / 30 分钟</span></div>
        <div class="kv-row"><span>止盈 TP / 止损 SL</span><span class="mono">+1.5% / -2.0%</span></div>
        <div class="kv-row"><span>单笔风险（major/mid vs wild）</span><span class="mono">$5.0 ($250) / $2.5 ($125)</span></div>
        <div class="kv-row"><span>双边手续费 / 评判线</span><span class="mono">0.05%/边 · 100 笔平仓</span></div>
        <div class="meta" style="margin-top:6px;">变更记录：<b>${changelog.length} 次</b>${changelog[0] ? ` · 最新：${esc(changelog[changelog.length - 1].summary)}` : ''}</div>
      </div>
      <div class="card">
        <div class="section-h" style="margin-bottom:6px;"><span>🛰️ v3.7 双账本事件流水</span><span class="meta">每 15 分钟更新</span></div>
        <div class="event-list">
          ${evs.length ? evs.map(e => `<div class="event-item">${esc(e)}</div>`).join('') : '<div class="meta" style="padding:10px 0;">暂无事件。</div>'}
        </div>
      </div>
      <div class="callout">
        <b>⚠️ 4 项已知乐观偏差（双账本透明披露）</b>
        <ul>
          <li><b>触价即全额成交</b>：未模拟真实限价单排队深度或部分成交。</li>
          <li><b>止盈止损零滑点</b>：按触发价精确成交，未计入跳空/资金费（薄币真实成本更高）。</li>
          <li><b>15m 主账本 vs 1m 审计账本</b>：<code>v3.7-aligned-15m</code> 含挂单当根 15m K 线重叠极值（偏乐观，对齐 Muse）；<code>v3.7-audit-1m</code> 严格只用 <code>open_time ≥ placed_epoch</code> 的 1m 成交与分页 1m 出场。</li>
          <li><b>市价近似与无上限挂单</b>：#4 信号价取 24h ticker 最新价；#6 挂单不受自身持仓数/熔断限制（仅做同币去重）。</li>
        </ul>
      </div>
    </div>

    ${legacyHtml}
  `;

  renderDualEquityChart();
  renderSignalAlignmentTable();
  renderTrack2Breakdowns();
}

// =============================================================================
// TAB 3: TradingView-style Live Market Terminal (P0 #2 fixed)
// =============================================================================
function buildWatchlistItems(cat) {
  const items = [];
  if (cat === 'active') {
    ['crypto','us','hk'].forEach(mk => {
      Object.values(S.sleeves[mk].positions || {}).forEach(p => {
        items.push({ raw: p.symbol, name: `1号路 ${p.side}`, px: p.last_price, sub: fmtMoney(p.unrealized_pnl || 0), subCls: (p.unrealized_pnl || 0) >= 0 ? 'pos' : 'neg' });
      });
    });
    if (SIM.available && SIM.state) {
      const s15 = SIM.state.sim6_15m || {}, s1 = SIM.state.sim6_1m || {}, s4 = SIM.state.sim4 || {};
      (s15.pending_orders || []).forEach(o => {
        items.push({ raw: o.symbol, name: `#6(15m)挂 ${o.side}`, px: o.limit, sub: '30m限价', subCls: 'warn' });
      });
      Object.values(s15.positions || {}).forEach(p => {
        items.push({ raw: p.symbol, name: `#6(15m)持 ${p.side}`, px: p.last_price, sub: `TP ${fmtPx(p.tp)}`, subCls: 'pos' });
      });
      (s1.pending_orders || []).forEach(o => {
        items.push({ raw: o.symbol, name: `#6(1m)挂 ${o.side}`, px: o.limit, sub: '30m限价', subCls: 'warn' });
      });
      Object.values(s1.positions || {}).forEach(p => {
        items.push({ raw: p.symbol, name: `#6(1m)持 ${p.side}`, px: p.last_price, sub: `TP ${fmtPx(p.tp)}`, subCls: 'pos' });
      });
      Object.values(s4.positions || {}).forEach(p => {
        items.push({ raw: p.symbol, name: `#4信号 ${p.side}`, px: p.last_price, sub: `SL ${fmtPx(p.sl)}`, subCls: 'warn' });
      });
    }
    if (!items.length) {
      return [
        { raw: 'BTCUSDT', name: '比特币现货', px: null, sub: '默认主打', subCls: '' },
        { raw: 'ETHUSDT', name: '以太坊现货', px: null, sub: '主流币', subCls: '' },
        { raw: 'NVDA', name: '英伟达', px: null, sub: '美股龙头', subCls: '' },
        { raw: 'SPY', name: '标普500 ETF', px: null, sub: '美股大盘', subCls: '' },
      ];
    }
    return items;
  }

  if (cat === 'macro') {
    return [
      { raw: 'OANDA:XAUUSD', name: '现货黄金 XAU/USD', px: null, sub: '避险/降息', subCls: '' },
      { raw: 'OANDA:XAGUSD', name: '现货白银 XAG/USD', px: null, sub: '贵金属', subCls: '' },
      { raw: 'AMEX:SPY', name: '标普500 ETF (SPY)', px: null, sub: '美股基准', subCls: '' },
      { raw: 'NASDAQ:QQQ', name: '纳指100 ETF (QQQ)', px: null, sub: '科技基准', subCls: '' },
      { raw: 'AMEX:UUP', name: '美元指数 ETF (UUP)', px: null, sub: '美元强弱', subCls: '' },
      { raw: 'NASDAQ:TLT', name: '20Y+美债 ETF (TLT)', px: null, sub: '长端利率锚', subCls: '' },
      { raw: 'AMEX:EWH', name: '港股 ETF (EWH)', px: null, sub: '港股基准', subCls: '' },
      { raw: 'BINANCE:BTCUSDT', name: 'BTC / USDT', px: null, sub: '加密龙头', subCls: '' },
    ];
  }

  const scan = (S.sleeves[cat] && S.sleeves[cat].scan) || [];
  scan.filter(r => !r.data_anomaly && Math.abs(r.vs_hi_pct || 0) <= 150 && Math.abs(r.vs_lo_pct || 0) <= 150).forEach(r => {
    const label = r.label && r.label !== r.symbol ? r.label : (cat === 'crypto' ? '币安' : cat.toUpperCase());
    items.push({
      raw: r.symbol,
      name: label,
      px: r.price,
      sub: `20H ${r.vs_hi_pct >= 0 ? '+' : ''}${r.vs_hi_pct}%`,
      subCls: r.vs_hi_pct >= 0 ? 'pos' : '',
    });
  });
  return items;
}

function setWatchlistCat(cat, btn) {
  currentWlCat = cat;
  if (btn) {
    document.querySelectorAll('#wlTabs .fbtn').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
  }
  renderWatchlist();
}

function renderWatchlist() {
  const q = (document.getElementById('wlSearch').value || '').trim().toUpperCase();
  const items = buildWatchlistItems(currentWlCat).filter(it => !q || `${it.raw} ${it.name}`.toUpperCase().includes(q));

  document.getElementById('wlList').innerHTML = items.length ? items.map(it => {
    const tvSym = toTvSymbol(it.raw);
    const active = tvSym === tvCurrentSym ? 'active' : '';
    return `<div class="wl-item ${active}" onclick="selectWatchlistSymbol('${esc(it.raw)}')">
      <div>
        <div class="wl-sym mono">${esc(it.raw)}</div>
        <div class="wl-sub">${esc(it.name)}</div>
      </div>
      <div class="wl-px">
        <div class="mono" style="font-size:12.5px;font-weight:700;">${it.px != null ? fmtPx(it.px) : '实时'}</div>
        <div class="wl-sub ${it.subCls}">${esc(it.sub)}</div>
      </div>
    </div>`;
  }).join('') : '<div style="color:var(--muted);text-align:center;padding:18px;font-size:12px;">未匹配到自选标的</div>';
}

function findSymbolMeta(rawSym) {
  const key = String(rawSym || '').toUpperCase().replace(/^.*:/, '').replace(/\.P$/, '');
  const res = { key, market: null, scan: null, pos1: null, pend6: null, pos6: null, pos4: null };
  ['crypto','us','hk'].forEach(mk => {
    const sl = S.sleeves[mk];
    const sr = (sl.scan || []).find(r => r.symbol.toUpperCase() === key);
    if (sr) { res.market = mk; res.scan = sr; }
    if ((sl.positions || {})[key]) { res.market = mk; res.pos1 = sl.positions[key]; }
  });
  if (SIM.available && SIM.state) {
    const s15 = SIM.state.sim6_15m || {}, s1 = SIM.state.sim6_1m || {}, s4 = SIM.state.sim4 || {};
    res.pend6 = (s15.pending_orders || []).find(o => o.symbol.toUpperCase() === key) || (s1.pending_orders || []).find(o => o.symbol.toUpperCase() === key) || null;
    res.pos6 = Object.values(s15.positions || {}).find(p => p.symbol.toUpperCase() === key) || Object.values(s1.positions || {}).find(p => p.symbol.toUpperCase() === key) || null;
    res.pos4 = (s4.positions || {})[key] || null;
  }
  return res;
}

function renderTvStrategyCtx(rawSym) {
  const el = document.getElementById('tvStrategyCtx');
  const m = findSymbolMeta(rawSym);
  const parts = [];
  if (m.scan) {
    parts.push(`<span class="badge b-blue">1号路 ${m.market.toUpperCase()}</span>`);
    parts.push(`<span>快照价 <b class="mono">${fmtPx(m.scan.price)}</b></span>`);
    parts.push(`<span>20H <b class="mono">${fmtPx(m.scan.hi_20)}</b> (${m.scan.vs_hi_pct >= 0 ? '+' : ''}${m.scan.vs_hi_pct}%)</span>`);
    parts.push(`<span>20L <b class="mono">${fmtPx(m.scan.lo_20)}</b></span>`);
    parts.push(`<span>ATR <b class="mono">${m.scan.atr_pct}%</b></span>`);
  }
  if (m.pos1) parts.push(`<span class="badge b-green">1号路 ${m.pos1.side} · SL ${fmtPx(m.pos1.stop_price)} · ${fmtMoney(m.pos1.unrealized_pnl)}</span>`);
  if (m.pend6) parts.push(`<span class="badge b-amber">2号路 #6 挂单 ${m.pend6.side} @ ${fmtPx(m.pend6.limit)}</span>`);
  if (m.pos6) parts.push(`<span class="badge b-amber">2号路 #6 持仓 ${m.pos6.side} @ ${fmtPx(m.pos6.entry)}</span>`);
  if (m.pos4) parts.push(`<span class="badge b-purple">2号路 #4 持仓 ${m.pos4.side} @ ${fmtPx(m.pos4.entry)}</span>`);
  el.innerHTML = parts.length
    ? parts.join(' <span style="color:var(--border-hi)">|</span> ')
    : `<span>当前查看 <b class="mono">${esc(tvCurrentSym)}</b>（主图实时报价与顶部/各表 15 分钟快照价可能存在轻微时差）</span>`;
}

function renderTvStrategyPanel(rawSym) {
  const host = document.getElementById('tvStrategyPanel');
  if (!host) return;
  const m = findSymbolMeta(rawSym);
  const ri = m.market && S.sleeves[m.market] ? (S.sleeves[m.market].regime_info || {}) : {};
  if (!m.scan && !m.pos1 && !m.pos4 && !m.pos6 && !m.pend6) {
    host.innerHTML = `<div class="meta">当前标的 <b>${esc(tvCurrentSym)}</b> 不在策略跟踪池中。可直接在主图工具栏添加 EMA / RSI / MACD 等技术指标进行分析。</div>`;
    return;
  }
  host.innerHTML = `<div class="grid-4" style="margin-bottom:0;">
    <div class="card" style="background:var(--panel-2);"><div class="card-title"><span>通道区间 (20日)</span></div><div class="mono" style="font-size:15px;font-weight:700;">${m.scan ? `${fmtPx(m.scan.lo_20)} ~ ${fmtPx(m.scan.hi_20)}` : '-'}</div><div class="meta">距 20H ${m.scan ? m.scan.vs_hi_pct + '%' : '-'}</div></div>
    <div class="card" style="background:var(--panel-2);"><div class="card-title"><span>波动与财报</span></div><div class="mono" style="font-size:15px;font-weight:700;">ATR ${m.scan ? m.scan.atr_pct + '%' : '-'}</div><div class="meta">财报：${m.scan ? esc(m.scan.earnings_tag || '-') : '-'}</div></div>
    <div class="card" style="background:var(--panel-2);"><div class="card-title"><span>大盘滤网 (EMA50)</span></div><div class="mono" style="font-size:15px;font-weight:700;">${ri.leader ? `${esc(ri.leader)} ${esc(ri.regime)}` : '-'}</div><div class="meta">${ri.ema50 ? `日线昨收 ${fmtPx(ri.close)} vs EMA50 ${fmtPx(ri.ema50)}` : 'Crypto/US/HK 大盘过滤'}</div></div>
    <div class="card" style="background:var(--panel-2);"><div class="card-title"><span>当前持仓 / 挂单</span></div><div class="mono" style="font-size:14px;font-weight:700;">${m.pos1 ? `1号 ${m.pos1.side}` : (m.pos6 ? `#6 ${m.pos6.side}` : (m.pend6 ? `#6挂 ${m.pend6.side}` : '空仓'))}</div><div class="meta">${m.pos1 ? `SL ${fmtPx(m.pos1.stop_price)}` : (m.pos6 ? `TP ${fmtPx(m.pos6.tp)} / SL ${fmtPx(m.pos6.sl)}` : '未持有该标的')}</div></div>
  </div>`;
}

function mountTvTickerTape() {
  const host = document.getElementById('tvTickerMount');
  if (!host || host.dataset.mounted === '1') return;
  host.dataset.mounted = '1';
  host.innerHTML = '';
  const container = document.createElement('div');
  container.className = 'tradingview-widget-container';
  const widgetDiv = document.createElement('div');
  widgetDiv.className = 'tradingview-widget-container__widget';
  container.appendChild(widgetDiv);
  const script = document.createElement('script');
  script.type = 'text/javascript';
  script.src = 'https://s3.tradingview.com/external-embedding/embed-widget-ticker-tape.js';
  script.async = true;
  script.textContent = JSON.stringify({
    symbols: [
      { proName: 'BINANCE:BTCUSDT', title: 'BTC' },
      { proName: 'BINANCE:ETHUSDT', title: 'ETH' },
      { proName: 'BINANCE:SOLUSDT', title: 'SOL' },
      { proName: 'BINANCE:ZECUSDT', title: 'ZEC' },
      { proName: 'OANDA:XAUUSD', title: '黄金' },
      { proName: 'OANDA:XAGUSD', title: '白银' },
      { proName: 'AMEX:SPY', title: '标普SPY' },
      { proName: 'NASDAQ:QQQ', title: '纳指QQQ' },
      { proName: 'AMEX:UUP', title: '美元UUP' },
      { proName: 'NASDAQ:TLT', title: '美债TLT' },
      { proName: 'NASDAQ:NVDA', title: '英伟达' },
      { proName: 'NASDAQ:TSLA', title: '特斯拉' },
      { proName: 'AMEX:EWH', title: '港股EWH' }
    ],
    showSymbolLogo: true,
    isTransparent: true,
    displayMode: 'adaptive',
    colorTheme: 'dark',
    locale: 'zh_CN'
  });
  container.appendChild(script);
  host.appendChild(container);
}

function mountTvChart(tvSym, interval) {
  document.getElementById('tvActiveLabel').textContent = tvSym;
  const host = document.getElementById('tvChartContainer');
  host.innerHTML = '<div id="tv_adv_inner" style="width:100%;height:100%;"></div>';

  const createWidget = () => {
    if (typeof window.TradingView === 'undefined') return;
    new window.TradingView.widget({
      autosize: true,
      symbol: tvSym,
      interval: interval || 'D',
      timezone: 'Asia/Shanghai',
      theme: 'dark',
      style: '1',
      locale: 'zh_CN',
      backgroundColor: '#0b0f17',
      gridColor: 'rgba(30, 41, 59, 0.45)',
      enable_publishing: false,
      allow_symbol_change: true,
      withdateranges: true,
      hide_side_toolbar: false,
      details: false,
      hotlist: false,
      calendar: false,
      studies: ['MAExp@tv-basicstudies'],
      container_id: 'tv_adv_inner'
    });
  };

  if (tvScriptLoaded && typeof window.TradingView !== 'undefined') {
    createWidget();
  } else {
    const s = document.createElement('script');
    s.src = 'https://s3.tradingview.com/tv.js';
    s.async = true;
    s.onload = () => { tvScriptLoaded = true; createWidget(); };
    s.onerror = () => {
      host.innerHTML = '<div style="padding:40px;text-align:center;color:var(--muted);">TradingView 图表脚本加载受限，请检查网络是否可访问 s3.tradingview.com。</div>';
    };
    document.head.appendChild(s);
  }
}

function bootstrapTradingView() {
  if (tvBootstrapped) return;
  tvBootstrapped = true;
  mountTvTickerTape();
  renderWatchlist();
  renderTvStrategyCtx(tvCurrentRawSym);
  renderTvStrategyPanel(tvCurrentRawSym);
  mountTvChart(tvCurrentSym, tvCurrentInterval);
}

function selectWatchlistSymbol(raw) {
  tvCurrentRawSym = raw;
  tvCurrentSym = toTvSymbol(raw);
  mountTvChart(tvCurrentSym, tvCurrentInterval);
  renderTvStrategyCtx(raw);
  renderTvStrategyPanel(raw);
  renderWatchlist();
}

function loadCustomTvSymbol() {
  const val = document.getElementById('tvCustomSym').value.trim();
  if (!val) return;
  selectWatchlistSymbol(val);
}

function setTvInterval(tf, btn) {
  tvCurrentInterval = tf;
  if (btn) {
    document.querySelectorAll('#tvTfBtns .fbtn').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
  }
  mountTvChart(tvCurrentSym, tvCurrentInterval);
}

// =============================================================================
// TAB 4: WallstreetCN Market Intel (P0 #6 clean news & hide empty EPS cols)
// =============================================================================
function fmtCountdown(targetEpochSec) {
  const diff = targetEpochSec - Math.floor(Date.now() / 1000);
  if (diff <= 0) return '已到公布时间';
  const d = Math.floor(diff / 86400);
  const h = Math.floor((diff % 86400) / 3600);
  const m = Math.floor((diff % 3600) / 60);
  if (d > 0) return `${d}天 ${h}小时 ${m}分`;
  return `${h}小时 ${m}分`;
}

function renderUsSpotlight() {
  const el = document.getElementById('usSpotlightGrid');
  document.getElementById('intelUpdatedMeta').textContent =
    INTEL.updated_at ? `云端情报更新：${INTEL.updated_at}（每15分钟自动同步）` : '等待首次情报同步';

  const list = INTEL.us_core_spotlight || [];
  if (!list.length) {
    el.innerHTML = '<div style="color:var(--muted);font-size:13px;">暂未加载到美国宏观日程，点击下方「切换 TradingView 实时日历」可直接查看。</div>';
    return;
  }

  el.innerHTML = list.map(sp => {
    const isTop = (sp.importance || 0) >= 4;
    const stars = '★'.repeat(Math.min(4, sp.importance || 3));
    const cd = sp.released ? `✅ 已公布：${esc(sp.actual)}` : `⏳ ${fmtCountdown(sp.ts)}`;
    return `<div class="spot-card ${isTop ? '' : 'med'}">
      <div class="card-title" style="margin-bottom:4px;">
        <span class="badge ${isTop ? 'b-red' : 'b-amber'}">${esc(sp.label)}</span>
        <span class="${isTop ? 'stars-4' : 'stars-3'}">${stars}</span>
      </div>
      <div class="spot-title">${esc(sp.title)}</div>
      <div class="spot-cd">${cd}</div>
      <div class="meta">公布：${esc(sp.full_cst)} 北京</div>
      <div class="sub" style="margin-top:6px;">
        <span>前值 <b>${esc(sp.previous)}</b></span>
        <span>预期 <b>${esc(sp.forecast)}</b></span>
      </div>
      <div class="meta" style="margin-top:5px;color:#cbd5e1;">${esc(sp.impact)}</div>
    </div>`;
  }).join('');
}

function setNewsFilter(f, btn) {
  currentNewsFilter = f;
  if (btn) {
    btn.parentElement.querySelectorAll('.fbtn').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
  }
  renderNewsStream();
}

function renderNewsStream() {
  const q = (document.getElementById('newsSearch').value || '').trim().toLowerCase();
  const rows = (liveNewsItems || []).filter(it => {
    if (currentNewsFilter === 'imp' && !it.important) return false;
    if (q && !`${it.title || ''} ${it.text || ''}`.toLowerCase().includes(q)) return false;
    return true;
  });

  const el = document.getElementById('newsStream');
  el.innerHTML = rows.length ? rows.map(it => {
    const linkHtml = it.uri ? `<a href="${esc(it.uri)}" target="_blank" rel="noopener" style="color:#60a5fa;text-decoration:none;">原文 ↗</a>` : '';
    return `<div class="news-item ${it.important ? 'imp' : ''}">
      <div class="news-head">
        <div>
          <span class="mono" style="font-weight:700;color:#e2e8f0;margin-right:6px;">${esc(it.time_cst)}</span>
          ${it.important ? '<span class="badge b-red">重磅</span>' : ''}
        </div>
        ${linkHtml}
      </div>
      ${it.title ? `<div class="news-title">${esc(it.title)}</div>` : ''}
      <div class="news-body ${!it.title && it.important ? 'news-body-hl' : ''}">${esc(it.text)}</div>
    </div>`;
  }).join('') : '<div style="color:var(--muted);text-align:center;padding:24px;">当前筛选下暂无快讯</div>';
}

async function fetchBrowserLiveWscn() {
  const msg = document.getElementById('liveRefreshMsg');
  const btn = document.getElementById('btnRefreshLive');
  btn.disabled = true;
  msg.textContent = '正在直连华尔街见闻拉取最新快讯...';
  try {
    const resp = await fetch('https://api-one-wscn.awtmt.com/apiv1/content/lives?channel=global-channel&client=pc&limit=50');
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    const data = await resp.json();
    const items = (data.data && data.data.items) || [];
    if (!items.length) throw new Error('Empty');
    liveNewsItems = items.map(it => {
      const d = new Date((it.display_time || 0) * 1000);
      const pad = n => String(n).padStart(2, '0');
      return {
        id: it.id,
        ts: it.display_time,
        time_cst: `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`,
        title: (it.title || '').trim(),
        text: (it.content_text || '').trim().slice(0, 500),
        score: it.score || 1,
        important: (it.score || 1) >= 2,
        uri: it.uri || ''
      };
    });
    renderNewsStream();
    msg.textContent = `✅ 已实时刷新（${new Date().toLocaleTimeString()}，共 ${liveNewsItems.length} 条）`;
  } catch (err) {
    msg.textContent = `ℹ️ 浏览器跨域策略已拦截直连，当前展示云端每15分钟同步的最新快照（${INTEL.updated_at || '最新'}）。`;
  } finally {
    btn.disabled = false;
  }
}

function toggleMacroFutureOnly(btn) {
  macroFutureOnly = !macroFutureOnly;
  btn.classList.toggle('active', macroFutureOnly);
  renderMacroCalendar();
}

function toggleMacroHighOnly(btn) {
  macroHighOnly = !macroHighOnly;
  btn.classList.toggle('active', macroHighOnly);
  renderMacroCalendar();
}

function setMacroCountry(c, btn) {
  macroCountry = c;
  if (btn) {
    const row = btn.parentElement;
    row.querySelectorAll('.fbtn').forEach(b => {
      if (b.id !== 'mImpBtn' && b.id !== 'mFutureBtn') b.classList.remove('active');
    });
    btn.classList.add('active');
  }
  renderMacroCalendar();
}

function renderMacroCalendar() {
  const q = (document.getElementById('macroSearch').value || '').trim().toLowerCase();
  const nowSec = Math.floor(Date.now() / 1000);
  const startOfTodaySec = Math.floor(new Date().setHours(0, 0, 0, 0) / 1000);
  const cbRe = /美联储|FOMC|鲍威尔|央行|利率决议|会议纪要|LPR|欧洲央行|日本央行/;

  const rows = (INTEL.macro_events || []).filter(e => {
    // P1 #12: Strip mislabeled non-macro FE items (德州仪器涨价 / Alexa / CES / 休市)
    const t = String(e.type || 'FD').toUpperCase();
    if (t !== 'FD' && !cbRe.test(e.title || '')) return false;
    if (macroFutureOnly && (e.ts || 0) < startOfTodaySec) return false;
    if (macroHighOnly && (e.importance || 0) < 3) return false;
    if (macroCountry === 'US' && e.country_id !== 'US') return false;
    if (macroCountry === 'CN' && e.country_id !== 'CN') return false;
    if (q && !`${e.country} ${e.title}`.toLowerCase().includes(q)) return false;
    return true;
  });

  const flagMap = { US: '🇺🇸', CN: '🇨🇳', EU: '🇪🇺', JN: '🇯🇵', JP: '🇯🇵', UK: '🇬🇧', HK: '🇭🇰' };
  document.getElementById('macroBody').innerHTML = rows.length ? rows.map(e => {
    const imp = e.importance || 2;
    const starCls = imp >= 4 ? 'stars-4' : (imp === 3 ? 'stars-3' : 'stars-2');
    const stars = '★'.repeat(Math.min(4, imp));
    const flag = flagMap[e.country_id] || '🌐';
    let actHtml;
    if (e.released) {
      actHtml = `<span class="badge b-green">${esc(e.actual)}</span>`;
    } else if ((e.ts || 0) < nowSec - 600) {
      actHtml = '<span class="badge b-gray">已过期/待回填</span>';
    } else {
      actHtml = '<span class="meta">待公布</span>';
    }
    return `<tr>
      <td class="mono">${esc(e.time_cst)}</td>
      <td>${flag} ${esc(e.country)}</td>
      <td class="${starCls}">${stars}</td>
      <td style="white-space:normal;min-width:200px;"><b>${esc(e.title)}</b></td>
      <td class="mono">${esc(e.previous)}</td>
      <td class="mono">${esc(e.forecast)}</td>
      <td class="mono">${actHtml}</td>
    </tr>`;
  }).join('') : '<tr><td colspan="7" style="color:var(--muted);text-align:center;padding:20px;">当前筛选下暂无宏观数据（可切换「全球」或关闭「仅看重磅」）</td></tr>';
}

function toggleTvEconCalendar() {
  const wPane = document.getElementById('wscnMacroPane');
  const tPane = document.getElementById('tvMacroPane');
  const btn = document.getElementById('btnToggleTvCal');
  const showTv = tPane.classList.contains('hidden');
  wPane.classList.toggle('hidden', showTv);
  tPane.classList.toggle('hidden', !showTv);
  btn.textContent = showTv ? '📋 切回华尔街见闻日历表' : '📊 切换 TradingView 实时日历';
  if (showTv && !tvCalMounted) {
    tvCalMounted = true;
    tPane.innerHTML = '';
    const container = document.createElement('div');
    container.className = 'tradingview-widget-container';
    const wd = document.createElement('div');
    wd.className = 'tradingview-widget-container__widget';
    container.appendChild(wd);
    const s = document.createElement('script');
    s.type = 'text/javascript';
    s.src = 'https://s3.tradingview.com/external-embedding/embed-widget-events.js';
    s.async = true;
    s.textContent = JSON.stringify({
      colorTheme: 'dark',
      isTransparent: true,
      width: '100%',
      height: 460,
      locale: 'zh_CN',
      importanceFilter: '0,1',
      countryFilter: 'us,cn,hk,eu,jp'
    });
    container.appendChild(s);
    tPane.appendChild(container);
  }
}

function setEarnFilter(f, btn) {
  currentEarnFilter = f;
  if (btn) {
    btn.parentElement.querySelectorAll('.fbtn').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
  }
  renderEarningsCalendar();
}

function renderEarningsCalendar() {
  const q = (document.getElementById('earnSearch').value || '').trim().toUpperCase();
  const rows = (INTEL.earnings || []).filter(e => {
    if (currentEarnFilter === 'US' && e.market !== 'US') return false;
    if (currentEarnFilter === 'HK' && e.market !== 'HK') return false;
    if (currentEarnFilter === 'soon' && (e.days_left || 999) > 30) return false;
    if (currentEarnFilter === 'pool' && !e.in_pool) return false;
    if (q && !`${e.symbol} ${e.name}`.toUpperCase().includes(q)) return false;
    return true;
  });

  // P0 #6: Hide empty EPS / last_eps / session columns when all rows are "-"
  const hasSession = rows.some(e => e.session && e.session !== '-');
  const hasEps = rows.some(e => e.eps_est && e.eps_est !== '-');
  const hasLastEps = rows.some(e => e.last_eps && e.last_eps !== '-');

  document.getElementById('earnHead').innerHTML = `<tr>
    <th>标的</th><th>财报日期</th><th>倒计时</th>
    ${hasSession ? '<th>时段</th>' : ''}
    ${hasEps ? '<th>预期 EPS</th>' : ''}
    ${hasLastEps ? '<th>去年同期</th>' : ''}
    <th>风控</th><th>K线</th>
  </tr>`;

  document.getElementById('earnCountMeta').textContent = `共 ${rows.length} 家公司${!hasEps ? '（数据源未提供 EPS 预期，已隐藏空列）' : ''}`;
  const colSpan = 5 + (hasSession ? 1 : 0) + (hasEps ? 1 : 0) + (hasLastEps ? 1 : 0);

  document.getElementById('earnBody').innerHTML = rows.length ? rows.map(e => {
    const dBadge = e.days_left <= 3
      ? `<span class="badge b-red">剩 ${e.days_left} 天</span>`
      : (e.days_left <= 14 ? `<span class="badge b-amber">剩 ${e.days_left} 天</span>` : `<span class="badge b-gray">${e.days_left} 天</span>`);
    const riskBadge = e.blackout
      ? '<span class="badge b-red">⚠️ 禁开仓</span>'
      : (e.in_pool ? '<span class="badge b-blue">池内跟踪</span>' : '<span class="badge b-gray">华尔街重点</span>');
    return `<tr>
      <td class="mono"><b>${esc(e.symbol)}</b> <span class="meta">${esc(e.name !== e.symbol ? e.name : '')}</span></td>
      <td class="mono">${esc(e.date)}</td>
      <td>${dBadge}</td>
      ${hasSession ? `<td><span class="meta">${esc(e.session || '-')}</span></td>` : ''}
      ${hasEps ? `<td class="mono">${esc(e.eps_est || '-')}</td>` : ''}
      ${hasLastEps ? `<td class="mono">${esc(e.last_eps || '-')}</td>` : ''}
      <td>${riskBadge}</td>
      <td><button class="btn btn-sm" onclick="openChart('${esc(e.symbol)}')">📈 K线</button></td>
    </tr>`;
  }).join('') : `<tr><td colspan="${colSpan}" style="color:var(--muted);text-align:center;padding:20px;">当前筛选下暂无财报日程</td></tr>`;
}

// =============================================================================
// TAB 5: Breakout Radar & Earnings Banner (P0 #5 anomaly filter & consistency check)
// =============================================================================
function renderEarningsBanner() {
  const upcoming = [];
  ['us', 'hk'].forEach(m => {
    (S.sleeves[m].scan || []).forEach(r => {
      const tag = r.earnings_tag || '-';
      if (tag === '-' || !tag) return;
      const match = tag.match(/(\d+)\s*d/i) || tag.match(/(\d+)\s*天/);
      const days = match ? parseInt(match[1], 10) : 999;
      if (days <= 14 || tag.includes('⚠️')) {
        upcoming.push({ market: m.toUpperCase(), symbol: r.symbol, label: r.label, tag, days });
      }
    });
  });
  upcoming.sort((a, b) => a.days - b.days);
  const el = document.getElementById('earningsBanner');
  if (!upcoming.length) { el.innerHTML = ''; return; }
  el.innerHTML = `<div class="earnings-banner">
    <b>📅 未来 14 天财报日历预警（≤3天自动触发避雷禁开仓）：</b>
    ${upcoming.map(u => `<span class="badge ${u.days <= 3 ? 'b-red' : 'b-amber'}" style="cursor:pointer;" onclick="openChart('${esc(u.symbol)}')">${esc(u.market)} ${esc(u.symbol)} (${esc(u.tag)})</span>`).join('')}
  </div>`;
}

function setRadarMarket(m, btn) {
  currentRadarMarket = m;
  if (btn) {
    btn.parentElement.querySelectorAll('.fbtn').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
  }
  renderRadar();
}

function toggleRadarAnomalies() {
  showAnomalies = !showAnomalies;
  renderRadar();
}

function renderRadar() {
  const q = (document.getElementById('radarSearch').value || '').trim().toUpperCase();
  const markets = currentRadarMarket === 'all' ? ['crypto','us','hk'] : [currentRadarMarket];
  const cryptoBear = (S.sleeves.crypto.regime_info || {}).regime === 'BEAR';
  const usSymbols = new Set((S.sleeves.us.scan || []).map(x => String(x.symbol || '').toUpperCase()));
  const heldMap = {};
  ['crypto','us','hk'].forEach(mk => {
    Object.values(S.sleeves[mk].positions || {}).forEach(p => { heldMap[`${mk}:${p.symbol}`] = p.side; });
  });

  const goodRows = [];
  const badRows = [];
  const deduped = [];

  markets.forEach(m => {
    (S.sleeves[m].scan || []).forEach(r => {
      const symU = String(r.symbol || '').toUpperCase();
      // P1 #11: Deduplicate tokenized US stock perps in crypto pool when underlying US stock exists
      if (m === 'crypto' && symU.endsWith('USDT')) {
        const base = symU.slice(0, -4);
        if (US_EQUITY_BASES.has(base) && usSymbols.has(base)) {
          deduped.push(r.symbol);
          return;
        }
      }
      const text = `${r.symbol} ${r.label || ''}`.toUpperCase();
      if (q && !text.includes(q)) return;
      const useLow = (m === 'crypto' && cryptoBear);
      const targetPx = useLow ? (r.lo_20 || r.hi_20) : r.hi_20;
      const dist = useLow ? (r.vs_lo_pct ?? r.vs_hi_pct) : r.vs_hi_pct;
      const isAnom = Boolean(r.data_anomaly)
        || Math.abs(Number(r.vs_hi_pct || 0)) > 150
        || Math.abs(Number(r.vs_lo_pct || 0)) > 150
        || Number(r.atr_pct || 0) > 45;
      let sig = r.signal || '-';
      if (!isAnom) {
        if (!useLow && sig === 'LONG' && dist < 0) sig = '昨收LONG(今已回落)';
        else if (!useLow && sig === '-' && dist > 0) sig = '盘中破20H(待收盘)';
        else if (useLow && sig === 'SHORT' && dist > 0) sig = '昨收SHORT(今已反弹)';
        else if (useLow && sig === '-' && dist < 0) sig = '盘中破20L(待收盘)';
      } else {
        sig = '⚠️数据异常(已拦截)';
      }
      const heldSide = heldMap[`${m}:${r.symbol}`] || null;
      const item = { ...r, market: m, useLow, targetPx, dist, sig, isAnom, heldSide };
      if (isAnom) badRows.push(item); else goodRows.push(item);
    });
  });

  goodRows.sort((a, b) => Math.abs(a.dist) - Math.abs(b.dist));
  const displayRows = showAnomalies ? [...goodRows, ...badRows] : goodRows;

  document.getElementById('radarBody').innerHTML = displayRows.length ? displayRows.map(r => {
    let pct, barColor, chLabel, distTxt;
    if (r.useLow) {
      pct = Math.max(4, Math.min(100, 100 - r.dist * 3.3));
      barColor = r.dist <= 0 ? '#ef4444' : (r.dist < 5 ? '#f59e0b' : '#3b82f6');
      chLabel = `20L ${fmtPx(r.targetPx)}`;
      distTxt = `🔴空 ${r.dist >= 0 ? '+' : ''}${r.dist.toFixed(2)}%`;
    } else {
      pct = Math.max(4, Math.min(100, 100 + r.dist * 3.3));
      barColor = r.dist >= 0 ? '#10b981' : (r.dist > -5 ? '#f59e0b' : '#3b82f6');
      chLabel = `20H ${fmtPx(r.targetPx)}`;
      distTxt = `🟢多 ${r.dist >= 0 ? '+' : ''}${r.dist.toFixed(2)}%`;
    }
    const name = r.label && r.label !== r.symbol ? `${r.symbol} (${r.label})` : r.symbol;
    let sigBadge = '<span style="color:var(--muted)">·</span>';
    if (r.sig === 'LONG' || r.sig === 'SHORT' || r.sig.includes('共振')) sigBadge = `<span class="badge b-green">${esc(r.sig)}</span>`;
    else if (r.sig.includes('异常')) sigBadge = `<span class="badge b-red">${esc(r.sig)}</span>`;
    else if (r.sig !== '-') sigBadge = `<span class="badge b-gray">${esc(r.sig)}</span>`;
    const heldBadge = r.heldSide ? ` <span class="badge b-blue">📌 已持仓 ${esc(r.heldSide)}</span>` : '';
    const ern = r.earnings_tag || '-';
    const ernHtml = ern.startsWith('⚠️') ? `<span class="badge b-red">${esc(ern)}</span>` : `<span class="meta">${esc(ern)}</span>`;
    return `<tr class="${r.isAnom ? 'row-anomaly' : ''}">
      <td class="mono"><span class="sym-link" onclick="openChart('${esc(r.symbol)}')">📈 ${esc(name)}</span></td>
      <td><span class="badge b-gray">${r.market.toUpperCase()}</span></td>
      <td class="mono">${fmtPx(r.price)}</td>
      <td class="mono">${Number(r.atr_pct || 0).toFixed(2)}%</td>
      <td class="mono">${chLabel}</td>
      <td class="mono"><span class="bar-bg"><span class="bar-fg" style="width:${pct}%;background:${barColor};"></span></span>${distTxt}</td>
      <td>${ernHtml}</td>
      <td>${sigBadge}${heldBadge}</td>
    </tr>`;
  }).join('') : '<tr><td colspan="8" style="color:var(--muted);text-align:center;padding:20px;">未匹配到标的</td></tr>';

  const ab = document.getElementById('radarAnomalyBar');
  const notes = [];
  notes.push('ℹ️ 雷达仅标记<b>当日新突破信号</b>；已持仓标的由 3xATR 移动止损管理（已附加 📌 已持仓 标签）。');
  if (deduped.length) notes.push(`已自动去重 ${deduped.length} 个与美股正股重复的币安代币化合约（${deduped.join(', ')}）。`);
  if (badRows.length) {
    ab.innerHTML = `<div class="collapsed-bar" style="margin-bottom:0;flex-wrap:wrap;">
      <span>🛡️ 已自动隔离 <b>${badRows.length}</b> 条极端异常 / 疑似拆股坏数据标的（${badRows.map(b => esc(b.symbol) + ' vs20L:' + b.vs_lo_pct + '%').join(', ')}）<br/><span class="meta">${notes.join(' ')}</span></span>
      <button class="btn btn-sm" onclick="toggleRadarAnomalies()">${showAnomalies ? '隐藏异常行' : '查看已隔离行'}</button>
    </div>`;
  } else {
    ab.innerHTML = `<div class="meta" style="padding-top:6px;">${notes.join(' ')}</div>`;
  }
}

// =============================================================================
// TAB 6: Unified Trade Reviews & Ledger (P2 #15, P2 #16, P3 #18)
// =============================================================================
function setReviewFilter(f, btn) {
  currentReviewFilter = f;
  if (btn) {
    btn.parentElement.querySelectorAll('.fbtn').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
  }
  renderReviews();
}

function sortTradesBy(col) {
  if (tradeSortCol === col) tradeSortDir = tradeSortDir === 'desc' ? 'asc' : 'desc';
  else { tradeSortCol = col; tradeSortDir = 'desc'; }
  ['closed', 'pnl', 'r', 'hold'].forEach(c => {
    const th = document.getElementById('thTr-' + c);
    if (!th) return;
    const names = { closed: '平仓时间', pnl: '净盈亏', r: 'R倍数', hold: '持仓时长' };
    th.classList.toggle('sort-active', c === tradeSortCol);
    th.textContent = names[c] + (c === tradeSortCol ? (tradeSortDir === 'desc' ? ' ▼' : ' ▲') : '');
  });
  renderReviews();
}

function renderReviews() {
  const reviewItems = [];
  if (currentReviewFilter === 'all' || currentReviewFilter === 'track1') {
    (S.recent_reviews || []).slice().reverse().forEach(r => reviewItems.push({ tag: '1号路·日线', cls: 'b-blue', text: r }));
  }
  if (SIM.available && SIM.state) {
    (SIM.state.recent_reviews || []).slice().reverse().forEach(r => {
      const is15 = r.includes('#6·15m主账本');
      const is1m = r.includes('#6·1m审计账本');
      const is4 = r.includes('#4信号源');
      if (currentReviewFilter === 'all' || (currentReviewFilter === 'sim6_15m' && is15) || (currentReviewFilter === 'sim6_1m' && is1m) || (currentReviewFilter === 'sim4' && is4)) {
        const tag = is15 ? '2号路·#6(15m主)' : (is1m ? '2号路·#6(1m审计)' : '2号路·#4信号源');
        const cls = is15 ? 'b-amber' : (is1m ? 'b-green' : 'b-purple');
        reviewItems.push({ tag, cls, text: r });
      }
    });
  }

  const rHost = document.getElementById('reviewsList');
  if (rHost) {
    rHost.innerHTML = reviewItems.length
      ? reviewItems.slice(0, 24).map(item => `
          <div class="review-card">
            <div style="margin-bottom:5px;"><span class="badge ${item.cls}">${item.tag}</span></div>
            <div>${esc(item.text)}</div>
          </div>`).join('')
      : '<div class="empty-state" style="grid-column:1/-1;"><div class="es-icon">📝</div><div class="es-title">当前筛选下暂无复盘总结</div><div class="es-sub">平仓成交后将自动生成 3 行结构化复盘（信号背景 / 持仓路径 / 结论）。</div></div>';
  }

  const unified = [];
  const t1Trades = D.trades || [];
  t1Trades.forEach((t, idx) => {
    const ep = parseUtcStrEpoch(t.closed_at || '');
    const rmNum = (t.r_multiple != null && t.r_multiple !== '') ? Number(t.r_multiple) : null;
    const dKey = registerDrawerItem(`t1tr_${idx}_${t.symbol}`, {
      kind: 't1_trade', trackLabel: '1号路·' + String(t.market || '').toUpperCase(), badgeCls: 'b-blue',
      signalId: '', symbol: t.symbol, side: t.side, status: t.exit_reason || '已平仓',
      entry: Number(t.entry_price || 0), exit: Number(t.exit_price || 0),
      tp: null, sl: t.init_stop ? Number(t.init_stop) : null,
      notional: Number(t.notional || 0), risk: Number(t.planned_risk || 0),
      feeIn: Number(t.fee_in || 0), feeOut: Number(t.fee_out || 0), fundingFee: Number(t.funding_fee || 0),
      grossPnl: t.gross_pnl != null ? Number(t.gross_pnl) : null,
      netPnl: Number(t.net_pnl || 0), rMultiple: rmNum,
      openedAt: fmtUtcToCst(t.opened_at || '', false), closedAt: fmtUtcToCst(t.closed_at || '', false),
      holdMin: null, reason: t.exit_reason || '-',
      ctx: { market: String(t.market || '').toUpperCase() },
      review: ((S.recent_reviews || []).slice().reverse().find(rv => rv.includes(t.symbol))) || '',
      raw: t,
    });
    unified.push({
      drawerKey: dKey, bookKey: 'track1', signalId: '',
      closed_at: fmtUtcToCst(t.closed_at || '', false), closed_ep: ep,
      book: '1号路·' + String(t.market || '').toUpperCase(), bookCls: 'b-blue',
      symbol: t.symbol, side: t.side,
      entry: Number(t.entry_price || 0), exit: Number(t.exit_price || 0),
      pnl: Number(t.net_pnl || 0), rNum: rmNum != null ? rmNum : -999,
      rMult: rmNum != null ? `${rmNum >= 0 ? '+' : ''}${rmNum.toFixed(2)}R` : '-',
      holdNum: 0, hold: '-', reason: t.exit_reason || '-',
    });
  });

  if (SIM.available && SIM.trades) {
    SIM.trades.forEach((t, idx) => {
      const bk = t.book || '';
      const rm = Number(t.r_multiple || 0);
      const pnl = Number(t.net_pnl_after_all_fees != null ? t.net_pnl_after_all_fees : (t.pnl || 0));
      const bookLabel = bk === 'sim6_15m' ? '2号路·15m主(双费)' : (bk === 'sim6_1m' ? '2号路·1m审(双费)' : '2号路·#4(双费)');
      const bookCls = bk === 'sim6_15m' ? 'b-amber' : (bk === 'sim6_1m' ? 'b-green' : 'b-purple');
      const ep = (parseUtcStrEpoch(String(t.closed_at || '').replace(' CST', '')) - 8 * 3600) || 0;
      const dKey = registerDrawerItem(`t2tr_${bk}_${idx}_${t.symbol}`, {
        kind: 't2_trade', trackLabel: bookLabel, badgeCls: bookCls,
        signalId: t.signal_id || '', symbol: t.symbol, side: t.side, status: t.reason || '已平仓',
        signalPrice: Number(t.signal_entry || 0), limitPrice: Number(t.limit || t.entry || 0),
        entry: Number(t.entry || 0), exit: Number(t.exit || 0),
        tp: t.tp != null ? Number(t.tp) : null, sl: t.sl != null ? Number(t.sl) : null,
        notional: Number(t.notional || 0), risk: Number(t.risk || 5),
        feeIn: Number(t.fee_in || 0), feeOut: Number(t.fee_out || 0), fundingFee: Number(t.funding_fee || 0),
        grossPnl: t.gross_pnl != null ? Number(t.gross_pnl) : null,
        netPnl: pnl, rMultiple: rm, mfePct: t.mfe_pct, maePct: t.mae_pct,
        openedAt: t.opened_at || '-', closedAt: t.closed_at || '-',
        holdMin: Number(t.hold_min || 0), reason: t.reason || '-',
        ctx: { fillModel: t.fill_model || '-', tier: t.tier || 'mid', mode: t.mode || 'normal', fillKline: t.fill_kline_open_time || '-', exitKline: t.exit_kline_open_time || '-' },
        review: ((SIM.state && SIM.state.recent_reviews) || []).slice().reverse().find(rv => rv.includes(t.symbol) && (t.signal_id ? rv.includes(t.signal_id) : true)) || '',
        raw: t,
      });
      unified.push({
        drawerKey: dKey, bookKey: bk, signalId: t.signal_id || '',
        closed_at: t.closed_at || '', closed_ep: ep,
        book: bookLabel, bookCls, symbol: t.symbol, side: t.side,
        entry: Number(t.entry || 0), exit: Number(t.exit || 0),
        pnl, rNum: rm, rMult: `${rm >= 0 ? '+' : ''}${rm.toFixed(2)}R`,
        holdNum: Number(t.hold_min || 0), hold: `${t.hold_min || 0}m`, reason: t.reason || '-',
      });
    });
  }

  // Optional archived v3.6 trades (clearly badged & isolated)
  if (SIM.available && SIM.legacy_v36 && Array.isArray(SIM.legacy_v36.trades)) {
    SIM.legacy_v36.trades.forEach((t, idx) => {
      const dual = Number(t.net_pnl_after_all_fees != null ? t.net_pnl_after_all_fees : (Number(t.pnl || 0) - Number(t.fee_in || 0)));
      const rm = t.risk ? (dual / Number(t.risk)) : 0;
      const ep = (parseUtcStrEpoch(String(t.closed_at || '').replace(' CST', '')) - 8 * 3600) || 0;
      const dKey = registerDrawerItem(`v36tr_${idx}_${t.symbol}`, {
        kind: 'v36_trade', trackLabel: '旧归档·v3.6', badgeCls: 'b-gray',
        signalId: t.signal_id || '', symbol: t.symbol, side: t.side, status: `v3.6归档(${t.reason || '-'})`,
        entry: Number(t.entry || 0), exit: Number(t.exit || 0),
        tp: t.tp != null ? Number(t.tp) : null, sl: t.sl != null ? Number(t.sl) : null,
        notional: Number(t.notional || 0), risk: Number(t.risk || 5),
        feeIn: Number(t.fee_in || 0), feeOut: Number(t.fee_out || 0), netPnl: dual, rMultiple: rm,
        mfePct: t.mfe_pct, maePct: t.mae_pct,
        openedAt: t.opened_at || '-', closedAt: t.closed_at || '-',
        holdMin: Number(t.hold_min || 0), reason: t.reason || '-',
        ctx: { note: '只读隔离的旧版 v3.6 历史交易，不计入 v3.7 样本。' },
        raw: t,
      });
      unified.push({
        drawerKey: dKey, bookKey: 'v36_legacy', signalId: t.signal_id || '',
        closed_at: t.closed_at || '', closed_ep: ep,
        book: '旧归档·v3.6', bookCls: 'b-gray', symbol: t.symbol, side: t.side,
        entry: Number(t.entry || 0), exit: Number(t.exit || 0),
        pnl: dual, rNum: rm, rMult: `${rm >= 0 ? '+' : ''}${rm.toFixed(2)}R`,
        holdNum: Number(t.hold_min || 0), hold: `${t.hold_min || 0}m`, reason: t.reason || '-',
      });
    });
  }

  // Apply search & dropdown filters (fallback to top review filter pill if book select is 'all')
  const q = ((document.getElementById('tradeSearch') || {}).value || '').trim().toUpperCase();
  const bookSel = ((document.getElementById('tradeBookSel') || {}).value || 'all');
  const sideSel = ((document.getElementById('tradeSideSel') || {}).value || 'all');
  const outSel = ((document.getElementById('tradeOutcomeSel') || {}).value || 'all');
  const rangeSel = ((document.getElementById('tradeRangeSel') || {}).value || 'all');
  const nowSec = Math.floor(Date.now() / 1000);

  let filtered = unified.filter(t => {
    if (bookSel !== 'all' && t.bookKey !== bookSel) return false;
    if (bookSel === 'all' && currentReviewFilter !== 'all' && t.bookKey !== currentReviewFilter) return false;
    if (bookSel === 'all' && currentReviewFilter === 'all' && t.bookKey === 'v36_legacy') return false;
    if (sideSel !== 'all' && t.side !== sideSel) return false;
    if (outSel === 'win' && t.pnl <= 0) return false;
    if (outSel === 'loss' && t.pnl > 0) return false;
    if (q && !String(t.symbol || '').toUpperCase().includes(q) && !String(t.signalId || '').toUpperCase().includes(q)) return false;
    if (rangeSel !== 'all') {
      const win = rangeSel === '24h' ? 86400 : (rangeSel === '7d' ? 604800 : 2592000);
      if (t.closed_ep && nowSec - t.closed_ep > win) return false;
    }
    return true;
  });

  const sDir = tradeSortDir === 'asc' ? 1 : -1;
  filtered.sort((a, b) => {
    if (tradeSortCol === 'pnl') return sDir * (a.pnl - b.pnl);
    if (tradeSortCol === 'r') return sDir * (a.rNum - b.rNum);
    if (tradeSortCol === 'hold') return sDir * (a.holdNum - b.holdNum);
    return sDir * ((a.closed_ep || 0) - (b.closed_ep || 0) || String(a.closed_at).localeCompare(String(b.closed_at)));
  });

  const metaEl = document.getElementById('tradesCountMeta');
  if (metaEl) metaEl.textContent = `筛选命中 ${filtered.length} 笔`;

  const tb = document.getElementById('tradesBody');
  if (tb) {
    tb.innerHTML = filtered.length
      ? filtered.map(t => `<tr class="clickable" onclick="openDetailDrawer('${esc(t.drawerKey)}')" title="点击查看完整详情抽屉">
          <td class="mono"><span class="sym-link" onclick="event.stopPropagation();openChart('${esc(t.symbol)}')">📈 ${esc(t.symbol)}</span></td>
          <td class="mono">${esc(t.closed_at)}</td>
          <td><span class="badge ${t.bookCls}">${esc(t.book)}</span></td>
          <td><span class="badge ${t.side === 'LONG' ? 'b-green' : 'b-red'}">${esc(t.side)}</span></td>
          <td class="mono">${fmtPx(t.entry)}</td>
          <td class="mono">${fmtPx(t.exit)}</td>
          <td class="mono ${t.pnl >= 0 ? 'pos' : 'neg'}"><b>${fmtMoney(t.pnl)}</b></td>
          <td class="mono ${t.pnl >= 0 ? 'pos' : 'neg'}"><b>${esc(t.rMult)}</b></td>
          <td class="mono">${esc(t.hold)}</td>
          <td>${esc(t.reason)}</td>
          <td><button class="btn btn-sm" onclick="event.stopPropagation();openTradeReplay('${esc(t.drawerKey)}')">🎬 回放</button></td>
        </tr>`).join('')
      : '<tr><td colspan="11" style="color:var(--muted);text-align:center;padding:22px;">当前筛选下暂无已平仓流水（请放宽条件或等待新平仓）</td></tr>';
  }
}

// =============================================================================
// TAB 7: Stage 1 Manual Calculator + localStorage Ledger
// =============================================================================
function loadManualLedger() {
  try { return JSON.parse(localStorage.getItem(MANUAL_KEY) || '[]'); } catch (e) { return []; }
}

function saveManualLedger(items) {
  localStorage.setItem(MANUAL_KEY, JSON.stringify(items));
  renderManualLedger();
}

function calcCopilot() {
  const sym = document.getElementById('cSym').value.trim().toUpperCase() || 'BTCUSDT';
  const side = document.getElementById('cSide').value;
  const eq = parseFloat(document.getElementById('cEq').value) || 0;
  const risk = parseFloat(document.getElementById('cRisk').value) || 0;
  const entry = parseFloat(document.getElementById('cEntry').value) || 0;
  const sl = parseFloat(document.getElementById('cSL').value) || 0;
  const tp1 = parseFloat(document.getElementById('cTP1').value) || 0;
  const tp2 = parseFloat(document.getElementById('cTP2').value) || 0;
  const box = document.getElementById('copilotResult');

  const riskPct = eq > 0 ? risk / eq * 100 : 0;
  const slDist = side === 'LONG' ? entry - sl : sl - entry;
  const tp1Dist = side === 'LONG' ? tp1 - entry : entry - tp1;
  const tp2Dist = side === 'LONG' ? tp2 - entry : entry - tp2;

  if (slDist <= 0 || tp1Dist <= 0 || tp2Dist <= 0 || entry <= 0) {
    lastCalcPlan = null;
    box.innerHTML = '<span class="badge b-red">❌ 价格顺序无效</span> 请检查入场价、止损与止盈方向是否一致。';
    return;
  }

  const rr1 = tp1Dist / slDist, rr2 = tp2Dist / slDist;
  const qty = risk / slDist, notional = qty * entry, margin5x = notional / 5;
  const q1 = qty / 3, q2 = qty - q1;
  const blended = q1 * tp1Dist + q2 * tp2Dist;
  const reqEntry = (tp2 + 2 * sl) / 3;

  let alerts = [];
  if (riskPct > 1.5001) alerts.push(`<span class="badge b-red">🚨 风险超标</span> 当前风险 $${risk.toFixed(2)} (${riskPct.toFixed(2)}%) > 1.5% 上限 ($${(eq * 0.015).toFixed(2)})`);
  if (rr2 < 2.0) alerts.push(`<span class="badge b-red">🚫 TP2 盈亏比不足</span> 当前 ${rr2.toFixed(2)}:1 < 2.0:1，需将入场价优化至 <b>${fmtPx(reqEntry)}</b> 或放弃`);
  const passed = alerts.length === 0;
  const status = passed ? '<span class="badge b-green">✅ 通过师傅全部规矩（可下单）</span>' : alerts.join('<br/>');

  lastCalcPlan = { sym, side, entry, sl, tp1, tp2, risk, rr2: Number(rr2.toFixed(2)), qty: Number(qty.toFixed(4)), notional: Number(notional.toFixed(1)), passed };

  box.innerHTML = `
    <div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px;margin-bottom:12px;">
      <div>${status}</div>
      <div class="filter-row">
        <button class="btn" onclick="openChart('${esc(sym)}')">📈 看 ${esc(sym)} K线</button>
        <button class="btn btn-primary" onclick="addPlanToLedger()">📌 记入手动台账</button>
      </div>
    </div>
    <div class="grid-4" style="margin-bottom:0;">
      <div><div class="meta">建议总仓位 (${esc(sym)})</div><div class="mono" style="font-size:18px;font-weight:700;">${qty.toFixed(4)}</div><div class="meta">名义 $${notional.toFixed(1)} · 5x保证金 $${margin5x.toFixed(1)}</div></div>
      <div><div class="meta">止损距离 / 风险占比</div><div class="mono" style="font-size:18px;font-weight:700;">${(slDist / entry * 100).toFixed(2)}%</div><div class="meta">风险 $${risk.toFixed(2)} (${riskPct.toFixed(2)}%)</div></div>
      <div><div class="meta">TP1 减仓 1/3 数量</div><div class="mono" style="font-size:18px;font-weight:700;">${q1.toFixed(4)}</div><div class="meta">盈亏比 ${rr1.toFixed(2)}:1 (非主目标)</div></div>
      <div><div class="meta">TP2 主目标 2/3 数量</div><div class="mono" style="font-size:18px;font-weight:700;">${q2.toFixed(4)}</div><div class="meta">盈亏比 <b>${rr2.toFixed(2)}:1</b> · 混合预估 +$${blended.toFixed(2)}</div></div>
    </div>`;
}

function addPlanToLedger() {
  if (!lastCalcPlan) return;
  const items = loadManualLedger();
  const ts = new Date().toISOString().slice(0, 16).replace('T', ' ');
  items.unshift({ id: Date.now(), ts, ...lastCalcPlan, status: 'OPEN', realizedPnl: null });
  saveManualLedger(items);
}

function settleManualTrade(id) {
  const val = prompt('请输入该笔手动交易的实结净盈亏 (USD，例如 +28.5 或 -14)：');
  if (val === null || val.trim() === '') return;
  const pnl = parseFloat(val);
  if (isNaN(pnl)) { alert('请输入有效数字'); return; }
  saveManualLedger(loadManualLedger().map(it => it.id === id ? { ...it, status: 'CLOSED', realizedPnl: pnl } : it));
}

function deleteManualTrade(id) { saveManualLedger(loadManualLedger().filter(it => it.id !== id)); }

function clearManualLedger() {
  if (!confirm('确认清空本地浏览器中的全部手动台账记录？')) return;
  saveManualLedger([]);
}

function exportManualCSV() {
  const items = loadManualLedger();
  if (!items.length) { alert('当前台账为空'); return; }
  const header = ['time,symbol,side,entry,sl,tp2,risk_usd,rr2,status,realized_pnl,r_mult'];
  items.forEach(it => {
    const rMult = (it.status === 'CLOSED' && it.risk > 0) ? (it.realizedPnl / it.risk).toFixed(2) : '';
    header.push([it.ts, it.sym, it.side, it.entry, it.sl, it.tp2, it.risk, it.rr2, it.status, it.realizedPnl ?? '', rMult].join(','));
  });
  downloadFile('stage1_manual_ledger.csv', header.join('\n'), 'text/csv;charset=utf-8;');
}

function renderManualLedger() {
  const items = loadManualLedger();
  const closed = items.filter(i => i.status === 'CLOSED' && typeof i.realizedPnl === 'number');
  const wins = closed.filter(i => i.realizedPnl > 0);
  const losses = closed.filter(i => i.realizedPnl <= 0);
  const net = closed.reduce((a, b) => a + b.realizedPnl, 0);
  const gw = wins.reduce((a, b) => a + b.realizedPnl, 0);
  const gl = Math.abs(losses.reduce((a, b) => a + b.realizedPnl, 0));
  const wr = closed.length ? (wins.length / closed.length * 100).toFixed(1) : '0.0';
  const exp = closed.length ? (net / closed.length) : 0;
  const pf = gl > 0 ? (gw / gl).toFixed(2) : (gw > 0 ? '∞' : '0.00');

  document.getElementById('manualKpis').innerHTML = `
    <div class="card"><div class="card-title"><span>手动已平仓 / 胜率</span></div><div class="big">${closed.length} 笔 · ${wr}%</div><div class="sub"><span>${wins.length}W / ${losses.length}L</span><span>在途 ${items.length - closed.length}</span></div></div>
    <div class="card"><div class="card-title"><span>手动累计净盈亏</span></div><div class="big ${net >= 0 ? 'pos' : 'neg'}">${fmtMoney(net)}</div><div class="sub"><span>数据保存在本机浏览器</span></div></div>
    <div class="card"><div class="card-title"><span>单笔期望 / PF</span></div><div class="big">${fmtMoney(exp)}</div><div class="sub"><span>盈亏因子 PF ${pf}</span></div></div>
    <div class="card"><div class="card-title"><span>纪律合规率</span></div><div class="big">${items.length ? Math.round(items.filter(i => i.passed).length / items.length * 100) : 100}%</div><div class="sub"><span>严格遵守以损定仓 + 2:1</span></div></div>
  `;

  document.getElementById('manualLedgerBody').innerHTML = items.length ? items.map(it => {
    const isClosed = it.status === 'CLOSED';
    const rMult = isClosed && it.risk > 0 ? (it.realizedPnl / it.risk).toFixed(2) + 'R' : '-';
    return `<tr>
      <td class="mono"><span class="sym-link" onclick="openChart('${esc(it.sym)}')">📈 ${esc(it.sym)}</span></td>
      <td class="mono">${esc(it.ts)}</td>
      <td><span class="badge ${it.side === 'LONG' ? 'b-green' : 'b-red'}">${esc(it.side)}</span></td>
      <td class="mono">${fmtPx(it.entry)} / ${fmtPx(it.sl)} / ${fmtPx(it.tp2)}</td>
      <td class="mono">$${Number(it.risk).toFixed(1)}</td>
      <td class="mono">${it.rr2}:1</td>
      <td><span class="badge ${isClosed ? 'b-gray' : 'b-blue'}">${isClosed ? '已结' : '进行中'}</span></td>
      <td class="mono ${isClosed ? (it.realizedPnl >= 0 ? 'pos' : 'neg') : ''}">${isClosed ? fmtMoney(it.realizedPnl) : '-'}</td>
      <td class="mono">${rMult}</td>
      <td>
        ${!isClosed ? `<button class="btn btn-sm btn-primary" onclick="settleManualTrade(${it.id})">结算</button>` : ''}
        <button class="btn btn-sm btn-danger" onclick="deleteManualTrade(${it.id})">删</button>
      </td>
    </tr>`;
  }).join('') : '<tr><td colspan="10" style="color:var(--muted);text-align:center;padding:18px;">暂无手动记录 — 在上方计算器核验通过后点击「记入手动台账」即可保存。</td></tr>';
}

// =============================================================================
// TAB 8: Risk & System Health
// =============================================================================
function renderHealth() {
  const el = document.getElementById('healthContainer');
  const t1Age = getTrack1AgeMin();
  const t2Age = getTrack2AgeMin();

  const leaders = ['crypto', 'us', 'hk'].map(k => {
    const ri = (S.sleeves[k] && S.sleeves[k].regime_info) || {};
    const dist = ri.ema50 > 0 ? ((ri.close - ri.ema50) / ri.ema50 * 100) : 0;
    const cls = ri.regime === 'BULL' ? 'b-green' : (ri.regime === 'BEAR' ? 'b-red' : 'b-gray');
    return `<div class="kv-row">
      <span><b>${k.toUpperCase()}</b> · ${esc(ri.leader || '-')}</span>
      <span class="mono">日线昨收 ${ri.close ? fmtPx(ri.close) : '-'} vs EMA50 ${ri.ema50 ? fmtPx(ri.ema50) : '-'} (${dist >= 0 ? '+' : ''}${dist.toFixed(2)}%)</span>
      <span class="badge ${cls}">${esc(ri.regime || 'N/A')}</span>
    </div>`;
  }).join('');

  const simCard = SIM.available && SIM.state ? `
    <div class="card">
      <div class="card-title"><span>⚡ 工作流 2：muse_sim6.yml (15 分钟周期)</span><span class="badge ${t2Age != null && t2Age > 20 ? 'b-amber' : 'b-green'}">${t2Age != null && t2Age > 20 ? `⚠️ ${t2Age}m前` : '运行正常'}</span></div>
      <div class="kv-row"><span>账本版本 / 启用时间</span><span class="mono">${esc(SIM.ledger_version || 'v3.7')} · ${esc(SIM.state.v37_started_at || '-')}</span></div>
      <div class="kv-row"><span>累计轮次</span><span class="mono">#${SIM.state.cycles}</span></div>
      <div class="kv-row"><span>最近同步 (CST)</span><span class="mono">${esc(SIM.state.last_updated)}</span></div>
      <div class="kv-row"><span>币安合约动态池</span><span class="mono">${SIM.state.pool_size || 0} 个 (前40 · 24h≥$30M)</span></div>
      <div class="kv-row"><span>BTC 4h 动量门 / #4模式</span><span class="mono">${(SIM.state.btc_ctx || {}).chg_4h ?? 0}% (${esc((SIM.state.btc_ctx || {}).trend || 'NONE')}) · ${esc(SIM.state.sim4_mode || 'normal')}</span></div>
      <div class="kv-row"><span>情报源同步</span><span class="mono">${esc(INTEL.updated_at || '待同步')} (${(INTEL.lives || []).length}快讯/${(INTEL.macro_events || []).length}宏观/${(INTEL.earnings || []).length}财报)</span></div>
    </div>` : `
    <div class="card">
      <div class="card-title"><span>⚡ 工作流 2：muse_sim6.yml</span><span class="badge b-amber">待首次运行</span></div>
      <div class="meta">推送后每 15 分钟自动执行。</div>
    </div>`;

  el.innerHTML = `
    <div class="grid-2">
      <div class="card">
        <div class="card-title"><span>📈 工作流 1：paper_trade.yml (每小时 :05 UTC)</span><span class="badge ${t1Age != null && t1Age > 75 ? 'b-amber' : 'b-green'}">${t1Age != null && t1Age > 75 ? `⚠️ ${t1Age}m前` : '运行正常'}</span></div>
        <div class="kv-row"><span>累计轮次</span><span class="mono">#${S.cycles}</span></div>
        <div class="kv-row"><span>最近同步 (CST)</span><span class="mono">${esc(fmtUtcToCst(S.last_updated, false))}</span></div>
        <div class="kv-row"><span>三市场总持仓</span><span class="mono">${['crypto','us','hk'].reduce((a,k)=>a+Object.keys(S.sleeves[k].positions||{}).length, 0)} 仓</span></div>
        <div class="kv-row"><span>风控内核</span><span class="mono">Exp #46 Combo C + RiskGuard</span></div>
        <div class="kv-row"><span>并发防冲突锁</span><span class="badge b-green">trading-v2-repo-push</span></div>
      </div>
      ${simCard}
    </div>

    <div class="grid-2">
      <div class="card">
        <div class="section-h"><span>🧭 宏观大盘 EMA50 环境仪</span></div>
        ${leaders}
      </div>
      <div class="card">
        <div class="section-h"><span>🔒 双轨铁律与安全边界</span></div>
        <div class="kv-row"><span>API 权限边界</span><span class="badge b-green">仅公共行情 · 零交易密钥</span></div>
        <div class="kv-row"><span>1号路在途风险上限</span><span class="mono">单池 ≤ 3.0% · 跳空 ≤ 3.0%</span></div>
        <div class="kv-row"><span>1号路财报避雷</span><span class="mono">美/港股财报前 ≤ 3 天禁开仓</span></div>
        <div class="kv-row"><span>2号路参数冻结铁律</span><span class="badge b-amber">1%偏离 · 30m有效 · TP1.5%/SL2%</span></div>
        <div class="kv-row"><span>2号路双账本口径</span><span class="mono">v3.7-aligned-15m / v3.7-audit-1m</span></div>
        <div class="kv-row"><span>2号路评判终点</span><span class="mono">100 笔限价成交平仓</span></div>
      </div>
    </div>
  `;
}

// =============================================================================
// GLOBAL SLIDE-OVER DETAIL DRAWER
// =============================================================================
function openDetailDrawer(key) {
  const item = DRAWER_REGISTRY[key];
  if (!item) { showToast('未找到该条目详情', 1800); return; }
  currentDrawerKey = key;
  const head = document.getElementById('drawerHead');
  const body = document.getElementById('drawerBody');
  const foot = document.getElementById('drawerFoot');
  const bd = document.getElementById('drawerBackdrop');
  const dr = document.getElementById('detailDrawer');
  if (!head || !body || !foot || !bd || !dr) return;

  const isTrade = item.kind === 't1_trade' || item.kind === 't2_trade' || item.kind === 'v36_trade';
  const pnl = item.netPnl != null ? Number(item.netPnl) : null;

  head.innerHTML = `<div style="min-width:0;">
    <div style="display:flex;flex-wrap:wrap;align-items:center;gap:6px;">
      <b class="mono" style="font-size:18px;color:#f8fafc;">${esc(item.symbol || '-')}</b>
      <span class="badge ${item.badgeCls || 'b-gray'}">${esc(item.trackLabel || '')}</span>
      <span class="badge ${item.side === 'LONG' ? 'b-green' : 'b-red'}">${esc(item.side || '-')}</span>
      <span class="badge b-blue">${esc(item.status || '-')}</span>
    </div>
    ${item.signalId ? `<div style="margin-top:7px;">${renderSigIdChip(item.signalId, true)}</div>` : ''}
  </div>
  <button class="btn btn-sm" onclick="closeDetailDrawer()" aria-label="关闭详情">✕</button>`;

  const kv = (k, v, cls) => `<div class="kv-row"><span>${k}</span><span class="mono ${cls || ''}" style="text-align:right;word-break:break-all;">${v}</span></div>`;

  // Core Prices & Risk
  let priceHtml = `<div class="drawer-section">
    <div class="drawer-section-h"><span>💵 价格与风控参数</span></div>
    ${item.signalPrice > 0 ? kv('信号价 (#4)', fmtPx(item.signalPrice)) : ''}
    ${item.limitPrice > 0 ? kv('反向限价单价', `${fmtPx(item.limitPrice)}${item.offsetPct != null ? ` (${item.offsetPct >= 0 ? '+' : ''}${item.offsetPct.toFixed(2)}%)` : ''}`) : ''}
    ${item.entry > 0 ? kv('成交 / 开仓价', fmtPx(item.entry)) : ''}
    ${item.exit > 0 ? kv('出场平仓价', fmtPx(item.exit)) : (item.last > 0 ? kv('当前快照价', fmtPx(item.last)) : '')}
    ${item.tp != null && item.tp > 0 ? kv('止盈 TP', fmtPx(item.tp), 'pos') : ''}
    ${item.sl != null && item.sl > 0 ? kv('止损 SL', fmtPx(item.sl), 'neg') : ''}
    ${item.distSl != null ? kv('距止损距离', `${item.distSl.toFixed(2)}%${item.locked ? ' 🔒已锁利' : (item.distSl < 3 ? ' 🔴危险' : '')}`, item.distSl < 3 && !item.locked ? 'neg' : '') : ''}
    ${item.notional ? kv('名义仓位', `$${Number(item.notional).toFixed(2)}`) : ''}
    ${item.risk ? kv('计划风险预算', `$${Number(item.risk).toFixed(2)}`) : ''}
    ${item.mfePct != null ? kv('MFE / MAE', `+${Number(item.mfePct || 0).toFixed(2)}% / ${Number(item.maePct || 0).toFixed(2)}%`) : ''}
  </div>`;

  // Fee & PnL Breakdown
  let pnlHtml = `<div class="drawer-section">
    <div class="drawer-section-h"><span>🧾 费用与盈亏拆解</span></div>
    ${item.grossPnl != null ? kv('毛盈亏 (Gross)', fmtMoney(item.grossPnl), item.grossPnl >= 0 ? 'pos' : 'neg') : ''}
    ${item.feeIn ? kv('开仓手续费', `-$${Number(item.feeIn).toFixed(4)}`) : ''}
    ${item.feeOut ? kv('平仓手续费', `-$${Number(item.feeOut).toFixed(4)}`) : ''}
    ${item.fundingFee ? kv('资金费', `-$${Number(item.fundingFee).toFixed(4)}`) : ''}
    ${pnl != null ? kv(isTrade ? '净盈亏 (扣费后)' : '当前浮动盈亏', `<b>${fmtMoney(pnl)}</b>`, pnl >= 0 ? 'pos' : 'neg') : ''}
    ${item.rMultiple != null ? kv('R 倍数', `${item.rMultiple >= 0 ? '+' : ''}${item.rMultiple.toFixed(2)}R`, item.rMultiple >= 0 ? 'pos' : 'neg') : ''}
    ${item.signalTime ? kv('信号时间', esc(item.signalTime)) : ''}
    ${item.placedAt ? kv('挂单时间', esc(item.placedAt)) : ''}
    ${item.expiresAt ? kv('到期时间', esc(item.expiresAt)) : ''}
    ${item.openedAt ? kv('开仓 / 成交时间', esc(item.openedAt)) : ''}
    ${item.closedAt ? kv('平仓时间', esc(item.closedAt)) : ''}
    ${item.holdMin ? kv('持仓时长', `${item.holdMin} 分钟`) : ''}
  </div>`;

  // Entry Context & Filter Gates
  const ctx = item.ctx || {};
  const ctxKeys = Object.entries(ctx).filter(([, v]) => v != null && v !== '' && v !== '-');
  const ctxLabels = {
    market: '所属市场', regime: '大盘 EMA50 环境', leader: '大盘龙头', atr: 'ATR%',
    tier: '币种档位', mode: '#4 信号模式', fillModel: '成交判定模型', distPct: '距成交价差',
    universeRank: '动态池排名', chg1h: '1h涨跌%', chg15m: '15m涨跌%', k1h: '1h K线时间',
    k15m: '15m K线时间', btc4h: 'BTC 4h%', btcTrend: 'BTC趋势', corr48h: '48h相关性',
    corrNote: '相关性说明', atrPct: 'ATR%', costPct: '成本%', costRatio: 'ATR/成本比',
    fillKline: '成交K线', exitKline: '出场K线', note: '备注',
  };
  let ctxHtml = ctxKeys.length ? `<div class="drawer-section">
    <div class="drawer-section-h"><span>🔬 入场指标与过滤门结果</span></div>
    ${ctxKeys.map(([k, v]) => kv(ctxLabels[k] || k, esc(String(v)))).join('')}
  </div>` : '';

  // Dual-book comparison inside Drawer whenever signal_id matches alignment
  let dualHtml = '';
  let al = item.signalId ? ((SIM.signal_alignment || []).find(a => a.signal_id === item.signalId)) : null;
  if (al) {
    const b15 = al.book_15m || {}, b1 = al.book_1m || {};
    dualHtml = `<div class="drawer-section">
      <div class="drawer-section-h"><span>⚖️ 双账本同信号对照 (${esc(formatReadableSigId(item.signalId))})</span></div>
      <div class="dual-cmp-cols" style="margin-top:2px;">
        <div class="dual-side-col">
          <div class="badge b-amber" style="margin-bottom:4px;">15m 主账本</div>
          <div class="meta">状态: <b>${esc(b15.is_closed ? b15.exit_reason : (b15.fill_status || '-'))}</b></div>
          <div class="meta mono">成: ${esc(b15.filled_at ? String(b15.filled_at).slice(5, 16) : '-')}</div>
          <div class="meta mono">出: ${esc(b15.exit_at ? String(b15.exit_at).slice(5, 16) : '-')}</div>
          <div class="mono" style="font-weight:700;margin-top:3px;">${b15.net_pnl_after_all_fees != null ? fmtMoney(b15.net_pnl_after_all_fees) : '-'}</div>
        </div>
        <div class="dual-side-col">
          <div class="badge b-green" style="margin-bottom:4px;">1m 审计账本</div>
          <div class="meta">状态: <b>${esc(b1.is_closed ? b1.exit_reason : (b1.fill_status || '-'))}</b></div>
          <div class="meta mono">成: ${esc(b1.filled_at ? String(b1.filled_at).slice(5, 16) : '-')}</div>
          <div class="meta mono">出: ${esc(b1.exit_at ? String(b1.exit_at).slice(5, 16) : '-')}</div>
          <div class="mono" style="font-weight:700;margin-top:3px;">${b1.net_pnl_after_all_fees != null ? fmtMoney(b1.net_pnl_after_all_fees) : '-'}</div>
        </div>
      </div>
    </div>`;
  }

  let revHtml = `<div class="drawer-section">
    <div class="drawer-section-h"><span>📝 复盘结论</span></div>
    <div class="meta" style="white-space:pre-wrap;line-height:1.55;color:#cbd5e1;">${esc(item.review || (isTrade ? `出场原因：${item.reason || '-'}；净盈亏 ${fmtMoney(pnl || 0)}。` : '当前条目尚未平仓，待触发 TP / SL / 反转退出后自动生成复盘结论。'))}</div>
  </div>`;

  body.innerHTML = priceHtml + pnlHtml + ctxHtml + dualHtml + revHtml;

  foot.innerHTML = `
    ${isTrade ? `<button class="btn btn-primary" onclick="openTradeReplay('${esc(key)}')">🎬 交易路径回放</button>` : ''}
    <button class="btn" onclick="closeDetailDrawer();openChart('${esc(item.symbol || 'BTCUSDT')}')">📈 打开 TradingView K线</button>
    <button class="btn" onclick="copyText(JSON.stringify(DRAWER_REGISTRY['${esc(key)}'].raw || DRAWER_REGISTRY['${esc(key)}'], null, 2), '详情 JSON')">📋 复制 JSON</button>`;

  bd.classList.add('open');
  dr.classList.add('open');
}

function closeDetailDrawer() {
  const bd = document.getElementById('drawerBackdrop');
  const dr = document.getElementById('detailDrawer');
  if (bd) bd.classList.remove('open');
  if (dr) dr.classList.remove('open');
  currentDrawerKey = null;
}

// =============================================================================
// INTERACTIVE TRADE REPLAY MODAL (Binance public klines + offline fallback)
// =============================================================================
function buildOfflineReplayBars(item) {
  const entry = Number(item.entry || item.limitPrice || 100);
  const exit = Number(item.exit || entry);
  const sig = Number(item.signalPrice || entry);
  const mult = item.side === 'LONG' ? 1 : -1;
  const mfePct = item.mfePct != null ? Math.abs(Number(item.mfePct)) : Math.max(0.4, Math.abs((exit - entry) / entry * 100));
  const maePct = item.maePct != null ? -Math.abs(Number(item.maePct)) : -Math.max(0.4, 0.6);
  const mfePx = entry * (1 + mult * mfePct / 100);
  const maePx = entry * (1 + mult * maePct / 100);
  const anchors = [
    { px: sig, lbl: '信号出现' },
    { px: Number(item.limitPrice || entry), lbl: '挂单价' },
    { px: entry, lbl: '成交入场' },
    { px: maePx, lbl: `MAE (${maePct.toFixed(2)}%)` },
    { px: mfePx, lbl: `MFE (+${mfePct.toFixed(2)}%)` },
    { px: exit, lbl: `出场 (${item.reason || '平仓'})` },
  ];
  const bars = [];
  const stepsPerLeg = 5;
  for (let i = 0; i < anchors.length - 1; i++) {
    const a = anchors[i], b = anchors[i + 1];
    for (let j = 0; j < stepsPerLeg; j++) {
      const t = j / stepsPerLeg;
      const px = a.px + (b.px - a.px) * t;
      const nextPx = a.px + (b.px - a.px) * ((j + 1) / stepsPerLeg);
      const wiggle = Math.abs(nextPx - px) * 0.35 + entry * 0.001;
      bars.push({
        tLabel: j === 0 ? a.lbl : `路径点 #${bars.length + 1}`,
        stage: a.lbl,
        o: px, c: nextPx,
        h: Math.max(px, nextPx) + wiggle,
        l: Math.min(px, nextPx) - wiggle,
      });
    }
  }
  bars.push({ tLabel: '最终出场', stage: `出场 (${item.reason || '平仓'})`, o: exit, c: exit, h: exit, l: exit });
  return bars;
}

function openTradeReplay(key) {
  const item = DRAWER_REGISTRY[key];
  if (!item) { showToast('未找到回放交易数据'); return; }
  stopReplayTimer();
  replayState = {
    item,
    bars: buildOfflineReplayBars(item),
    idx: 0,
    playing: false,
    speed: 1,
    timer: null,
    source: 'offline',
    keyMarkers: [],
  };
  const bd = document.getElementById('replayBackdrop');
  if (bd) bd.classList.add('open');
  renderReplayModal();

  // Optional non-blocking fetch of real public Binance klines for *USDT symbols
  const sym = String(item.symbol || '').toUpperCase();
  if (typeof fetch === 'function' && sym.endsWith('USDT')) {
    const startEp = (parseUtcStrEpoch(String(item.openedAt || '').replace(' CST', '')) - (String(item.openedAt || '').includes('CST') ? 8 * 3600 : 0)) - 1800;
    const endEp = (parseUtcStrEpoch(String(item.closedAt || '').replace(' CST', '')) - (String(item.closedAt || '').includes('CST') ? 8 * 3600 : 0)) + 1800;
    if (startEp > 0 && endEp > startEp) {
      const interval = (endEp - startEp) > 86400 * 3 ? '1h' : ((endEp - startEp) > 14400 ? '5m' : '1m');
      const url = `https://data-api.binance.vision/api/v3/klines?symbol=${encodeURIComponent(sym)}&interval=${interval}&startTime=${Math.floor(startEp * 1000)}&endTime=${Math.floor(endEp * 1000)}&limit=180`;
      const ctrl = typeof AbortController !== 'undefined' ? new AbortController() : null;
      const to = ctrl ? setTimeout(() => ctrl.abort(), 3800) : null;
      fetch(url, ctrl ? { signal: ctrl.signal } : {})
        .then(r => r.ok ? r.json() : null)
        .then(data => {
          if (to) clearTimeout(to);
          if (!Array.isArray(data) || data.length < 5 || replayState.item !== item) return;
          replayState.bars = data.map(k => {
            const d = new Date(k[0] + 8 * 3600 * 1000);
            const pad = n => String(n).padStart(2, '0');
            return {
              tLabel: `${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())} ${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}`,
              stage: `${interval} K线`,
              o: Number(k[1]), h: Number(k[2]), l: Number(k[3]), c: Number(k[4]),
            };
          });
          replayState.source = `binance_${interval}`;
          replayState.idx = 0;
          renderReplayModal();
        })
        .catch(() => { if (to) clearTimeout(to); });
    }
  }
}

function closeTradeReplay() {
  stopReplayTimer();
  const bd = document.getElementById('replayBackdrop');
  if (bd) bd.classList.remove('open');
}

function stopReplayTimer() {
  if (replayState.timer) { clearInterval(replayState.timer); replayState.timer = null; }
  replayState.playing = false;
}

function toggleReplayPlay() {
  if (replayState.playing) {
    stopReplayTimer();
  } else {
    if (replayState.idx >= replayState.bars.length - 1) replayState.idx = 0;
    replayState.playing = true;
    const ms = replayState.speed === 5 ? 90 : (replayState.speed === 2 ? 210 : 420);
    replayState.timer = setInterval(() => {
      if (replayState.idx >= replayState.bars.length - 1) {
        stopReplayTimer();
        renderReplayModal();
        return;
      }
      replayState.idx++;
      renderReplayChartAndHud();
    }, ms);
  }
  renderReplayModal();
}

function resetReplay() {
  stopReplayTimer();
  replayState.idx = 0;
  renderReplayModal();
}

function setReplaySpeed(sp) {
  const wasPlaying = replayState.playing;
  stopReplayTimer();
  replayState.speed = sp;
  if (wasPlaying) toggleReplayPlay();
  else renderReplayModal();
}

function scrubReplay(v) {
  replayState.idx = Math.max(0, Math.min(replayState.bars.length - 1, Number(v) || 0));
  renderReplayChartAndHud();
}

function renderReplayModal() {
  const modal = document.getElementById('replayModal');
  if (!modal || !replayState.item) return;
  const it = replayState.item;
  const srcBadge = replayState.source === 'offline'
    ? '<span class="badge b-amber">📊 离线关键节点回放（基于真实入场/MFE/MAE/出场价）</span>'
    : `<span class="badge b-green">🌐 币安实时 ${esc(replayState.source.replace('binance_', ''))} K线回放</span>`;
  modal.innerHTML = `
    <div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px;margin-bottom:8px;">
      <div style="display:flex;flex-wrap:wrap;align-items:center;gap:7px;">
        <b class="mono" style="font-size:17px;">🎬 ${esc(it.symbol)} 交易回放</b>
        <span class="badge ${it.badgeCls || 'b-blue'}">${esc(it.trackLabel || '')}</span>
        <span class="badge ${it.side === 'LONG' ? 'b-green' : 'b-red'}">${esc(it.side)}</span>
        <span class="mono ${(it.netPnl || 0) >= 0 ? 'pos' : 'neg'}"><b>${fmtMoney(it.netPnl || 0)}</b></span>
        ${srcBadge}
      </div>
      <button class="btn btn-sm" onclick="closeTradeReplay()">✕ 关闭</button>
    </div>
    <div class="replay-hud" id="replayHud"></div>
    <div class="replay-chart-wrap" id="replayChartWrap"></div>
    <div class="replay-controls">
      <button class="btn btn-primary" onclick="toggleReplayPlay()">${replayState.playing ? '⏸ 暂停' : '▶ 播放'}</button>
      <button class="btn" onclick="resetReplay()">↺ 重播</button>
      <button class="fbtn ${replayState.speed === 1 ? 'active' : ''}" onclick="setReplaySpeed(1)">1x</button>
      <button class="fbtn ${replayState.speed === 2 ? 'active' : ''}" onclick="setReplaySpeed(2)">2x</button>
      <button class="fbtn ${replayState.speed === 5 ? 'active' : ''}" onclick="setReplaySpeed(5)">5x</button>
      <input type="range" id="replayScrub" min="0" max="${Math.max(0, replayState.bars.length - 1)}" value="${replayState.idx}" style="flex:1;min-width:140px;" oninput="scrubReplay(this.value)" />
    </div>
  `;
  renderReplayChartAndHud();
}

function renderReplayChartAndHud() {
  const wrap = document.getElementById('replayChartWrap');
  const hud = document.getElementById('replayHud');
  const scrub = document.getElementById('replayScrub');
  const it = replayState.item;
  const bars = replayState.bars;
  if (!wrap || !it || !bars.length) return;
  if (scrub) scrub.value = String(replayState.idx);

  const cur = bars[replayState.idx] || bars[0];
  const entry = Number(it.entry || 1);
  const mult = it.side === 'LONG' ? 1 : -1;
  const relPct = entry > 0 ? (mult * (cur.c - entry) / entry * 100) : 0;
  if (hud) {
    hud.innerHTML = `<span>进度 <b>${replayState.idx + 1}/${bars.length}</b> · ${esc(cur.tLabel)} (${esc(cur.stage)})</span>
      <span>价格 <b>${fmtPx(cur.c)}</b> · 相对入场 <b class="${relPct >= 0 ? 'pos' : 'neg'}">${relPct >= 0 ? '+' : ''}${relPct.toFixed(2)}%</b></span>
      <span>入 ${fmtPx(it.entry)} → 出 ${fmtPx(it.exit)} (${esc(it.reason || '-')})</span>`;
  }

  const W = 860, H = 310, padL = 68, padR = 76, padT = 20, padB = 26;
  const refPrices = [it.signalPrice, it.limitPrice, it.entry, it.tp, it.sl, it.exit].filter(v => v != null && Number(v) > 0).map(Number);
  const lows = bars.map(b => b.l), highs = bars.map(b => b.h);
  const minP = Math.min(...lows, ...refPrices) * 0.999;
  const maxP = Math.max(...highs, ...refPrices) * 1.001;
  const span = Math.max(1e-6, maxP - minP);
  const x = i => padL + (i / Math.max(1, bars.length - 1)) * (W - padL - padR);
  const y = p => padT + (1 - (p - minP) / span) * (H - padT - padB);

  const drawRef = (val, lbl, col) => {
    if (!val || val <= 0) return '';
    const yp = y(val).toFixed(1);
    return `<line x1="${padL}" y1="${yp}" x2="${W - padR}" y2="${yp}" stroke="${col}" stroke-width="1" stroke-dasharray="4 4" opacity="0.8"/>
      <text x="${W - padR + 4}" y="${(Number(yp) + 3).toFixed(1)}" fill="${col}" font-size="10.5">${lbl} ${fmtPx(val)}</text>`;
  };

  const visible = bars.slice(0, replayState.idx + 1);
  const candleW = Math.max(3, Math.min(12, (W - padL - padR) / Math.max(6, bars.length) * 0.65));
  const candles = visible.map((b, i) => {
    const cx = x(i);
    const up = b.c >= b.o;
    const col = up ? '#10b981' : '#ef4444';
    const top = Math.min(y(b.o), y(b.c));
    const bh = Math.max(2, Math.abs(y(b.c) - y(b.o)));
    return `<line x1="${cx.toFixed(1)}" y1="${y(b.h).toFixed(1)}" x2="${cx.toFixed(1)}" y2="${y(b.l).toFixed(1)}" stroke="${col}" stroke-width="1.2"/>
      <rect x="${(cx - candleW / 2).toFixed(1)}" y="${top.toFixed(1)}" width="${candleW.toFixed(1)}" height="${bh.toFixed(1)}" fill="${col}" rx="1"/>`;
  }).join('');

  const path = visible.map((b, i) => (i === 0 ? 'M' : 'L') + x(i).toFixed(1) + ',' + y(b.c).toFixed(1)).join(' ');
  const curX = x(replayState.idx).toFixed(1);
  const curY = y(cur.c).toFixed(1);

  wrap.innerHTML = `<svg id="replaySvg" viewBox="0 0 ${W} ${H}" style="width:100%;height:100%;">
    ${drawRef(it.signalPrice, '信号', '#94a3b8')}
    ${drawRef(it.limitPrice, '限价', '#a855f7')}
    ${drawRef(it.entry, '入场', '#3b82f6')}
    ${drawRef(it.tp, 'TP', '#10b981')}
    ${drawRef(it.sl, 'SL', '#ef4444')}
    ${drawRef(it.exit, '出场', '#f59e0b')}
    ${candles}
    <path d="${path}" fill="none" stroke="#e2e8f0" stroke-width="1.6" opacity="0.65"/>
    <circle cx="${curX}" cy="${curY}" r="5" fill="#fbbf24" stroke="#fff" stroke-width="1.5"/>
    <text x="6" y="${padT + 8}" fill="#94a3b8" font-size="10.5">${fmtPx(maxP)}</text>
    <text x="6" y="${H - padB}" fill="#94a3b8" font-size="10.5">${fmtPx(minP)}</text>
    <text x="${padL}" y="${H - 7}" fill="#94a3b8" font-size="10.5">${esc(bars[0].tLabel)}</text>
    <text x="${W - padR - 80}" y="${H - 7}" fill="#94a3b8" font-size="10.5">${esc(bars[bars.length - 1].tLabel)}</text>
  </svg>`;
}

// =============================================================================
// TAB 7: ISOLATED PARAMETER SANDBOX (Never touches real ledgers or parameters!)
// =============================================================================
function mulberry32(seed) {
  let a = seed >>> 0;
  return function() {
    a |= 0; a = a + 0x6D2B79F5 | 0;
    let t = Math.imul(a ^ a >>> 15, 1 | a);
    t = t + Math.imul(t ^ t >>> 7, 61 | t) ^ t;
    return ((t ^ t >>> 14) >>> 0) / 4294967296;
  };
}

function loadPresetSim6Sandbox() {
  const set = (id, v) => { const el = document.getElementById(id); if (el) el.value = String(v); };
  set('sbWr', 60); set('sbTp', 1.5); set('sbSl', 2.0); set('sbNot', 250); set('sbFee', 0.05); set('sbN', 100);
  renderSandbox();
}

function rerollSandbox() {
  sandboxSeed = Math.floor(Math.random() * 1000000) + 1;
  renderSandbox();
}

function renderSandbox() {
  const host = document.getElementById('sandboxCard');
  if (!host) return;
  const getV = (id, def) => {
    const el = document.getElementById(id);
    return el ? Number(el.value) : def;
  };
  if (!document.getElementById('sbWr')) {
    host.innerHTML = `
      <div class="section-h">
        <span>🧪 模拟演算沙盒（数学期望与蒙特卡洛路径推演）</span>
        <div class="filter-row">
          <button class="btn btn-sm" onclick="loadPresetSim6Sandbox()">载入 #6 冻结参数参考</button>
          <button class="btn btn-sm btn-primary" onclick="rerollSandbox()">🎲 重新模拟</button>
        </div>
      </div>
      <div class="sandbox-banner">⚠️ 独立模拟演算区：以下滑块与蒙特卡洛路径仅为数学敏感性演示，绝不修改任何线上策略参数或真实账本，不作为策略有效性结论。</div>
      <div class="sandbox-sliders">
        <div class="slider-row"><div class="slider-head"><span>假设胜率 WR</span><span class="slider-val" id="sbWrVal">60%</span></div><input type="range" id="sbWr" min="30" max="80" step="1" value="60" oninput="renderSandbox()"/></div>
        <div class="slider-row"><div class="slider-head"><span>止盈 TP %</span><span class="slider-val" id="sbTpVal">1.50%</span></div><input type="range" id="sbTp" min="0.5" max="5.0" step="0.1" value="1.5" oninput="renderSandbox()"/></div>
        <div class="slider-row"><div class="slider-head"><span>止损 SL %</span><span class="slider-val" id="sbSlVal">2.00%</span></div><input type="range" id="sbSl" min="0.5" max="5.0" step="0.1" value="2.0" oninput="renderSandbox()"/></div>
        <div class="slider-row"><div class="slider-head"><span>单笔名义仓位 ($)</span><span class="slider-val" id="sbNotVal">$250</span></div><input type="range" id="sbNot" min="50" max="1000" step="25" value="250" oninput="renderSandbox()"/></div>
        <div class="slider-row"><div class="slider-head"><span>单边手续费 (%)</span><span class="slider-val" id="sbFeeVal">0.05%</span></div><input type="range" id="sbFee" min="0" max="0.15" step="0.01" value="0.05" oninput="renderSandbox()"/></div>
        <div class="slider-row"><div class="slider-head"><span>模拟样本笔数 N</span><span class="slider-val" id="sbNVal">100</span></div><input type="range" id="sbN" min="20" max="300" step="10" value="100" oninput="renderSandbox()"/></div>
      </div>
      <div class="grid-4" id="sandboxKpis" style="margin-bottom:10px;"></div>
      <div class="chart-box" id="sandboxChart" style="height:220px;"></div>`;
  }

  const wrPct = getV('sbWr', 60);
  const tpPct = getV('sbTp', 1.5);
  const slPct = getV('sbSl', 2.0);
  const notional = getV('sbNot', 250);
  const feeSidePct = getV('sbFee', 0.05);
  const nTrades = getV('sbN', 100);

  const setTxt = (id, t) => { const e = document.getElementById(id); if (e) e.textContent = t; };
  setTxt('sbWrVal', `${wrPct}%`);
  setTxt('sbTpVal', `${tpPct.toFixed(2)}%`);
  setTxt('sbSlVal', `${slPct.toFixed(2)}%`);
  setTxt('sbNotVal', `$${notional}`);
  setTxt('sbFeeVal', `${feeSidePct.toFixed(2)}%`);
  setTxt('sbNVal', `${nTrades}`);

  const feeRT = notional * (feeSidePct / 100) * 2;
  const winNet = notional * (tpPct / 100) - feeRT;
  const lossNet = -(notional * (slPct / 100) + feeRT);
  const wr = wrPct / 100;
  const beWr = (Math.abs(lossNet) / (winNet + Math.abs(lossNet))) * 100;
  const exp = wr * winNet + (1 - wr) * lossNet;
  const pf = ((1 - wr) * Math.abs(lossNet)) > 0 ? ((wr * Math.max(0, winNet)) / ((1 - wr) * Math.abs(lossNet))) : 0;

  // 20 Monte Carlo paths
  const rng = mulberry32(sandboxSeed);
  const paths = [];
  const maxDds = [];
  for (let p = 0; p < 20; p++) {
    let eq = 1400, peak = 1400, mdd = 0;
    const arr = [eq];
    for (let i = 0; i < nTrades; i++) {
      eq += (rng() < wr ? winNet : lossNet);
      if (eq > peak) peak = eq;
      if (eq - peak < mdd) mdd = eq - peak;
      arr.push(eq);
    }
    paths.push(arr);
    maxDds.push(mdd);
  }
  maxDds.sort((a, b) => a - b);
  const medDd = maxDds[Math.floor(maxDds.length / 2)] || 0;

  const kpiHost = document.getElementById('sandboxKpis');
  if (kpiHost) {
    kpiHost.innerHTML = `
      <div class="card" style="background:var(--panel-2);padding:10px 12px;"><div class="meta">含双边费盈亏平衡胜率</div><div class="big" style="font-size:21px;">${beWr.toFixed(1)}%</div><div class="meta">双边费 $${feeRT.toFixed(2)}/笔</div></div>
      <div class="card" style="background:var(--panel-2);padding:10px 12px;"><div class="meta">单笔理论净期望</div><div class="big ${exp >= 0 ? 'pos' : 'neg'}" style="font-size:21px;">${fmtMoney(exp)}</div><div class="meta">PF ${pf.toFixed(2)}</div></div>
      <div class="card" style="background:var(--panel-2);padding:10px 12px;"><div class="meta">${nTrades} 笔预期净盈亏</div><div class="big ${exp >= 0 ? 'pos' : 'neg'}" style="font-size:21px;">${fmtMoney(exp * nTrades)}</div><div class="meta">起始假设 $1,400</div></div>
      <div class="card" style="background:var(--panel-2);padding:10px 12px;"><div class="meta">蒙特卡洛最大回撤中位</div><div class="big neg" style="font-size:21px;">${fmtMoney(medDd)}</div><div class="meta">20 条随机路径</div></div>`;
  }

  const chartHost = document.getElementById('sandboxChart');
  if (chartHost) {
    const W = 920, H = 205, padL = 62, padR = 16, padT = 16, padB = 24;
    const allV = paths.flat().concat([1400]);
    const minV = Math.min(...allV), maxV = Math.max(...allV);
    const span = Math.max(10, maxV - minV);
    const x = i => padL + (i / Math.max(1, nTrades)) * (W - padL - padR);
    const y = v => padT + (1 - (v - minV) / span) * (H - padT - padB);
    const pathLines = paths.map(arr => {
      const d = arr.map((v, i) => (i === 0 ? 'M' : 'L') + x(i).toFixed(1) + ',' + y(v).toFixed(1)).join(' ');
      const endCol = arr[arr.length - 1] >= 1400 ? '#10b981' : '#ef4444';
      return `<path d="${d}" fill="none" stroke="${endCol}" stroke-width="1.2" opacity="0.34"/>`;
    }).join('');
    const medLine = `M${x(0).toFixed(1)},${y(1400).toFixed(1)} L${x(nTrades).toFixed(1)},${y(1400 + exp * nTrades).toFixed(1)}`;
    chartHost.innerHTML = `<svg id="sandboxSvg" viewBox="0 0 ${W} ${H}" style="width:100%;height:100%;">
      <line x1="${padL}" y1="${y(1400).toFixed(1)}" x2="${W - padR}" y2="${y(1400).toFixed(1)}" stroke="#64748b" stroke-dasharray="4 4"/>
      ${pathLines}
      <path d="${medLine}" fill="none" stroke="#93c5fd" stroke-width="2.4" stroke-dasharray="6 3"/>
      <text x="${padL}" y="12" fill="#93c5fd" font-size="11">虚线 = 理论期望路径 ｜ 绿/红 = 20 条蒙特卡洛随机模拟路径</text>
      <text x="6" y="${padT + 6}" fill="#94a3b8" font-size="10.5">$${maxV.toFixed(0)}</text>
      <text x="6" y="${H - padB}" fill="#94a3b8" font-size="10.5">$${minV.toFixed(0)}</text>
      <text x="${padL}" y="${H - 6}" fill="#94a3b8" font-size="10.5">0笔</text>
      <text x="${W - padR - 42}" y="${H - 6}" fill="#94a3b8" font-size="10.5">${nTrades}笔</text>
    </svg>`;
  }
}

// =============================================================================
// SAFE BOOT, ERROR BOUNDARIES, LIVE TICKER & KEYBOARD SHORTCUTS
// =============================================================================
function bootConsole() {
  const errBanner = document.getElementById('bootErrorBanner');
  try {
    if (!window.__PAPER_DATA__ || !window.__PAPER_DATA__.state) {
      throw new Error('未检测到有效的数据快照 (__PAPER_DATA__)，请检查构建脚本。');
    }
    const jobs = [
      ['topAlertBanner', renderHeaderAndAlerts, '顶部状态栏与告警'],
      ['tab-track1', renderTrack1, '1号路·日线趋势'],
      ['sim6Container', renderTrack2, '2号路·Muse #6'],
      ['usSpotlightGrid', renderUsSpotlight, '美国重磅数据倒计时'],
      ['newsStream', renderNewsStream, '7x24快讯'],
      ['macroBody', renderMacroCalendar, '宏观经济日历'],
      ['earnBody', renderEarningsCalendar, '财报日历'],
      ['earningsBanner', renderEarningsBanner, '财报避雷横幅'],
      ['radarBody', renderRadar, '动态突破雷达'],
      ['reviewsList', renderReviews, '复盘与流水'],
      ['copilotResult', calcCopilot, 'Stage 1 计算器'],
      ['manualLedgerBody', renderManualLedger, 'Stage 1 手动台账'],
      ['sandboxCard', renderSandbox, '模拟演算沙盒'],
      ['healthContainer', renderHealth, '风控与体检'],
    ];
    jobs.forEach(([id, fn, lbl]) => {
      RENDER_RETRY_MAP[id] = { fn, label: lbl };
      safeRender(id, fn, lbl);
    });
    if (errBanner) errBanner.classList.add('hidden');
  } catch (fatal) {
    if (errBanner) {
      errBanner.classList.remove('hidden');
      errBanner.innerHTML = `<b>🚨 终端初始化异常：</b>${esc(fatal && fatal.message ? fatal.message : String(fatal))} <button class="btn btn-sm btn-primary" style="margin-left:8px;" onclick="bootConsole()">🔄 重新渲染</button>`;
    }
  }

  tickLiveCountdowns();
  if (liveTickerId) clearInterval(liveTickerId);
  liveTickerId = setInterval(tickLiveCountdowns, 1000);
  setInterval(() => {
    safeRender('topAlertBanner', renderHeaderAndAlerts, '顶部告警刷新');
    safeRender('usSpotlightGrid', renderUsSpotlight, '宏观倒计时刷新');
  }, 60000);

  if (typeof document !== 'undefined' && document.addEventListener) {
    document.addEventListener('keydown', ev => {
      if (ev.key === 'Escape') {
        closeTradeReplay();
        closeDetailDrawer();
        const drop = document.getElementById('quickSearchDrop');
        if (drop) drop.classList.add('hidden');
      } else if (ev.key === '/' && document.activeElement && !['INPUT','TEXTAREA','SELECT'].includes(document.activeElement.tagName)) {
        ev.preventDefault();
        const qs = document.getElementById('quickSearchInput');
        if (qs && qs.focus) qs.focus();
      }
    });
    document.addEventListener('click', ev => {
      const qsWrap = ev.target && ev.target.closest ? ev.target.closest('.quick-search-wrap') : null;
      if (!qsWrap) {
        const drop = document.getElementById('quickSearchDrop');
        if (drop) drop.classList.add('hidden');
      }
    });
  }
}

bootConsole();
</script>
</body>
</html>
"""


def write_web_console_html(state: Dict, equity_csv: str, trades_csv: str, html_out_path: str) -> None:
    """Generate self-contained dark-mode 8-tab dual-engine + TradingView + WallstreetCN console (v3.7)."""
    os.makedirs(os.path.dirname(html_out_path), exist_ok=True)
    state_dir = os.path.dirname(equity_csv) if equity_csv else os.path.join(os.path.dirname(html_out_path), "..", "state")
    if "last_updated_epoch" not in state:
        ep = _parse_utc_epoch(state.get("last_updated", ""))
        if ep is not None:
            state = dict(state)
            state["last_updated_epoch"] = int(ep)
    gen_epoch = int(time.time())
    gen_cst = datetime.fromtimestamp(gen_epoch, tz=timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S CST")
    eq_hist = _load_equity_history(equity_csv)
    t1_trades = _load_trades(trades_csv)
    payload = {
        "ui_version": "v4.0 Showcase",
        "generated_at_cst": gen_cst,
        "generated_at_epoch": gen_epoch,
        "state": state,
        "equity_history": eq_hist,
        "trades": t1_trades,
        "track1_summary": _compute_track1_closed_summary(state, t1_trades, eq_hist),
        "track1_rules": _build_track1_rules_spec(state),
        "sim46": _load_sim46_bundle(state_dir),
        "market_intel": _load_market_intel(state_dir),
    }
    data_json = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    html = _WEB_CONSOLE_TEMPLATE.replace("__PAPER_DATA_JSON__", data_json)
    with open(html_out_path, "w", encoding="utf-8") as f:
        f.write(html)
