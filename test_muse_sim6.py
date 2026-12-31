"""
Section 6 Mandatory Acceptance Tests for Muse #4/#6 v3.7 Dual-Book Engine.
Must pass 100% before deploying to GitHub Actions.
"""

from muse_sim6 import (
    BOOK_VERSION_15M,
    BOOK_VERSION_1M,
    EVAL_TARGET_TRADES,
    build_sim6_pending_order,
    calc_close_pnl,
    calc_close_pnl_full,
    check_limit_fill,
    check_limit_fill_15m_muse,
    check_limit_fill_strict_1m,
    check_position_exit,
    compute_and_validate_offset,
    compute_dual_book_divergence,
    compute_sim6_book_metrics,
    compute_sim6_tp_sl,
    determine_sim4_mode,
    dispatch_signal_to_sim6_books,
    get_rt_cost_pct,
    get_symbol_tier,
    has_active_sim6_symbol,
    init_state,
)


def _sample_entry_ctx():
    return {
        "chg_1h_pct": 1.8,
        "chg_15m_pct": 0.4,
        "btc_4h_pct": 0.3,
        "btc_trend": "NONE",
        "btc_price": 90000.0,
        "corr_48h": 0.42,
        "corr_note": "顺BTC趋势或无趋势放行",
        "atr_pct": 2.1,
        "cost_pct": 0.45,
        "cost_ratio": 4.67,
        "is_extra": False,
        "is_wild": False,
    }


def test_case_1_limit_and_tp_sl_prices():
    # Case 1a: #4 LONG @ 100 -> #6 SHORT @ 101, TP = 99.485, SL = 103.02
    ord_s = build_sim6_pending_order("LONG", 100.0, "BTCUSDT", 250.0, 5.0, "major", 1000, {})
    assert ord_s["side"] == "SHORT"
    assert abs(ord_s["limit"] - 101.0) < 1e-9
    tp_s, sl_s = compute_sim6_tp_sl(ord_s["side"], ord_s["limit"])
    assert abs(tp_s - 99.485) < 1e-6, f"Expected 99.485 got {tp_s}"
    assert abs(sl_s - 103.02) < 1e-6, f"Expected 103.02 got {sl_s}"

    # Case 1b: #4 SHORT @ 100 -> #6 LONG @ 99, TP = 100.485, SL = 97.02
    ord_l = build_sim6_pending_order("SHORT", 100.0, "BTCUSDT", 250.0, 5.0, "major", 1000, {})
    assert ord_l["side"] == "LONG"
    assert abs(ord_l["limit"] - 99.0) < 1e-9
    tp_l, sl_l = compute_sim6_tp_sl(ord_l["side"], ord_l["limit"])
    assert abs(tp_l - 100.485) < 1e-6, f"Expected 100.485 got {tp_l}"
    assert abs(sl_l - 97.02) < 1e-6, f"Expected 97.02 got {sl_l}"


