"""
Section 4.4 Mandatory Acceptance Tests for Muse #6 Counter-Limit Engine.
Must pass 100% before launching paper trading.
"""

from muse_sim6 import (
    build_sim6_pending_order,
    calc_close_pnl,
    check_limit_fill,
    check_position_exit,
    compute_sim6_tp_sl,
)


def test_case_1_long_to_short_limit():
    # 1. #4 做多 @ 100 -> #6 做空挂单 101; 成交后 TP = 99.485, SL = 103.02
    ord6 = build_sim6_pending_order("LONG", 100.0, "BTCUSDT", 250.0, 5.0, "standard", 1000, {})
    assert ord6["side"] == "SHORT"
    assert abs(ord6["limit"] - 101.0) < 1e-9
    tp, sl = compute_sim6_tp_sl(ord6["side"], ord6["limit"])
    assert abs(tp - 99.485) < 1e-6, f"Expected 99.485 got {tp}"
    assert abs(sl - 103.02) < 1e-6, f"Expected 103.02 got {sl}"


def test_case_2_short_to_long_limit():
    # 2. #4 做空 @ 100 -> #6 做多挂单 99; 成交后 TP = 100.485, SL = 97.02
    ord6 = build_sim6_pending_order("SHORT", 100.0, "BTCUSDT", 250.0, 5.0, "standard", 1000, {})
    assert ord6["side"] == "LONG"
    assert abs(ord6["limit"] - 99.0) < 1e-9
    tp, sl = compute_sim6_tp_sl(ord6["side"], ord6["limit"])
    assert abs(tp - 100.485) < 1e-6, f"Expected 100.485 got {tp}"
    assert abs(sl - 97.02) < 1e-6, f"Expected 97.02 got {sl}"


def test_case_3_pending_expires_after_30m():
    # 3. 挂单 30 分钟内价格没触及挂单价 -> 过期，无持仓、无盈亏
    placed = 1_700_000_000
    ord6 = build_sim6_pending_order("LONG", 100.0, "ETHUSDT", 250.0, 5.0, "standard", placed, {})
    klines = [
        {"open_time": (placed - 300) * 1000, "close_time": (placed + 600) * 1000, "open": 100.0, "high": 100.8, "low": 99.5, "close": 100.2},
        {"open_time": (placed + 600) * 1000, "close_time": (placed + 1500) * 1000, "open": 100.2, "high": 100.99, "low": 99.9, "close": 100.5},
        {"open_time": (placed + 1860) * 1000, "close_time": (placed + 2760) * 1000, "open": 100.5, "high": 105.0, "low": 100.0, "close": 104.0},
    ]
    status, fill_ep = check_limit_fill(ord6, klines, now_epoch=placed + 1805)
    assert status == "EXPIRED" and fill_ep is None, f"Expected EXPIRED got {status}"


def test_case_4_same_bar_dual_touch_sl_wins():
    # 4. 持仓期间某根 15m K 线同时触及 TP 和 SL -> 按止损平仓（保守）
    opened = 1_700_000_000
    pos = {
        "symbol": "BTCUSDT", "side": "SHORT", "entry": 101.0, "tp": 99.485, "sl": 103.02,
        "notional": 250.0, "opened_epoch": opened,
    }
    klines = [
        # Bar containing opened_epoch -> MUST be skipped!
        {"open_time": opened * 1000, "close_time": (opened + 899) * 1000, "open": 101.0, "high": 105.0, "low": 95.0, "close": 101.0},
        # Next bar touches BOTH TP (99.485) and SL (103.02) -> SL MUST win
        {"open_time": (opened + 900) * 1000, "close_time": (opened + 1799) * 1000, "open": 101.0, "high": 103.5, "low": 99.0, "close": 100.0},
    ]
    ex = check_position_exit(pos, klines)
    assert ex is not None and ex["reason"] == "SL", f"Expected SL got {ex}"
    assert abs(ex["exit_price"] - 103.02) < 1e-6


