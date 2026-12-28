"""
Visual Dashboard Generator for Dual-Track Trading Console (v2.0):
1. Upgraded rich Markdown dashboard -> state/DASHBOARD.md (Track 1 daily trend)
2. Self-contained Dark-Mode 6-Tab Dual-Engine Web Console -> docs/index.html
   - Track 1: Exp #46 Combo C + RiskGuard (Binance 5x L/S + US 1x Long + HK Obs)
   - Track 2: Muse #6 Counter-Limit vs #4 Signal Source (Frozen Spec)
   - Radar & 14-day Earnings Banner, Unified Trade Reviews, Stage 1 Manual Calculator
     + localStorage Trade Ledger w/ CSV export, and Risk & System Health diagnostics.
"""

import csv
import json
import os
from typing import Dict, List


def _load_equity_history(equity_csv: str, max_points: int = 200) -> List[Dict]:
    if not os.path.exists(equity_csv):
        return []
    grouped: Dict[str, Dict[str, float]] = {}
    with open(equity_csv, "r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            ts = row.get("timestamp_utc", "")[:16]
            m = row.get("market", "")
            try:
                val = float(row.get("total_equity", "1400"))
            except ValueError:
                continue
            grouped.setdefault(ts, {})[m] = val
    out = []
    for ts in sorted(grouped.keys())[-max_points:]:
        d = grouped[ts]
        c = d.get("crypto", 1400.0)
        u = d.get("us", 1400.0)
        h = d.get("hk", 1400.0)
        out.append({
            "ts": ts,
            "crypto": round(c, 2),
            "us": round(u, 2),
            "hk": round(h, 2),
            "live_cand": round(c + u, 2),
            "total": round(c + u + h, 2),
        })
    return out


def _load_trades(trades_csv: str, max_rows: int = 80) -> List[Dict]:
    if not os.path.exists(trades_csv):
        return []
    with open(trades_csv, "r", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    return rows[-max_rows:][::-1]


def _load_sim46_bundle(state_dir: str) -> Dict:
    """Load Track 2 (Muse #6 vs #4) state, trades, and exact Section 7 metrics."""
    sim_state_path = os.path.join(state_dir, "sim46_state.json")
    sim_trades_path = os.path.join(state_dir, "sim46_trades.jsonl")
    if not os.path.exists(sim_state_path):
        return {"available": False, "state": None, "metrics": None, "trades": []}

    try:
        with open(sim_state_path, "r", encoding="utf-8") as f:
            sim_state = json.load(f)
    except Exception:
        return {"available": False, "state": None, "metrics": None, "trades": []}

    all_trades: List[Dict] = []
    if os.path.exists(sim_trades_path):
        with open(sim_trades_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    all_trades.append(json.loads(line))
                except Exception:
                    continue

    # Section 7 strict filter: ONLY book == "sim6" and limit_fill is True
    s6_limit_trades = [t for t in all_trades if t.get("book") == "sim6" and t.get("limit_fill") is True]
    n = len(s6_limit_trades)
    wins = [t for t in s6_limit_trades if float(t.get("pnl", 0.0)) > 0]
    losses = [t for t in s6_limit_trades if float(t.get("pnl", 0.0)) <= 0]
    net_pnl = round(sum(float(t.get("pnl", 0.0)) for t in s6_limit_trades), 2)
    gross_w = sum(float(t.get("pnl", 0.0)) for t in wins)
    gross_l = abs(sum(float(t.get("pnl", 0.0)) for t in losses))
    avg_w = gross_w / len(wins) if wins else 0.0
    avg_l = gross_l / len(losses) if losses else 0.0
    rr = round(avg_w / avg_l, 2) if avg_l > 0 else 0.0
    pf = round(gross_w / gross_l, 2) if gross_l > 0 else (99.0 if gross_w > 0 else 0.0)
    exp_u = round(net_pnl / n, 2) if n > 0 else 0.0
    wr = round(len(wins) / n * 100.0, 1) if n > 0 else 0.0

    s6 = sim_state.get("sim6") or {}
    st6 = s6.get("stats") or {}
    placed = int(st6.get("orders_placed", 0))
    filled = int(st6.get("orders_filled", 0))
    expired = int(st6.get("orders_expired", 0))
    fill_rate = round(filled / placed * 100.0, 1) if placed > 0 else 0.0

    metrics = {
        "orders_placed": placed,
        "orders_filled": filled,
        "orders_expired": expired,
        "fill_rate_pct": fill_rate,
        "pending_now": len(s6.get("pending_orders", [])),
        "open_now": len(s6.get("positions", {})),
        "closed_sample": n,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": wr,
        "net_pnl": net_pnl,
        "expectancy_u": exp_u,
        "rr_ratio": rr,
        "profit_factor": pf,
        "breakeven_wr_pct": 58.6,
        "target_trades": 30,
        "deadline_cst": "2027-01-04",
    }

    return {
        "available": True,
        "state": sim_state,
        "metrics": metrics,
        "trades": all_trades[-80:][::-1],
    }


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
        "| :--- | :--- | :---: | ---: | ---: | ---: | :---: | ---: | ---: | ---: |",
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
        scan = sl.get("scan", [])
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


_WEB_CONSOLE_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Paper #6 双轨交易控制台 v2.0 — 日线主线 + Muse #6 反向限价</title>
<style>
  :root {
    --bg: #070b12;
    --panel: #0f172a;
    --panel-2: #162033;
    --panel-3: #1b2840;
    --border: #1e293b;
    --border-hi: #334155;
    --text: #e2e8f0;
    --muted: #94a3b8;
    --green: #10b981;
    --green-bg: rgba(16, 185, 129, 0.14);
    --red: #ef4444;
    --red-bg: rgba(239, 68, 68, 0.14);
    --amber: #f59e0b;
    --amber-bg: rgba(245, 158, 11, 0.14);
    --blue: #3b82f6;
    --blue-bg: rgba(59, 130, 246, 0.15);
    --purple: #a855f7;
    --purple-bg: rgba(168, 85, 247, 0.15);
    --cyan: #06b6d4;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    background: radial-gradient(circle at top right, rgba(37,99,235,0.08), transparent 40%), var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
    line-height: 1.5;
  }
  .wrap { max-width: 1260px; margin: 0 auto; padding: 18px 16px 56px; }
  .topbar {
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: 12px; padding-bottom: 14px; border-bottom: 1px solid var(--border); margin-bottom: 16px;
  }
  .title { font-size: 20px; font-weight: 800; display: flex; flex-wrap: wrap; align-items: center; gap: 8px; letter-spacing: -0.01em; }
  .pill {
    font-size: 11px; padding: 3px 9px; border-radius: 999px; font-weight: 700;
    background: var(--blue-bg); color: #93c5fd; border: 1px solid rgba(59,130,246,.32);
  }
  .pill-amber {
    background: var(--amber-bg); color: #fcd34d; border-color: rgba(245,158,11,.35);
  }
  .meta { font-size: 12px; color: var(--muted); font-variant-numeric: tabular-nums; }
  .tabs {
    display: flex; gap: 8px; overflow-x: auto; margin-bottom: 18px; padding-bottom: 4px;
    scrollbar-width: thin;
  }
  .tab {
    cursor: pointer; border: 1px solid var(--border); background: var(--panel); color: var(--muted);
    padding: 9px 14px; border-radius: 10px; font-size: 13px; font-weight: 600; white-space: nowrap;
    transition: all .15s;
  }
  .tab:hover { border-color: var(--border-hi); color: var(--text); }
  .tab.active { background: linear-gradient(135deg, #2563eb, #1d4ed8); color: #fff; border-color: #3b82f6; box-shadow: 0 4px 14px rgba(37,99,235,.28); }
  .grid-4 { display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 14px; margin-bottom: 16px; }
  .grid-3 { display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 14px; margin-bottom: 16px; }
  .grid-2 { display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 14px; margin-bottom: 16px; }
  .card {
    background: var(--panel); border: 1px solid var(--border); border-radius: 14px; padding: 16px;
  }
  .card-hi { border-color: rgba(59,130,246,.55); background: linear-gradient(180deg, rgba(37,99,235,.08), var(--panel)); }
  .card-amber { border-color: rgba(245,158,11,.45); background: linear-gradient(180deg, rgba(245,158,11,.07), var(--panel)); }
  .card-title { font-size: 12px; color: var(--muted); display: flex; justify-content: space-between; align-items: center; gap: 8px; margin-bottom: 8px; }
  .big { font-size: 26px; font-weight: 800; font-variant-numeric: tabular-nums; letter-spacing: -0.02em; }
  .sub { font-size: 12px; color: var(--muted); margin-top: 6px; display: flex; justify-content: space-between; align-items: center; gap: 8px; }
  .badge { font-size: 11px; padding: 2px 8px; border-radius: 999px; font-weight: 700; display: inline-flex; align-items: center; gap: 4px; white-space: nowrap; }
  .b-green { background: var(--green-bg); color: var(--green); }
  .b-red { background: var(--red-bg); color: var(--red); }
  .b-amber { background: var(--amber-bg); color: var(--amber); }
  .b-blue { background: var(--blue-bg); color: #93c5fd; }
  .b-purple { background: var(--purple-bg); color: #d8b4fe; }
  .b-gray { background: #1e293b; color: var(--muted); }
  .section-h { font-size: 15px; font-weight: 700; margin: 0 0 12px; display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; }
  .tbl-wrap { overflow-x: auto; }
  table { width: 100%; border-collapse: collapse; font-size: 13px; font-variant-numeric: tabular-nums; }
  th { text-align: left; color: var(--muted); font-weight: 600; font-size: 12px; padding: 9px 10px; border-bottom: 1px solid var(--border); white-space: nowrap; }
  td { padding: 10px; border-bottom: 1px solid rgba(30,41,59,.7); white-space: nowrap; }
  tr:hover td { background: rgba(255,255,255,.025); }
  .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
  .bar-bg { width: 92px; height: 7px; background: #1e293b; border-radius: 999px; overflow: hidden; display: inline-block; vertical-align: middle; margin-right: 6px; }
  .bar-fg { height: 100%; border-radius: 999px; }
  .prog-track { width: 100%; height: 9px; background: #1e293b; border-radius: 999px; overflow: hidden; margin-top: 8px; }
  .prog-fill { height: 100%; border-radius: 999px; transition: width .25s ease; }
  .risk-track { width: 100%; height: 5px; background: #1e293b; border-radius: 999px; overflow: hidden; margin-top: 8px; }
  .pos { color: var(--green); }
  .neg { color: var(--red); }
  .warn { color: var(--amber); }
  .hidden { display: none !important; }
  .chart-box { width: 100%; height: 235px; position: relative; }
  .form-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(165px, 1fr)); gap: 12px; }
  label { display: block; font-size: 12px; color: var(--muted); margin-bottom: 4px; }
  input, select {
    width: 100%; padding: 9px 10px; border-radius: 8px; border: 1px solid var(--border-hi);
    background: var(--panel-2); color: var(--text); font-size: 13px; font-family: inherit;
  }
  input:focus, select:focus { outline: none; border-color: var(--blue); }
  .btn {
    cursor: pointer; border: 1px solid var(--border-hi); background: var(--panel-2); color: var(--text);
    padding: 8px 13px; border-radius: 8px; font-size: 12px; font-weight: 600; transition: all .15s;
  }
  .btn:hover { background: var(--panel-3); }
  .btn-primary { background: #2563eb; border-color: #3b82f6; color: #fff; }
  .btn-primary:hover { background: #1d4ed8; }
  .btn-danger { background: rgba(239,68,68,.14); border-color: rgba(239,68,68,.4); color: #fca5a5; }
  .btn-sm { padding: 4px 8px; font-size: 11px; }
  .result-box {
    margin-top: 14px; padding: 14px; border-radius: 12px; border: 1px solid var(--border-hi); background: var(--panel-2);
  }
  .review-card {
    background: var(--panel-2); border: 1px solid var(--border); border-radius: 12px; padding: 14px; margin-bottom: 10px;
    font-size: 13px; white-space: pre-wrap; line-height: 1.6;
  }
  .callout {
    background: rgba(245,158,11,.08); border: 1px solid rgba(245,158,11,.32); border-radius: 12px;
    padding: 14px 16px; font-size: 13px; color: #fde68a;
  }
  .callout ul { margin: 8px 0 0; padding-left: 18px; color: #e2e8f0; }
  .callout li { margin-bottom: 4px; }
  .earnings-banner {
    background: linear-gradient(90deg, rgba(239,68,68,.12), rgba(245,158,11,.09));
    border: 1px solid rgba(245,158,11,.35); border-radius: 12px; padding: 12px 14px; margin-bottom: 14px;
    display: flex; flex-wrap: wrap; align-items: center; gap: 8px; font-size: 12px;
  }
  .filter-row { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
  .fbtn {
    cursor: pointer; border: 1px solid var(--border); background: var(--panel-2); color: var(--muted);
    padding: 5px 10px; border-radius: 8px; font-size: 12px; font-weight: 600;
  }
  .fbtn.active { background: #2563eb; color: #fff; border-color: #3b82f6; }
  .search-input { width: 190px; padding: 5px 10px; font-size: 12px; }
  .kv-row { display: flex; justify-content: space-between; align-items: center; padding: 7px 0; border-bottom: 1px solid rgba(30,41,59,.65); font-size: 13px; }
  .kv-row:last-child { border-bottom: none; }
  .event-list { max-height: 220px; overflow-y: auto; font-size: 12px; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; color: #cbd5e1; }
  .event-item { padding: 5px 0; border-bottom: 1px dashed rgba(51,65,85,.6); }
</style>
</head>
<body>
<div class="wrap">
  <div class="topbar">
    <div>
      <div class="title">
        📊 Paper #6 双轨交易控制台
        <span class="pill">1号路 · 日线 #46C</span>
        <span class="pill pill-amber">2号路 · Muse #6 反向限价</span>
      </div>
      <div class="meta" id="metaLine">加载中...</div>
    </div>
    <div class="meta" id="safetyLine">🛡️ 纯公开行情虚拟盘 · 零实盘密钥 · 双账本完全隔离</div>
  </div>

  <div class="tabs">
    <button class="tab active" onclick="switchTab('track1', this)">📈 1号路·日线趋势 (#46C)</button>
    <button class="tab" onclick="switchTab('track2', this)">⚡ 2号路·Muse #6 反向限价</button>
    <button class="tab" onclick="switchTab('radar', this)">🎯 动态突破雷达 & 财报</button>
    <button class="tab" onclick="switchTab('reviews', this)">📝 逐笔复盘 & 成交流水</button>
    <button class="tab" onclick="switchTab('copilot', this)">🧮 Stage 1 计算器 & 手动台账</button>
    <button class="tab" onclick="switchTab('health', this)">🛡️ 风控与系统体检</button>
  </div>

  <!-- TAB 1: Track 1 Daily Trend (#46 Combo C) -->
  <div id="tab-track1">
    <div class="grid-4" id="kpiCards"></div>
    <div class="card" style="margin-bottom:16px;">
      <div class="section-h">
        <span>1号路在途持仓明细（带保本锁利识别）</span>
        <span class="meta" id="posCountMeta"></span>
      </div>
      <div class="tbl-wrap"><table>
        <thead><tr><th>市场</th><th>标的</th><th>方向</th><th>开仓价</th><th>现价</th><th>动态止损</th><th>距止损</th><th>名义仓位</th><th>风险预算</th><th>浮动盈亏</th><th>状态</th></tr></thead>
        <tbody id="posBody"></tbody>
      </table></div>
    </div>
    <div class="card">
      <div class="section-h">
        <span>多账户净值曲线对比</span>
        <div class="filter-row" id="eqSeriesBtns">
          <button class="fbtn active" onclick="renderEquityChart('total', this)">三池合计 ($4,200)</button>
          <button class="fbtn" onclick="renderEquityChart('live_cand', this)">实盘候选 币+美 ($2,800)</button>
          <button class="fbtn" onclick="renderEquityChart('crypto', this)">币安日线 ($1,400)</button>
          <button class="fbtn" onclick="renderEquityChart('us', this)">美股日线 ($1,400)</button>
          <button class="fbtn" onclick="renderEquityChart('sim6', this)">Muse #6 曲线 ($1,400)</button>
        </div>
      </div>
      <div class="chart-box" id="eqChart"></div>
    </div>
  </div>

  <!-- TAB 2: Track 2 Muse #6 Counter-Limit Benchmark -->
  <div id="tab-track2" class="hidden">
    <div id="sim6Container"></div>
  </div>

  <!-- TAB 3: Breakout Radar & Earnings -->
  <div id="tab-radar" class="hidden">
    <div id="earningsBanner"></div>
    <div class="card">
      <div class="section-h">
        <span>全市场动态突破雷达（按大盘多空自动切换 20H/20L）</span>
        <div class="filter-row">
          <input id="radarSearch" class="search-input" placeholder="🔍 搜索代码或名称..." oninput="renderRadar()" />
          <button class="fbtn active" onclick="setRadarMarket('all', this)">全部</button>
          <button class="fbtn" onclick="setRadarMarket('crypto', this)">币安</button>
          <button class="fbtn" onclick="setRadarMarket('us', this)">美股</button>
          <button class="fbtn" onclick="setRadarMarket('hk', this)">港股</button>
        </div>
      </div>
      <div class="tbl-wrap"><table>
        <thead><tr><th>市场</th><th>标的</th><th>现价</th><th>ATR%</th><th>目标通道(20H/20L)</th><th>触发进度</th><th>下次财报</th><th>信号</th></tr></thead>
        <tbody id="radarBody"></tbody>
      </table></div>
    </div>
  </div>

  <!-- TAB 4: Unified Trade Reviews & Ledger -->
  <div id="tab-reviews" class="hidden">
    <div class="card" style="margin-bottom:16px;">
      <div class="section-h">
        <span>双轨逐笔复盘总结</span>
        <div class="filter-row">
          <button class="fbtn active" onclick="setReviewFilter('all', this)">全部</button>
          <button class="fbtn" onclick="setReviewFilter('track1', this)">1号路·日线</button>
          <button class="fbtn" onclick="setReviewFilter('sim6', this)">2号路·#6反向限价</button>
          <button class="fbtn" onclick="setReviewFilter('sim4', this)">2号路·#4信号源</button>
        </div>
      </div>
      <div id="reviewsList"></div>
    </div>
    <div class="card">
      <div class="section-h">
        <span>统一历史平仓流水</span>
        <span class="meta" id="tradesCountMeta"></span>
      </div>
      <div class="tbl-wrap"><table>
        <thead><tr><th>平仓时间</th><th>账本</th><th>标的</th><th>方向</th><th>入场</th><th>出场</th><th>净盈亏</th><th>R / 持仓</th><th>出场原因</th></tr></thead>
        <tbody id="tradesBody"></tbody>
      </table></div>
    </div>
  </div>

  <!-- TAB 5: Stage 1 Manual Calculator & localStorage Ledger -->
  <div id="tab-copilot" class="hidden">
    <div class="card" style="margin-bottom:16px;">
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

    <div class="card">
      <div class="section-h">
        <span>📒 Stage 1 手动练习台账（浏览器本地永久保存）</span>
        <div class="filter-row">
          <button class="btn btn-primary" onclick="exportManualCSV()">⬇️ 导出 CSV</button>
          <button class="btn btn-danger" onclick="clearManualLedger()">清空台账</button>
        </div>
      </div>
      <div class="grid-4" id="manualKpis" style="margin-bottom:12px;"></div>
      <div class="tbl-wrap"><table>
        <thead><tr><th>时间</th><th>标的</th><th>方向</th><th>入场 / SL / TP2</th><th>风险($)</th><th>TP2 盈亏比</th><th>状态</th><th>实结盈亏($)</th><th>R倍数</th><th>操作</th></tr></thead>
        <tbody id="manualLedgerBody"></tbody>
      </table></div>
    </div>
  </div>

  <!-- TAB 6: Risk & System Health -->
  <div id="tab-health" class="hidden">
    <div id="healthContainer"></div>
  </div>
</div>

<script>
window.__PAPER_DATA__ = __PAPER_DATA_JSON__;
const D = window.__PAPER_DATA__;
const S = D.state;
const SIM = D.sim46 || { available: false };

let currentRadarMarket = 'all';
let currentReviewFilter = 'all';
let currentEqSeries = 'total';
let lastCalcPlan = null;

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
  const n = Number(v) || 0;
  if (n >= 1000) return n.toFixed(2);
  if (n >= 10) return n.toFixed(3);
  if (n >= 1) return n.toFixed(4);
  return n.toFixed(5);
}

function switchTab(id, btn) {
  ['track1','track2','radar','reviews','copilot','health'].forEach(t => {
    document.getElementById('tab-' + t).classList.add('hidden');
  });
  document.getElementById('tab-' + id).classList.remove('hidden');
  document.querySelectorAll('.tab').forEach(b => b.classList.remove('active'));
  btn.classList.add('active');
}

function renderHeader() {
  const simInfo = SIM.available && SIM.state
    ? ` ｜ 2号路 Muse #6 轮次 #${SIM.state.cycles} (${SIM.state.last_updated})`
    : ' ｜ 2号路待首次云端运行';
  document.getElementById('metaLine').textContent =
    `1号路 轮次 #${S.cycles} (${S.last_updated})${simInfo}`;
}

function renderTrack1() {
  const defs = [
    ['crypto', '🟡 币安加密 (5x多空)', '实盘候选'],
    ['us', '🔵 美股 (1x做多)', '实盘候选'],
    ['hk', '🟣 港股 (1x对照)', '观察对照'],
  ];
  let gInit = 0, gTot = 0, gUpnl = 0, totalPos = 0, candTot = 0, candInit = 0;
  let cardsHtml = '';

  defs.forEach(([k, name, role]) => {
    const sl = S.sleeves[k];
    const upnl = Object.values(sl.positions || {}).reduce((a, p) => a + (p.unrealized_pnl || 0), 0);
    const tot = sl.cash_equity + upnl;
    const ret = (tot / sl.initial_equity - 1) * 100;
    gInit += sl.initial_equity; gTot += tot; gUpnl += upnl;
    totalPos += Object.keys(sl.positions || {}).length;
    if (k === 'crypto' || k === 'us') { candTot += tot; candInit += sl.initial_equity; }

    const ri = sl.regime_info || {};
    let regBadge = '<span class="badge b-gray">大盘待刷新</span>';
    if (ri.regime === 'BULL') regBadge = `<span class="badge b-green">● ${esc(ri.leader)} BULL</span>`;
    else if (ri.regime === 'BEAR') regBadge = `<span class="badge b-red">● ${esc(ri.leader)} BEAR</span>`;

    const rCls = ret > 0 ? 'pos' : (ret < 0 ? 'neg' : '');
    const openRisk = Number(sl.open_risk_pct || 0);
    const riskBarW = Math.min(100, Math.max(0, (openRisk / 3.0) * 100));
    const riskBarColor = openRisk >= 2.5 ? '#ef4444' : (openRisk >= 1.5 ? '#f59e0b' : '#10b981');

    cardsHtml += `
      <div class="card">
        <div class="card-title"><span>${name}</span>${regBadge}</div>
        <div class="big">$${tot.toFixed(2)}</div>
        <div class="sub"><span class="${rCls}">${ret >= 0 ? '+' : ''}${ret.toFixed(2)}% (${fmtMoney(upnl)})</span><span>${role} · ${Object.keys(sl.positions || {}).length}/4仓</span></div>
        <div class="sub"><span>已平 ${sl.closed_trades} 笔 (${sl.wins}W/${sl.losses}L)</span><span>在途风险 ${openRisk.toFixed(1)}%/3.0%</span></div>
        <div class="risk-track"><div class="bar-fg" style="width:${riskBarW}%;background:${riskBarColor};"></div></div>
      </div>`;
  });

  const gRet = gInit > 0 ? (gTot / gInit - 1) * 100 : 0;
  const candRet = candInit > 0 ? (candTot / candInit - 1) * 100 : 0;
  const gCls = gRet > 0 ? 'pos' : (gRet < 0 ? 'neg' : '');
  const summaryCard = `
    <div class="card card-hi">
      <div class="card-title"><span>💼 1号路三池总净值</span><span class="badge b-amber">在途 ${totalPos} 仓</span></div>
      <div class="big">$${gTot.toFixed(2)}</div>
      <div class="sub"><span class="${gCls}">${gRet >= 0 ? '+' : ''}${gRet.toFixed(2)}% (${fmtMoney(gUpnl)})</span><span>初始 $${gInit.toFixed(0)}</span></div>
      <div class="sub"><span>实盘候选(币+美) $${candTot.toFixed(2)}</span><span class="${candRet >= 0 ? 'pos' : 'neg'}">${candRet >= 0 ? '+' : ''}${candRet.toFixed(2)}%</span></div>
      <div class="risk-track"><div class="bar-fg" style="width:100%;background:linear-gradient(90deg,#3b82f6,#10b981);"></div></div>
    </div>`;

  document.getElementById('kpiCards').innerHTML = summaryCard + cardsHtml;
  document.getElementById('posCountMeta').textContent = `在途 ${totalPos} 仓 ｜ 移动止损越过开仓价自动标注保本锁利`;

  const pRows = [];
  ['crypto','us','hk'].forEach(k => {
    Object.values(S.sleeves[k].positions || {}).forEach(p => {
      const dist = p.side === 'LONG'
        ? (p.last_price - p.stop_price) / p.last_price * 100
        : (p.stop_price - p.last_price) / p.last_price * 100;
      const locked = (p.side === 'LONG' && p.stop_price > p.entry_price)
        || (p.side === 'SHORT' && p.stop_price < p.entry_price);
      const cls = (p.unrealized_pnl || 0) >= 0 ? 'pos' : 'neg';
      const statusBadge = locked
        ? '<span class="badge b-green">🔒 已保本锁利</span>'
        : '<span class="badge b-blue">在途跟踪</span>';
      pRows.push(`<tr>
        <td><span class="badge b-gray">${k.toUpperCase()}</span></td>
        <td class="mono"><b>${esc(p.symbol)}</b></td>
        <td><span class="badge ${p.side === 'LONG' ? 'b-green' : 'b-red'}">${p.side}</span></td>
        <td class="mono">${fmtPx(p.entry_price)}</td>
        <td class="mono">${fmtPx(p.last_price)}</td>
        <td class="mono">${fmtPx(p.stop_price)}</td>
        <td class="mono">${dist.toFixed(1)}%</td>
        <td class="mono">$${Number(p.notional || 0).toFixed(1)}</td>
        <td class="mono">$${Number(p.planned_risk || 0).toFixed(2)}</td>
        <td class="mono ${cls}"><b>${fmtMoney(p.unrealized_pnl || 0)}</b></td>
        <td>${statusBadge}</td>
      </tr>`);
    });
  });

  document.getElementById('posBody').innerHTML = pRows.length
    ? pRows.join('')
    : '<tr><td colspan="11" style="color:var(--muted);text-align:center;padding:22px;">当前无在途持仓 — 等待日线收盘顺大盘 EMA50 突破信号</td></tr>';

  renderEquityChart(currentEqSeries);
}

function renderEquityChart(seriesKey, btn) {
  currentEqSeries = seriesKey || 'total';
  if (btn) {
    document.querySelectorAll('#eqSeriesBtns .fbtn').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
  }
  const box = document.getElementById('eqChart');
  let pts = [];
  let base = 4200;

  if (currentEqSeries === 'sim6') {
    base = 1400;
    const raw = (SIM.available && SIM.state && SIM.state.sim6 && SIM.state.sim6.equity_curve) || [];
    pts = raw.map(p => ({ ts: p.ts, v: Number(p.eq) }));
  } else {
    const hist = D.equity_history || [];
    base = currentEqSeries === 'total' ? 4200 : (currentEqSeries === 'live_cand' ? 2800 : 1400);
    pts = hist.map(p => ({ ts: p.ts, v: Number(p[currentEqSeries] ?? base) }));
  }

  if (pts.length < 2) {
    box.innerHTML = '<div style="color:var(--muted);text-align:center;padding-top:90px;">该曲线采样点不足 2 个，待下一轮云端同步后自动绘制。</div>';
    return;
  }

  const W = 940, H = 215, padL = 62, padR = 18, padT = 18, padB = 28;
  const vals = pts.map(p => p.v);
  const minV = Math.min(...vals, base * 0.996);
  const maxV = Math.max(...vals, base * 1.004);
  const span = Math.max(1, maxV - minV);
  const x = i => padL + (i / (pts.length - 1)) * (W - padL - padR);
  const y = v => padT + (1 - (v - minV) / span) * (H - padT - padB);

  const path = pts.map((p, i) => (i === 0 ? 'M' : 'L') + x(i).toFixed(1) + ',' + y(p.v).toFixed(1)).join(' ');
  const area = path + ` L${x(pts.length - 1).toFixed(1)},${H - padB} L${x(0).toFixed(1)},${H - padB} Z`;
  const last = pts[pts.length - 1];
  const color = last.v >= base ? '#10b981' : '#ef4444';
  const baseY = y(base).toFixed(1);
  const retPct = ((last.v / base - 1) * 100).toFixed(2);

  box.innerHTML = `<svg viewBox="0 0 ${W} ${H}" style="width:100%;height:100%;">
    <defs><linearGradient id="eqGrad" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0%" stop-color="${color}" stop-opacity="0.30"/>
      <stop offset="100%" stop-color="${color}" stop-opacity="0"/>
    </linearGradient></defs>
    <line x1="${padL}" y1="${baseY}" x2="${W - padR}" y2="${baseY}" stroke="#475569" stroke-dasharray="4 4"/>
    <text x="${W - padR - 80}" y="${Math.max(14, Number(baseY) - 5)}" fill="#64748b" font-size="10">基准 $${base}</text>
    <path d="${area}" fill="url(#eqGrad)"/>
    <path d="${path}" fill="none" stroke="${color}" stroke-width="2.5" stroke-linejoin="round"/>
    <circle cx="${x(pts.length - 1).toFixed(1)}" cy="${y(last.v).toFixed(1)}" r="4" fill="${color}"/>
    <text x="6" y="${padT + 6}" fill="#94a3b8" font-size="11">$${maxV.toFixed(1)}</text>
    <text x="6" y="${H - padB}" fill="#94a3b8" font-size="11">$${minV.toFixed(1)}</text>
    <text x="${padL}" y="${H - 6}" fill="#94a3b8" font-size="11">${esc(pts[0].ts)}</text>
    <text x="${W - padR - 175}" y="${H - 6}" fill="${color}" font-size="11" font-weight="700">${esc(last.ts)} · $${last.v.toFixed(2)} (${Number(retPct) >= 0 ? '+' : ''}${retPct}%)</text>
  </svg>`;
}

function renderTrack2() {
  const el = document.getElementById('sim6Container');
  if (!SIM.available || !SIM.state) {
    el.innerHTML = `<div class="card"><div class="section-h">⚡ 2号路 · Muse #6 反向限价对照</div>
      <div style="color:var(--muted);padding:16px 0;">尚未检测到 <code>state/sim46_state.json</code>。推送工作流并运行首个 15 分钟周期后，此处将自动展示完整实时数据。</div></div>`;
    return;
  }

  const st = SIM.state;
  const m = SIM.metrics;
  const s6 = st.sim6 || {};
  const s4 = st.sim4 || {};
  const bctx = st.btc_ctx || {};

  const eq6 = (s6.equity_curve && s6.equity_curve.length) ? s6.equity_curve[s6.equity_curve.length - 1].eq : (s6.cash || 1400);
  const eq4 = (s4.equity_curve && s4.equity_curve.length) ? s4.equity_curve[s4.equity_curve.length - 1].eq : (s4.cash || 1400);
  const progPct = Math.min(100, Math.round((m.closed_sample / m.target_trades) * 100));

  // Countdown days to 2027-01-04
  const deadlineMs = Date.parse('2027-01-04T23:59:59+08:00');
  const daysLeft = Math.max(0, Math.ceil((deadlineMs - Date.now()) / 86400000));
  const btcBadge = bctx.trend === 'UP'
    ? `<span class="badge b-green">BTC 4h ${bctx.chg_4h >= 0 ? '+' : ''}${bctx.chg_4h}% (上升)</span>`
    : (bctx.trend === 'DOWN'
      ? `<span class="badge b-red">BTC 4h ${bctx.chg_4h}% (下降)</span>`
      : `<span class="badge b-gray">BTC 4h ${bctx.chg_4h >= 0 ? '+' : ''}${bctx.chg_4h || 0}% (无趋势)</span>`);

  const wrGood = m.closed_sample > 0 && m.win_rate_pct >= m.breakeven_wr_pct;
  const wrBadge = m.closed_sample === 0
    ? '<span class="badge b-gray">待积累样本</span>'
    : (wrGood ? '<span class="badge b-green">高于 58.6% 平衡线</span>' : '<span class="badge b-red">低于 58.6% 平衡线</span>');

  // Pending limit orders
  const nowSec = Math.floor(Date.now() / 1000);
  const pendRows = (s6.pending_orders || []).map(o => {
    const remMin = Math.max(0, Math.round(((o.expires_epoch || 0) - nowSec) / 60));
    return `<tr>
      <td class="mono"><b>${esc(o.symbol)}</b></td>
      <td><span class="badge ${o.side === 'LONG' ? 'b-green' : 'b-red'}">反向 ${o.side}</span></td>
      <td class="mono"><b>${fmtPx(o.limit)}</b></td>
      <td class="mono">${fmtPx(o.signal_entry)}</td>
      <td class="mono">$${Number(o.notional || 0).toFixed(0)} (${o.tier === 'wild' ? '妖币档' : '标准档'})</td>
      <td class="mono">${esc(o.placed_at)}</td>
      <td><span class="badge b-amber">剩 ~${remMin} 分钟</span></td>
    </tr>`;
  });

  // Active positions across #6 and #4
  const posRows = [];
  Object.values(s6.positions || {}).forEach(p => {
    const mult = p.side === 'LONG' ? 1 : -1;
    const upnl = p.entry > 0 ? p.notional * mult * (p.last_price - p.entry) / p.entry : 0;
    posRows.push(`<tr>
      <td><span class="badge b-amber">#6 反向限价</span></td>
      <td class="mono"><b>${esc(p.symbol)}</b></td>
      <td><span class="badge ${p.side === 'LONG' ? 'b-green' : 'b-red'}">${p.side}</span></td>
      <td class="mono">${fmtPx(p.entry)}</td>
      <td class="mono">${fmtPx(p.last_price)}</td>
      <td class="mono pos">${fmtPx(p.tp)}</td>
      <td class="mono neg">${fmtPx(p.sl)}</td>
      <td class="mono">$${Number(p.notional || 0).toFixed(0)}</td>
      <td class="mono ${upnl >= 0 ? 'pos' : 'neg'}"><b>${fmtMoney(upnl)}</b></td>
      <td class="mono">${esc(p.opened_at)}</td>
    </tr>`);
  });
  Object.values(s4.positions || {}).forEach(p => {
    const mult = p.side === 'LONG' ? 1 : -1;
    const upnl = p.entry > 0 ? p.notional * mult * (p.last_price - p.entry) / p.entry : 0;
    posRows.push(`<tr>
      <td><span class="badge b-blue">#4 信号源</span></td>
      <td class="mono"><b>${esc(p.symbol)}</b></td>
      <td><span class="badge ${p.side === 'LONG' ? 'b-green' : 'b-red'}">${p.side}</span></td>
      <td class="mono">${fmtPx(p.entry)}</td>
      <td class="mono">${fmtPx(p.last_price)}</td>
      <td class="mono pos">${fmtPx(p.tp)}</td>
      <td class="mono neg">${fmtPx(p.sl)}</td>
      <td class="mono">$${Number(p.notional || 0).toFixed(0)}</td>
      <td class="mono ${upnl >= 0 ? 'pos' : 'neg'}"><b>${fmtMoney(upnl)}</b></td>
      <td class="mono">${esc(p.opened_at)}</td>
    </tr>`);
  });

  const evs = (st.recent_events || []).slice().reverse().slice(0, 14);
  const s4st = s4.stats || {};

  el.innerHTML = `
    <div class="card card-amber" style="margin-bottom:16px;">
      <div class="section-h" style="margin-bottom:6px;">
        <span>⚡ Muse #6 反向限价对照实验（参数冻结 · 独立 $1,400 虚拟账本）</span>
        <div class="filter-row">
          ${btcBadge}
          <span class="badge b-gray">合约池 ${st.pool_size || 0} 币</span>
          <span class="badge b-amber">距截止 ${m.deadline_cst} 剩 ${daysLeft} 天</span>
        </div>
      </div>
      <div class="sub">
        <span>评判样本进度（仅计 <code>limit_fill: true</code> 限价平仓单）：<b>${m.closed_sample} / ${m.target_trades} 笔</b> (${progPct}%)</span>
        <span>最近运行：${esc(st.last_updated)} · 轮次 #${st.cycles}</span>
      </div>
      <div class="prog-track"><div class="prog-fill" style="width:${Math.max(2, progPct)}%;background:linear-gradient(90deg,#f59e0b,#10b981);"></div></div>
    </div>

    <div class="grid-4">
      <div class="card">
        <div class="card-title"><span>#6 账户净值 (独立)</span><span class="badge b-amber">持仓 ${m.open_now} · 挂单 ${m.pending_now}</span></div>
        <div class="big">$${Number(eq6).toFixed(2)}</div>
        <div class="sub"><span>挂单 ${m.orders_placed} · 成交 ${m.orders_filled} · 过期 ${m.orders_expired}</span><span>成交率 <b>${m.fill_rate_pct}%</b></span></div>
      </div>
      <div class="card">
        <div class="card-title"><span>#6 胜率 vs 盈亏平衡线</span>${wrBadge}</div>
        <div class="big">${m.win_rate_pct}%</div>
        <div class="sub"><span>${m.wins} 胜 / ${m.losses} 负 (共 ${m.closed_sample} 笔)</span><span>平衡线 58.6%</span></div>
      </div>
      <div class="card">
        <div class="card-title"><span>#6 样本净盈亏 & 期望</span><span class="badge b-gray">PF ${m.profit_factor}</span></div>
        <div class="big ${m.net_pnl > 0 ? 'pos' : (m.net_pnl < 0 ? 'neg' : '')}">${fmtMoney(m.net_pnl)}</div>
        <div class="sub"><span>单笔期望 ${fmtMoney(m.expectancy_u)} / 笔</span><span>盈亏比 ${m.rr_ratio}</span></div>
      </div>
      <div class="card">
        <div class="card-title"><span>📌 #4 动量信号源 (对照组)</span><span class="badge ${s4.halted_day ? 'b-red' : 'b-blue'}">${s4.halted_day ? '今日已熔断' : '正常扫描'}</span></div>
        <div class="big">$${Number(eq4).toFixed(2)}</div>
        <div class="sub"><span>在途 ${Object.keys(s4.positions || {}).length}/4 · 今日开 ${s4.entries_today || 0}/20</span><span>已平 ${s4st.closed_trades || 0} (${s4st.wins || 0}W/${s4st.losses || 0}L)</span></div>
      </div>
    </div>

    <div class="card" style="margin-bottom:16px;">
      <div class="section-h"><span>⏳ #6 当前有效反向限价挂单（30 分钟有效）</span><span class="meta">由 #4 开仓实时派生：#4多→#6空(+1%) · #4空→#6多(-1%)</span></div>
      <div class="tbl-wrap"><table>
        <thead><tr><th>标的</th><th>挂单方向</th><th>限价</th><th>原 #4 开仓价</th><th>名义仓位</th><th>挂单时间 (CST)</th><th>剩余有效期</th></tr></thead>
        <tbody>${pendRows.length ? pendRows.join('') : '<tr><td colspan="7" style="color:var(--muted);text-align:center;padding:18px;">当前无等待成交的反向限价挂单</td></tr>'}</tbody>
      </table></div>
    </div>

    <div class="card" style="margin-bottom:16px;">
      <div class="section-h"><span>📊 2号路在途持仓（#6 反向限价 & #4 信号源）</span><span class="meta">同一根 15m 既触 TP 又触 SL 时严格保守按 SL 先出</span></div>
      <div class="tbl-wrap"><table>
        <thead><tr><th>账本</th><th>标的</th><th>方向</th><th>开仓价</th><th>现价</th><th>止盈 TP</th><th>止损 SL</th><th>名义</th><th>浮盈</th><th>开仓时间 (CST)</th></tr></thead>
        <tbody>${posRows.length ? posRows.join('') : '<tr><td colspan="10" style="color:var(--muted);text-align:center;padding:18px;">当前 #6 与 #4 均无在途持仓</td></tr>'}</tbody>
      </table></div>
    </div>

    <div class="grid-2">
      <div class="card">
        <div class="section-h"><span>🛰️ 2号路最近事件流水</span><span class="meta">每 15 分钟自动更新</span></div>
        <div class="event-list">
          ${evs.length ? evs.map(e => `<div class="event-item">${esc(e)}</div>`).join('') : '<div style="color:var(--muted);padding:10px 0;">暂无开平仓或挂单事件（已正常心跳扫描）。</div>'}
        </div>
      </div>
      <div class="callout">
        <b>⚠️ 规格第 6/7 节：#6 虚拟盘内置的 4 项乐观偏差（阅读结论时务必计入）</b>
        <ul>
          <li><b>触价即全额成交</b>：未模拟真实限价单排队深度或部分成交，极端针尖实盘可能漏单。</li>
          <li><b>止盈止损零滑点</b>：按触发价精确成交，无跳空/滑点（薄币真实滑点与资金费率更大）。</li>
          <li><b>15m 整根高低价判定</b>：包含挂单时刻那根 15m K 线，理论上有可能用到挂单前价格。</li>
          <li><b>市价近似与无上限挂单</b>：#4 进场用 <code>ticker/24hr</code> 最新价近似；#6 挂单不受自身持仓/熔断上限限制（与 Muse 现行实现一致）。</li>
        </ul>
      </div>
    </div>
  `;
}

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
  if (!upcoming.length) {
    el.innerHTML = '';
    return;
  }
  el.innerHTML = `<div class="earnings-banner">
    <b>📅 未来 14 天财报日历预警（≤3天自动触发避雷禁开仓）：</b>
    ${upcoming.map(u => `<span class="badge ${u.days <= 3 ? 'b-red' : 'b-amber'}">${esc(u.market)} ${esc(u.symbol)} (${esc(u.tag)})</span>`).join('')}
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

function renderRadar() {
  const q = (document.getElementById('radarSearch').value || '').trim().toUpperCase();
  const markets = currentRadarMarket === 'all' ? ['crypto','us','hk'] : [currentRadarMarket];
  const cryptoBear = (S.sleeves.crypto.regime_info || {}).regime === 'BEAR';
  const rows = [];

  markets.forEach(m => {
    (S.sleeves[m].scan || []).forEach(r => {
      const text = `${r.symbol} ${r.label || ''}`.toUpperCase();
      if (q && !text.includes(q)) return;
      const useLow = (m === 'crypto' && cryptoBear);
      const targetPx = useLow ? (r.lo_20 || r.hi_20) : r.hi_20;
      const dist = useLow ? (r.vs_lo_pct ?? r.vs_hi_pct) : r.vs_hi_pct;
      rows.push({ ...r, market: m, useLow, targetPx, dist });
    });
  });

  rows.sort((a, b) => Math.abs(a.dist) - Math.abs(b.dist));
  document.getElementById('radarBody').innerHTML = rows.length ? rows.map(r => {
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
    const sig = r.signal || '-';
    let sigBadge = '<span style="color:var(--muted)">·</span>';
    if (sig === 'LONG' || sig === 'SHORT' || sig.includes('共振')) sigBadge = `<span class="badge b-green">${esc(sig)}</span>`;
    else if (sig !== '-') sigBadge = `<span class="badge b-amber">${esc(sig)}</span>`;
    const ern = r.earnings_tag || '-';
    const ernHtml = ern.startsWith('⚠️') ? `<span class="badge b-red">${esc(ern)}</span>` : `<span class="meta">${esc(ern)}</span>`;
    return `<tr>
      <td><span class="badge b-gray">${r.market.toUpperCase()}</span></td>
      <td class="mono"><b>${esc(name)}</b></td>
      <td class="mono">${fmtPx(r.price)}</td>
      <td class="mono">${Number(r.atr_pct || 0).toFixed(2)}%</td>
      <td class="mono">${chLabel}</td>
      <td class="mono"><span class="bar-bg"><span class="bar-fg" style="width:${pct}%;background:${barColor};"></span></span>${distTxt}</td>
      <td>${ernHtml}</td>
      <td>${sigBadge}</td>
    </tr>`;
  }).join('') : '<tr><td colspan="8" style="color:var(--muted);text-align:center;padding:20px;">未匹配到标的</td></tr>';
}

function setReviewFilter(f, btn) {
  currentReviewFilter = f;
  if (btn) {
    btn.parentElement.querySelectorAll('.fbtn').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
  }
  renderReviews();
}

function renderReviews() {
  const reviewItems = [];
  if (currentReviewFilter === 'all' || currentReviewFilter === 'track1') {
    (S.recent_reviews || []).slice().reverse().forEach(r => reviewItems.push({ tag: '1号路·日线', cls: 'b-blue', text: r }));
  }
  if (SIM.available && SIM.state) {
    (SIM.state.recent_reviews || []).slice().reverse().forEach(r => {
      const is6 = r.includes('#6反向限价');
      if (currentReviewFilter === 'all' || (currentReviewFilter === 'sim6' && is6) || (currentReviewFilter === 'sim4' && !is6)) {
        reviewItems.push({ tag: is6 ? '2号路·#6反向限价' : '2号路·#4信号源', cls: is6 ? 'b-amber' : 'b-purple', text: r });
      }
    });
  }

  document.getElementById('reviewsList').innerHTML = reviewItems.length
    ? reviewItems.slice(0, 25).map(item => `
        <div class="review-card">
          <div style="margin-bottom:6px;"><span class="badge ${item.cls}">${item.tag}</span></div>
          <div>${esc(item.text)}</div>
        </div>`).join('')
    : '<div style="color:var(--muted);padding:12px 0;">当前筛选下暂无已平仓复盘记录。每完成一笔交易后系统自动写入并推送至 Telegram。</div>';

  // Unified trade table
  const unified = [];
  if (currentReviewFilter === 'all' || currentReviewFilter === 'track1') {
    (D.trades || []).forEach(t => {
      unified.push({
        closed_at: t.closed_at || '',
        book: '1号路·' + String(t.market || '').toUpperCase(),
        bookCls: 'b-blue',
        symbol: t.symbol,
        side: t.side,
        entry: Number(t.entry_price || 0),
        exit: Number(t.exit_price || 0),
        pnl: Number(t.net_pnl || 0),
        extra: `${t.r_multiple || '0'}R`,
        reason: t.exit_reason || '-',
      });
    });
  }
  if (SIM.available && SIM.trades) {
    SIM.trades.forEach(t => {
      const is6 = t.book === 'sim6';
      if (currentReviewFilter === 'all' || (currentReviewFilter === 'sim6' && is6) || (currentReviewFilter === 'sim4' && !is6)) {
        unified.push({
          closed_at: t.closed_at || '',
          book: is6 ? '2号路·#6' : '2号路·#4',
          bookCls: is6 ? 'b-amber' : 'b-purple',
          symbol: t.symbol,
          side: t.side,
          entry: Number(t.entry || 0),
          exit: Number(t.exit || 0),
          pnl: Number(t.pnl || 0),
          extra: `${t.hold_min || 0}m`,
          reason: t.reason || '-',
        });
      }
    });
  }
  unified.sort((a, b) => String(b.closed_at).localeCompare(String(a.closed_at)));
  document.getElementById('tradesCountMeta').textContent = `共 ${unified.length} 笔`;

  document.getElementById('tradesBody').innerHTML = unified.length
    ? unified.map(t => `<tr>
        <td class="mono">${esc(t.closed_at)}</td>
        <td><span class="badge ${t.bookCls}">${esc(t.book)}</span></td>
        <td class="mono"><b>${esc(t.symbol)}</b></td>
        <td><span class="badge ${t.side === 'LONG' ? 'b-green' : 'b-red'}">${esc(t.side)}</span></td>
        <td class="mono">${fmtPx(t.entry)}</td>
        <td class="mono">${fmtPx(t.exit)}</td>
        <td class="mono ${t.pnl >= 0 ? 'pos' : 'neg'}"><b>${fmtMoney(t.pnl)}</b></td>
        <td class="mono">${esc(t.extra)}</td>
        <td>${esc(t.reason)}</td>
      </tr>`).join('')
    : '<tr><td colspan="9" style="color:var(--muted);text-align:center;padding:18px;">暂无历史平仓流水</td></tr>';
}

// Stage 1 Manual Calculator + localStorage Ledger
const MANUAL_KEY = 'paper6_stage1_manual_ledger_v1';

function loadManualLedger() {
  try {
    return JSON.parse(localStorage.getItem(MANUAL_KEY) || '[]');
  } catch (e) {
    return [];
  }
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
  const status = passed
    ? '<span class="badge b-green">✅ 通过师傅全部规矩（可下单）</span>'
    : alerts.join('<br/>');

  lastCalcPlan = {
    sym, side, entry, sl, tp1, tp2, risk, rr2: Number(rr2.toFixed(2)),
    qty: Number(qty.toFixed(4)), notional: Number(notional.toFixed(1)), passed,
  };

  box.innerHTML = `
    <div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px;margin-bottom:12px;">
      <div>${status}</div>
      <button class="btn btn-primary" onclick="addPlanToLedger()">📌 记入手动台账</button>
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
  const now = new Date();
  const ts = now.toISOString().slice(0, 16).replace('T', ' ');
  items.unshift({
    id: Date.now(),
    ts,
    ...lastCalcPlan,
    status: 'OPEN',
    realizedPnl: null,
  });
  saveManualLedger(items);
}

function settleManualTrade(id) {
  const val = prompt('请输入该笔手动交易的实结净盈亏 (USD，例如 +28.5 或 -14)：');
  if (val === null || val.trim() === '') return;
  const pnl = parseFloat(val);
  if (isNaN(pnl)) { alert('请输入有效数字'); return; }
  const items = loadManualLedger().map(it => it.id === id ? { ...it, status: 'CLOSED', realizedPnl: pnl } : it);
  saveManualLedger(items);
}

function deleteManualTrade(id) {
  const items = loadManualLedger().filter(it => it.id !== id);
  saveManualLedger(items);
}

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
  const blob = new Blob([header.join('\\n')], { type: 'text/csv;charset=utf-8;' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = 'stage1_manual_ledger.csv';
  a.click();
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
      <td class="mono">${esc(it.ts)}</td>
      <td class="mono"><b>${esc(it.sym)}</b></td>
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

function renderHealth() {
  const el = document.getElementById('healthContainer');
  const leaders = ['crypto', 'us', 'hk'].map(k => {
    const ri = (S.sleeves[k] && S.sleeves[k].regime_info) || {};
    const dist = ri.ema50 > 0 ? ((ri.close - ri.ema50) / ri.ema50 * 100) : 0;
    const cls = ri.regime === 'BULL' ? 'b-green' : (ri.regime === 'BEAR' ? 'b-red' : 'b-gray');
    return `<div class="kv-row">
      <span><b>${k.toUpperCase()}</b> · ${esc(ri.leader || '-')}</span>
      <span class="mono">${ri.close ? fmtPx(ri.close) : '-'} vs EMA50 ${ri.ema50 ? fmtPx(ri.ema50) : '-'} (${dist >= 0 ? '+' : ''}${dist.toFixed(2)}%)</span>
      <span class="badge ${cls}">${esc(ri.regime || 'N/A')}</span>
    </div>`;
  }).join('');

  const simCard = SIM.available && SIM.state ? `
    <div class="card">
      <div class="card-title"><span>⚡ 工作流 2：muse_sim6.yml (15 分钟周期)</span><span class="badge b-green">运行正常</span></div>
      <div class="kv-row"><span>累计轮次</span><span class="mono">#${SIM.state.cycles}</span></div>
      <div class="kv-row"><span>最近同步 (CST)</span><span class="mono">${esc(SIM.state.last_updated)}</span></div>
      <div class="kv-row"><span>币安合约动态池</span><span class="mono">${SIM.state.pool_size || 0} 个 (24h≥$30M)</span></div>
      <div class="kv-row"><span>BTC 4h 动量门</span><span class="mono">${(SIM.state.btc_ctx || {}).chg_4h ?? 0}% (${esc((SIM.state.btc_ctx || {}).trend || 'NONE')})</span></div>
      <div class="kv-row"><span>账本隔离状态</span><span class="badge b-green">独立 sim46_state.json</span></div>
    </div>` : `
    <div class="card">
      <div class="card-title"><span>⚡ 工作流 2：muse_sim6.yml</span><span class="badge b-amber">待首次运行</span></div>
      <div style="color:var(--muted);font-size:13px;">推送后每 15 分钟自动执行。</div>
    </div>`;

  el.innerHTML = `
    <div class="grid-2">
      <div class="card">
        <div class="card-title"><span>📈 工作流 1：paper_trade.yml (每小时 :05 UTC)</span><span class="badge b-green">运行正常</span></div>
        <div class="kv-row"><span>累计轮次</span><span class="mono">#${S.cycles}</span></div>
        <div class="kv-row"><span>最近同步</span><span class="mono">${esc(S.last_updated)}</span></div>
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
        <div class="kv-row"><span>2号路评判终点</span><span class="mono">30 笔限价平仓 或 2027-01-04</span></div>
      </div>
    </div>
  `;
}

renderHeader();
renderTrack1();
renderTrack2();
renderEarningsBanner();
renderRadar();
renderReviews();
calcCopilot();
renderManualLedger();
renderHealth();
</script>
</body>
</html>
"""


def write_web_console_html(state: Dict, equity_csv: str, trades_csv: str, html_out_path: str) -> None:
    """Generate self-contained dark-mode 6-tab dual-engine web console (docs/index.html)."""
    os.makedirs(os.path.dirname(html_out_path), exist_ok=True)
    state_dir = os.path.dirname(equity_csv) if equity_csv else os.path.join(os.path.dirname(html_out_path), "..", "state")
    payload = {
        "state": state,
        "equity_history": _load_equity_history(equity_csv),
        "trades": _load_trades(trades_csv),
        "sim46": _load_sim46_bundle(state_dir),
    }
    data_json = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    html = _WEB_CONSOLE_TEMPLATE.replace("__PAPER_DATA_JSON__", data_json)
    with open(html_out_path, "w", encoding="utf-8") as f:
        f.write(html)