def test_case_2_dual_fee_accounting():
    # Standard $250 notional: fee_in=0.125, fee_out=0.125
    # TP +1.5%: gross = +3.75, exit-fee-only = +3.62/+3.63, dual-fee net = +3.50
    tp = calc_close_pnl_full("LONG", 100.0, 101.5, 250.0)
    assert abs(tp["gross_pnl"] - 3.75) < 1e-6
    assert abs(tp["fee_in"] - 0.125) < 1e-6
    assert abs(tp["fee_out"] - 0.125) < 1e-6
    assert tp["pnl_after_exit_fee"] in (3.62, 3.63)
    assert abs(tp["net_pnl_after_all_fees"] - 3.50) < 1e-6

    # SL -2.0%: gross = -5.00, dual-fee net = -5.25
    sl = calc_close_pnl_full("LONG", 100.0, 98.0, 250.0)
    assert abs(sl["gross_pnl"] - (-5.0)) < 1e-6
    assert abs(sl["net_pnl_after_all_fees"] - (-5.25)) < 1e-6

    # Backward-compatible tuple helper
    g, fo, rec = calc_close_pnl("LONG", 100.0, 101.5, 250.0)
    assert abs(g - 3.75) < 1e-6 and abs(fo - 0.125) < 1e-6 and rec in (3.62, 3.63)

    # Wild $125 notional: fee_in=0.0625, fee_out=0.0625, TP net=+1.75, SL net=-2.625
    w_tp = calc_close_pnl_full("SHORT", 100.0, 98.5, 125.0)
    assert abs(w_tp["fee_in"] - 0.0625) < 1e-6
    assert abs(w_tp["net_pnl_after_all_fees"] - 1.75) < 1e-6
    w_sl = calc_close_pnl_full("SHORT", 100.0, 102.0, 125.0)
    assert abs(w_sl["net_pnl_after_all_fees"] - (-2.625)) < 1e-6

    # Cash reconciliation equation with dual-fee metrics
    st = init_state()
    book = st["sim6_1m"]
    fee_in_1 = 250.0 * 0.0005
    book["cash"] -= fee_in_1
    book["cash"] += tp["_gross_raw"] - tp["_fee_out_raw"]
    fee_in_2 = 250.0 * 0.0005
    book["cash"] -= fee_in_2
    book["positions"]["ETHUSDT#2"] = {
        "symbol": "ETHUSDT", "side": "LONG", "entry": 100.0, "last_price": 99.0,
        "notional": 250.0, "fee_in": fee_in_2, "signal_epoch": 1000, "opened_epoch": 1060,
    }
    closed = [{
        "book": "sim6_1m", "limit_fill": True, "symbol": "BTCUSDT", "side": "LONG",
        "fee_in": 0.125, "fee_out": 0.125, "gross_pnl": 3.75,
        "pnl_after_exit_fee": 3.63, "net_pnl_after_all_fees": 3.50,
        "signal_epoch": 100, "filled_epoch": 160, "exit_epoch": 500,
    }]
    m = compute_sim6_book_metrics(book, closed, "sim6_1m", "strict_1m", BOOK_VERSION_1M)
    assert abs(m["net_pnl"] - 3.50) < 1e-6
    assert abs(m["reconcile_diff"]) < 0.02, f"Expected ~0 reconcile_diff got {m['reconcile_diff']}"
    assert m["target_trades"] == 100 and EVAL_TARGET_TRADES == 100
    assert m["lookahead_violations"] == 0


def test_case_3_signal_only_modes_and_dispatch():
    st = init_state()
    assert determine_sim4_mode(st["sim4"]) == "normal"

    # Full (#4 has 4 open positions)
    for i, s in enumerate(["AAAUSDT", "BBBUSDT", "CCCUSDT", "DDDUSDT"]):
        st["sim4"]["positions"][s] = {"symbol": s, "side": "LONG", "entry": 10.0, "last_price": 10.0, "notional": 250.0}
    mode_full = determine_sim4_mode(st["sim4"])
    assert mode_full == "signal_only_满仓"

    cash_before = st["sim4"]["cash"]
    entries_before = st["sim4"]["entries_today"]
    now_ep = 1_700_000_000
    sig = {
        "signal_id": f"SOLUSDT_{now_ep}",
        "symbol": "SOLUSDT",
        "side": "LONG",
        "entry_px": 100.0,
        "tier": "major",
        "is_extra": False,
        "is_wild": False,
        "entry_ctx": _sample_entry_ctx(),
    }
    row, _ = dispatch_signal_to_sim6_books(st, sig, mode_full, now_ep)
    assert row["mode"] == "signal_only_满仓"
    assert row["sim4_opened"] is False
    assert "SOLUSDT" not in st["sim4"]["positions"]
    assert abs(st["sim4"]["cash"] - cash_before) < 1e-9  # NO fee deducted on #4!
    assert st["sim4"]["entries_today"] == entries_before  # NO entries_today bump!
    assert st["sim4"]["cooldowns"]["SOLUSDT"] == now_ep + 3600  # 1h cooldown applied!
    assert len(st["sim6_15m"]["pending_orders"]) == 1
    assert len(st["sim6_1m"]["pending_orders"]) == 1
    assert row["book_15m"]["fill_status"] == "pending"
    assert row["book_1m"]["fill_status"] == "pending"

    # Halted overrides full/cap
    st["sim4"]["halted_day"] = True
    assert determine_sim4_mode(st["sim4"]) == "signal_only_熔断"

    # Daily cap (20 entries)
    st2 = init_state()
    st2["sim4"]["entries_today"] = 20
    assert determine_sim4_mode(st2["sim4"]) == "signal_only_达日上限"