def test_fee_accounting_matches_section_4_3():
    # Standard $250 TP (+1.5%): gross = +3.75, fee_out = 0.125, recorded pnl = +3.62 (or 3.63 float round)
    gross_tp, fee_out, pnl_tp = calc_close_pnl("LONG", 100.0, 101.5, 250.0)
    assert abs(gross_tp - 3.75) < 1e-6
    assert abs(fee_out - 0.125) < 1e-6
    assert pnl_tp in (3.62, 3.63)
    # Standard $250 SL (-2%): gross = -5.00, fee_out = 0.125, recorded pnl = -5.12/-5.13
    gross_sl, fee_out_sl, pnl_sl = calc_close_pnl("LONG", 100.0, 98.0, 250.0)
    assert abs(gross_sl - (-5.0)) < 1e-6
    assert pnl_sl in (-5.12, -5.13)


def test_fee_in_cash_reconciliation():
    # Simulate open (-fee_in), close (+gross - fee_out), open second (-fee_in), check exact equation
    init_eq = 1400.0
    fee_in_1 = 250.0 * 0.0005
    cash = init_eq - fee_in_1
    gross, fee_out, rec_pnl = calc_close_pnl("LONG", 100.0, 101.5, 250.0)
    cash += gross - fee_out
    fee_in_2 = 250.0 * 0.0005
    cash -= fee_in_2
    upnl = -2.09
    mtm = round(cash + upnl, 2)
    total_fee_in = round(init_eq + rec_pnl - cash, 4)
    assert abs(total_fee_in - (fee_in_1 + fee_in_2)) < 1e-2
    assert abs((init_eq - total_fee_in + rec_pnl + upnl) - mtm) < 0.02


def test_case_7_no_lookahead_pre_signal_bar_rejected():
    # 7. Round 2 P0 fix: A 15m bar that OPENED BEFORE placed_epoch must NOT fill a pending order
    #    even if its high/low touched the limit price; only post-signal 1m bars fill, with fill_epoch >= placed_epoch.
    placed = 1_700_000_500  # e.g. 08:08:20
    ord6 = build_sim6_pending_order("LONG", 100.0, "BTCUSDT", 250.0, 5.0, "standard", placed, {})
    pre_15m = [
        {"open_time": (placed - 500) * 1000, "close_time": (placed + 399) * 1000, "open": 100.0, "high": 105.0, "low": 99.0, "close": 100.2},
    ]
    st1, fe1 = check_limit_fill(ord6, pre_15m, now_epoch=placed + 1805, strict_after_signal=True)
    assert st1 == "EXPIRED" and fe1 is None, f"Pre-signal 15m bar should NOT fill, got {st1} @ {fe1}"

    post_1m = [
        # Containing 1m bar (span 59.999s): clamp fill_epoch to placed_epoch (>= placed)
        {"open_time": (placed - 20) * 1000, "close_time": (placed + 39) * 1000, "open": 100.1, "high": 101.2, "low": 100.0, "close": 101.0},
    ]
    st2, fe2 = check_limit_fill(ord6, post_1m, now_epoch=placed + 60, strict_after_signal=True)
    assert st2 == "FILLED" and fe2 == placed, f"Expected FILLED@{placed}, got {st2}@{fe2}"

    post_1m_later = [
        {"open_time": (placed + 180) * 1000, "close_time": (placed + 239) * 1000, "open": 100.5, "high": 101.5, "low": 100.3, "close": 101.2},
    ]
    st3, fe3 = check_limit_fill(ord6, post_1m_later, now_epoch=placed + 240, strict_after_signal=True)
    assert st3 == "FILLED" and fe3 == placed + 180 and fe3 >= placed


if __name__ == "__main__":
    test_case_1_long_to_short_limit()
    test_case_2_short_to_long_limit()
    test_case_3_pending_expires_after_30m()
    test_case_4_same_bar_dual_touch_sl_wins()
    test_fee_accounting_matches_section_4_3()
    test_fee_in_cash_reconciliation()
    test_case_7_no_lookahead_pre_signal_bar_rejected()
    print("ALL 7 MUSE #6 ACCEPTANCE TESTS PASSED!")