def test_case_4_sim6_duplicate_skip():
    st = init_state()
    now_ep = 1_700_000_000
    sig = {
        "signal_id": f"BTCUSDT_{now_ep}",
        "symbol": "BTCUSDT",
        "side": "LONG",
        "entry_px": 100.0,
        "tier": "major",
        "is_extra": False,
        "is_wild": False,
        "entry_ctx": _sample_entry_ctx(),
    }
    # First dispatch places pending orders in both books
    dispatch_signal_to_sim6_books(st, sig, "normal", now_ep)
    assert has_active_sim6_symbol(st["sim6_15m"], "BTCUSDT") == "pending"
    assert has_active_sim6_symbol(st["sim6_1m"], "BTCUSDT") == "pending"

    # Second dispatch with BTCUSDT already pending in 15m and open position in 1m
    st["sim6_1m"]["pending_orders"] = []
    st["sim6_1m"]["positions"]["BTCUSDT#1"] = {"symbol": "BTCUSDT", "side": "SHORT", "entry": 101.0, "notional": 250.0}
    assert has_active_sim6_symbol(st["sim6_1m"], "BTCUSDT") == "position"

    sig2 = dict(sig, signal_id=f"BTCUSDT_{now_ep + 900}")
    row2, _ = dispatch_signal_to_sim6_books(st, sig2, "normal", now_ep + 900)
    assert len(st["sim6_15m"]["pending_orders"]) == 1  # NO duplicate added
    assert len(st["sim6_1m"]["pending_orders"]) == 0   # NO duplicate added
    assert st["sim6_15m"]["stats"]["orders_skipped_dup"] == 1
    assert st["sim6_1m"]["stats"]["orders_skipped_dup"] == 1
    assert row2["book_15m"]["fill_status"] == "skipped_duplicate"
    assert row2["book_1m"]["fill_status"] == "skipped_duplicate"
    assert "挂单" in row2["book_15m"]["skip_reason"]
    assert "持仓" in row2["book_1m"]["skip_reason"]


def test_case_5_lookahead_and_dual_fill_models():
    # placed at 1700000500 (inside a 15m bar starting at 1700000100)
    placed = 1_700_000_500
    ord15 = build_sim6_pending_order("LONG", 100.0, "BTCUSDT", 250.0, 5.0, "major", placed, {}, fill_model="15m_touch")
    ord1m = build_sim6_pending_order("LONG", 100.0, "BTCUSDT", 250.0, 5.0, "major", placed, {}, fill_model="strict_1m")

    # Section 3.3A (15m_touch):
    # - bar ending before placed (candle_start + 900 <= placed) is skipped
    # - overlapping bar (candle_start + 900 > placed) fills at candle_start
    # - bar starting after expires stops
    k15 = [
        {"open_time": (placed - 1000) * 1000, "close_time": (placed - 101) * 1000, "open": 100.0, "high": 105.0, "low": 99.0, "close": 100.0},
        {"open_time": (placed - 400) * 1000, "close_time": (placed + 499) * 1000, "open": 100.0, "high": 101.2, "low": 99.8, "close": 100.5},
    ]
    st15, fe15 = check_limit_fill_15m_muse(ord15, k15, now_epoch=placed + 900)
    assert st15 == "FILLED" and fe15 == placed - 400, f"Expected FILLED@{placed-400}, got {st15}@{fe15}"

    # Section 3.3A expiry check
    k15_miss = [
        {"open_time": (placed - 400) * 1000, "close_time": (placed + 499) * 1000, "open": 100.0, "high": 100.8, "low": 99.8, "close": 100.2},
        {"open_time": (placed + 1860) * 1000, "close_time": (placed + 2759) * 1000, "open": 100.5, "high": 105.0, "low": 100.0, "close": 104.0},
    ]
    st15e, fe15e = check_limit_fill_15m_muse(ord15, k15_miss, now_epoch=placed + 1805)
    assert st15e == "EXPIRED" and fe15e is None

    # Section 3.3B (strict_1m): MUST REJECT any 1m bar with open_time < placed_epoch * 1000 (even 1s earlier!)
    k1m_pre = [
        {"open_time": (placed - 1) * 1000, "close_time": (placed + 58) * 1000, "open": 100.0, "high": 102.0, "low": 99.9, "close": 101.5},
        {"open_time": (placed - 60) * 1000, "close_time": (placed - 1) * 1000, "open": 100.0, "high": 103.0, "low": 99.9, "close": 102.0},
    ]
    st1m_rej, fe1m_rej = check_limit_fill_strict_1m(ord1m, k1m_pre, now_epoch=placed + 1805)
    assert st1m_rej == "EXPIRED" and fe1m_rej is None, f"1m bar open_time < placed MUST NOT fill, got {st1m_rej}@{fe1m_rej}"

    # Wrapper respects strict_after_signal=True
    st_wrap, fe_wrap = check_limit_fill(ord1m, k1m_pre, now_epoch=placed + 1805, strict_after_signal=True)
    assert st_wrap == "EXPIRED" and fe_wrap is None

    # 1m bar with open_time >= placed_epoch * 1000 fills at bar open_time
    k1m_ok = [
        {"open_time": (placed - 1) * 1000, "close_time": (placed + 58) * 1000, "open": 100.0, "high": 105.0, "low": 99.9, "close": 101.0},
        {"open_time": (placed + 120) * 1000, "close_time": (placed + 179) * 1000, "open": 100.5, "high": 101.1, "low": 100.3, "close": 101.0},
    ]
    st1m_ok, fe1m_ok = check_limit_fill_strict_1m(ord1m, k1m_ok, now_epoch=placed + 200)
    assert st1m_ok == "FILLED" and fe1m_ok == placed + 120 and fe1m_ok >= placed

    # 1m post-fill exit: skips fill bar (open_time <= opened_epoch * 1000), SL wins dual touch, exit_epoch > filled_epoch
    pos_1m = {
        "symbol": "BTCUSDT", "side": "SHORT", "entry": 101.0, "tp": 99.485, "sl": 103.02,
        "notional": 250.0, "opened_epoch": fe1m_ok,
    }
    exit_bars = [
        {"open_time": fe1m_ok * 1000, "close_time": (fe1m_ok + 59) * 1000, "open": 101.0, "high": 110.0, "low": 90.0, "close": 101.0},
        {"open_time": (fe1m_ok + 60) * 1000, "close_time": (fe1m_ok + 119) * 1000, "open": 101.0, "high": 103.5, "low": 99.0, "close": 100.0},
    ]
    ex = check_position_exit(pos_1m, exit_bars)
    assert ex is not None and ex["reason"] == "SL"
    assert abs(ex["exit_price"] - 103.02) < 1e-6
    assert ex["exit_epoch"] > fe1m_ok

    # Same dual-touch check on 15m exit
    pos_15m = dict(pos_1m, opened_epoch=1_700_000_000)
    ex15_bars = [
        {"open_time": 1_700_000_000 * 1000, "close_time": 1_700_000_899 * 1000, "open": 101.0, "high": 105.0, "low": 95.0, "close": 101.0},
        {"open_time": 1_700_000_900 * 1000, "close_time": 1_700_001_799 * 1000, "open": 101.0, "high": 103.5, "low": 99.0, "close": 100.0},
    ]
    ex15 = check_position_exit(pos_15m, ex15_bars)
    assert ex15 is not None and ex15["reason"] == "SL" and ex15["exit_epoch"] > 1_700_000_000


def test_tier_and_cost_gate_classification():
    for s in ("BTCUSDT", "ETHUSDT", "SOLUSDT"):
        assert get_symbol_tier(s) == "major"
        assert get_rt_cost_pct(s) == 0.25

    # CRITICAL Section 1.5 check: HYPEUSDT uses thin 1.25% cost gate YET remains tier="mid" (risk 5U)!
    assert get_symbol_tier("HYPEUSDT") == "mid"
    assert get_rt_cost_pct("HYPEUSDT") == 1.25

    assert get_symbol_tier("PUMPUSDT") == "wild"
    assert get_rt_cost_pct("PUMPUSDT") == 1.25
    assert get_symbol_tier("XAUUSDT") == "mid"
    assert get_rt_cost_pct("XAUUSDT") == 0.45
    assert get_symbol_tier("LINKUSDT") == "mid"
    assert get_rt_cost_pct("LINKUSDT") == 0.45

    st = init_state()
    assert st["book_versions"]["sim6_15m"] == BOOK_VERSION_15M
    assert st["book_versions"]["sim6_1m"] == BOOK_VERSION_1M


def test_case_7_offset_validation_and_invalid_isolation():
    # Checklist Item 1: +1% / -1% valid; 0.2% invalid and isolated from clean metrics
    off_l, ok_l = compute_and_validate_offset("LONG", 100.0, 101.0)
    assert abs(off_l - 1.0) < 1e-6 and ok_l is True
    off_s, ok_s = compute_and_validate_offset("SHORT", 100.0, 99.0)
    assert abs(off_s - (-1.0)) < 1e-6 and ok_s is True
    off_bad, ok_bad = compute_and_validate_offset("SHORT", 12.2044, 12.18)
    assert ok_bad is False and abs(off_bad - (-0.20)) < 0.02

    st = init_state()
    trades = [
        {"book": "sim6_15m", "limit_fill": True, "symbol": "AVAXUSDT", "offset_valid": False,
         "gross_pnl": 3.75, "fee_in": 0.125, "fee_out": 0.125, "net_pnl_after_all_fees": 3.50},
        {"book": "sim6_15m", "limit_fill": True, "symbol": "BTCUSDT", "offset_valid": True,
         "gross_pnl": -5.0, "fee_in": 0.125, "fee_out": 0.125, "net_pnl_after_all_fees": -5.25},
    ]
    m = compute_sim6_book_metrics(st["sim6_15m"], trades, "sim6_15m", "15m_touch", BOOK_VERSION_15M)
    assert m["invalid_offset_count"] == 1
    assert m["closed_sample"] == 1 and abs(m["net_pnl"] - (-5.25)) < 1e-6


def test_case_8_31min_pending_auto_expires():
    # Checklist Item 2: 31-minute-old untouched pending order MUST become EXPIRED
    placed = 1_700_000_000
    now_ep = placed + 31 * 60
    ord6 = build_sim6_pending_order("SHORT", 100.0, "WLDUSDT", 250.0, 5.0, "mid", placed, {}, fill_model="strict_1m")
    assert ord6["expires_epoch"] == placed + 1800
    k1m_untouched = [
        {"open_time": (placed + m * 60) * 1000, "close_time": (placed + m * 60 + 59) * 1000,
         "open": 100.0, "high": 100.5, "low": 99.3, "close": 100.1}
        for m in range(1, 32)
    ]
    st_1m, fe_1m = check_limit_fill_strict_1m(ord6, k1m_untouched, now_epoch=now_ep)
    assert st_1m == "EXPIRED" and fe_1m is None

    st = init_state()
    st["sim6_1m"]["pending_orders"].append(ord6)
    m_stale = compute_sim6_book_metrics(st["sim6_1m"], [], "sim6_1m", "strict_1m", BOOK_VERSION_1M, data_updated_epoch=now_ep)
    assert m_stale["stale_pending_count"] == 1
    st["sim6_1m"]["pending_orders"] = []
    st["sim6_1m"]["stats"]["orders_expired"] += 1
    m_clean = compute_sim6_book_metrics(st["sim6_1m"], [], "sim6_1m", "strict_1m", BOOK_VERSION_1M, data_updated_epoch=now_ep)
    assert m_clean["stale_pending_count"] == 0 and m_clean["orders_expired"] == 1


def test_case_9_15m_vs_1m_independent_divergence():
    # Checklist Item 6: Containing 15m bar touched limit BEFORE placed_epoch,
    # while post-signal 1m bars never touched -> 15m FILLS, 1m EXPIRES, divergence table catches it!
    placed = 1_700_000_500
    ord15 = build_sim6_pending_order("LONG", 100.0, "STRKUSDT", 250.0, 5.0, "mid", placed, {}, signal_id="STRKUSDT_1", fill_model="15m_touch")
    ord1m = build_sim6_pending_order("LONG", 100.0, "STRKUSDT", 250.0, 5.0, "mid", placed, {}, signal_id="STRKUSDT_1", fill_model="strict_1m")

    k15 = [{"open_time": (placed - 400) * 1000, "close_time": (placed + 499) * 1000, "open": 100.0, "high": 101.5, "low": 99.5, "close": 100.1}]
    k1m = [
        {"open_time": (placed - 120) * 1000, "close_time": (placed - 61) * 1000, "open": 100.0, "high": 101.5, "low": 99.8, "close": 100.0},
        {"open_time": (placed + 60) * 1000, "close_time": (placed + 119) * 1000, "open": 100.0, "high": 100.7, "low": 99.8, "close": 100.2},
    ]
    st15, fe15 = check_limit_fill_15m_muse(ord15, k15, now_epoch=placed + 1900)
    st1m, fe1m = check_limit_fill_strict_1m(ord1m, k1m, now_epoch=placed + 1900)
    assert st15 == "FILLED" and fe15 == placed - 400
    assert st1m == "EXPIRED" and fe1m is None

    div = compute_dual_book_divergence([{
        "signal_id": "STRKUSDT_1",
        "signal_time": "2027-01-01 04:00:00 CST",
        "symbol": "STRKUSDT",
        "book_15m": {"fill_status": "filled", "is_closed": False},
        "book_1m": {"fill_status": "expired", "is_closed": False},
    }])
    assert div["filled_15m_not_1m_count"] == 1
    assert div["filled_1m_not_15m_count"] == 0
    assert div["total_divergent_count"] == 1


if __name__ == "__main__":
    test_case_1_limit_and_tp_sl_prices()
    test_case_2_dual_fee_accounting()
    test_case_3_signal_only_modes_and_dispatch()
    test_case_4_sim6_duplicate_skip()
    test_case_5_lookahead_and_dual_fill_models()
    test_tier_and_cost_gate_classification()
    test_case_7_offset_validation_and_invalid_isolation()
    test_case_8_31min_pending_auto_expires()
    test_case_9_15m_vs_1m_independent_divergence()
    print("ALL 9 v3.7 ACCEPTANCE TEST SUITES PASSED!")
