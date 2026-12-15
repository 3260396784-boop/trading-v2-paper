"""
Visual Dashboard Generator for Paper #6:
1. Upgraded rich Markdown dashboard -> state/DASHBOARD.md (optimized for GitHub Web & Mobile App)
2. Self-contained Dark-Mode Web Console -> docs/index.html (works locally via double-click AND on GitHub Pages)
   Includes: 3-market sleeve cards, macro EMA50 regime lamps, SVG equity curve, live positions,
   breakout radar with visual proximity bars & earnings countdowns, trade reviews, and an
   interactive Stage 1 Manual Risk Calculator ("以损定仓 + TP2 >= 2:1 + TP1 1/3").
"""

import csv
import json
import os
from typing import Dict, List


def _load_equity_history(equity_csv: str, max_points: int = 120) -> List[Dict]:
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
        out.append({"ts": ts, "crypto": round(c, 2), "us": round(u, 2), "hk": round(h, 2), "total": round(c + u + h, 2)})
    return out


def _load_trades(trades_csv: str, max_rows: int = 50) -> List[Dict]:
    if not os.path.exists(trades_csv):
        return []
    with open(trades_csv, "r", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    return rows[-max_rows:][::-1]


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
        f"> **策略版本**：`Exp #43b2 + RiskGuard`（日线 20 根突破 + 55 日双速共振 + ATR 移动止损 + 龙头 EMA50 + 财报前 3 天避雷 + 在途风险 ≤ 3% + 跳空滑点 ≤ 3%）  ",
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
            up = p.get("unrealized_pnl", 0.0)
            up_icon = "🟢" if up >= 0 else "🔴"
            lines.append(
                f"| `{m_key.upper()}` | **{sym}** | {side_tag} | `{p['entry_price']:.4f}` | "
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


def write_web_console_html(state: Dict, equity_csv: str, trades_csv: str, html_out_path: str) -> None:
    """Generate self-contained dark-mode interactive web dashboard (docs/index.html)."""
    os.makedirs(os.path.dirname(html_out_path), exist_ok=True)
    payload = {
        "state": state,
        "equity_history": _load_equity_history(equity_csv),
        "trades": _load_trades(trades_csv),
    }
    data_json = json.dumps(payload, ensure_ascii=False)

    html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Paper #6 三市场交易控制台 — Exp #43b2</title>
<style>
  :root {{
    --bg: #0b0f17;
    --panel: #111827;
    --panel-2: #161f31;
    --border: #1f2937;
    --text: #e5e7eb;
    --muted: #9ca3af;
    --green: #10b981;
    --green-bg: rgba(16, 185, 129, 0.14);
    --red: #ef4444;
    --red-bg: rgba(239, 68, 68, 0.14);
    --amber: #f59e0b;
    --amber-bg: rgba(245, 158, 11, 0.14);
    --blue: #3b82f6;
    --purple: #a855f7;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
    line-height: 1.5;
  }}
  .wrap {{ max-width: 1200px; margin: 0 auto; padding: 18px 16px 48px; }}
  .topbar {{
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: 12px; padding-bottom: 16px; border-bottom: 1px solid var(--border); margin-bottom: 18px;
  }}
  .title {{ font-size: 20px; font-weight: 700; display: flex; align-items: center; gap: 10px; }}
  .pill {{
    font-size: 12px; padding: 3px 9px; border-radius: 999px; font-weight: 600;
    background: rgba(59,130,246,.16); color: #93c5fd; border: 1px solid rgba(59,130,246,.3);
  }}
  .meta {{ font-size: 12px; color: var(--muted); font-variant-numeric: tabular-nums; }}
  .tabs {{ display: flex; gap: 8px; overflow-x: auto; margin-bottom: 18px; padding-bottom: 2px; }}
  .tab {{
    cursor: pointer; border: 1px solid var(--border); background: var(--panel); color: var(--muted);
    padding: 8px 14px; border-radius: 10px; font-size: 13px; font-weight: 600; white-space: nowrap;
    transition: all .15s;
  }}
  .tab.active {{ background: #1d4ed8; color: #fff; border-color: #2563eb; }}
  .grid-4 {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(230px, 1fr)); gap: 14px; margin-bottom: 18px; }}
  .card {{
    background: var(--panel); border: 1px solid var(--border); border-radius: 14px; padding: 16px;
  }}
  .card-title {{ font-size: 12px; color: var(--muted); display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px; }}
  .big {{ font-size: 26px; font-weight: 700; font-variant-numeric: tabular-nums; }}
  .sub {{ font-size: 12px; color: var(--muted); margin-top: 6px; display: flex; justify-content: space-between; gap: 8px; }}
  .badge {{ font-size: 11px; padding: 2px 8px; border-radius: 999px; font-weight: 700; display: inline-flex; align-items: center; gap: 4px; }}
  .b-green {{ background: var(--green-bg); color: var(--green); }}
  .b-red {{ background: var(--red-bg); color: var(--red); }}
  .b-amber {{ background: var(--amber-bg); color: var(--amber); }}
  .b-gray {{ background: #1f2937; color: var(--muted); }}
  .section-h {{ font-size: 15px; font-weight: 700; margin: 0 0 12px; display: flex; align-items: center; justify-content: space-between; }}
  .tbl-wrap {{ overflow-x: auto; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; font-variant-numeric: tabular-nums; }}
  th {{ text-align: left; color: var(--muted); font-weight: 600; font-size: 12px; padding: 9px 10px; border-bottom: 1px solid var(--border); white-space: nowrap; }}
  td {{ padding: 10px; border-bottom: 1px solid rgba(31,41,55,.65); white-space: nowrap; }}
  tr:hover td {{ background: rgba(255,255,255,.02); }}
  .mono {{ font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }}
  .bar-bg {{ width: 92px; height: 7px; background: #1f2937; border-radius: 999px; overflow: hidden; display: inline-block; vertical-align: middle; margin-right: 6px; }}
  .bar-fg {{ height: 100%; border-radius: 999px; }}
  .pos {{ color: var(--green); }}
  .neg {{ color: var(--red); }}
  .hidden {{ display: none; }}
  .chart-box {{ width: 100%; height: 220px; position: relative; }}
  .form-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 12px; }}
  label {{ display: block; font-size: 12px; color: var(--muted); margin-bottom: 4px; }}
  input, select {{
    width: 100%; padding: 9px 10px; border-radius: 8px; border: 1px solid var(--border);
    background: var(--panel-2); color: var(--text); font-size: 14px; font-family: inherit;
  }}
  .result-box {{
    margin-top: 16px; padding: 14px; border-radius: 12px; border: 1px solid var(--border); background: var(--panel-2);
  }}
  .review-card {{
    background: var(--panel-2); border: 1px solid var(--border); border-radius: 12px; padding: 14px; margin-bottom: 10px;
    font-size: 13px; white-space: pre-wrap;
  }}
  .filter-row {{ display: flex; gap: 6px; }}
  .fbtn {{
    cursor: pointer; border: 1px solid var(--border); background: var(--panel-2); color: var(--muted);
    padding: 4px 10px; border-radius: 8px; font-size: 12px;
  }}
  .fbtn.active {{ background: #2563eb; color: #fff; border-color: #3b82f6; }}
</style>
</head>
<body>
<div class="wrap">
  <div class="topbar">
    <div>
      <div class="title">📊 Paper #6 三市场交易控制台 <span class="pill">Exp #43b2 · 云端24/7</span></div>
      <div class="meta" id="metaLine">加载中...</div>
    </div>
    <div class="meta" id="safetyLine">🛡️ 日亏 -3% 熔断 · #26 数据冻结保护 · 财报前3天避雷</div>
  </div>

  <div class="tabs">
    <button class="tab active" onclick="switchTab('overview', this)">📈 实时总览与持仓</button>
    <button class="tab" onclick="switchTab('radar', this)">🎯 20日突破雷达 & 财报</button>
    <button class="tab" onclick="switchTab('reviews', this)">📝 逐笔复盘 & 成交记录</button>
    <button class="tab" onclick="switchTab('copilot', this)">🧮 手动以损定仓计算器 (Stage 1)</button>
  </div>

  <div id="tab-overview">
    <div class="grid-4" id="kpiCards"></div>
    <div class="card" style="margin-bottom:18px;">
      <div class="section-h"><span>当前持仓明细</span><span class="meta" id="posCountMeta"></span></div>
      <div class="tbl-wrap"><table>
        <thead><tr><th>市场</th><th>标的</th><th>方向</th><th>开仓价</th><th>现价</th><th>动态止损</th><th>距止损</th><th>名义仓位</th><th>风险预算</th><th>浮动盈亏</th></tr></thead>
        <tbody id="posBody"></tbody>
      </table></div>
    </div>
    <div class="card">
      <div class="section-h"><span>三市场合并净值曲线</span><span class="meta">单位：USD（每轮云端自动记录）</span></div>
      <div class="chart-box" id="eqChart"></div>
    </div>
  </div>

  <div id="tab-radar" class="hidden">
    <div class="card">
      <div class="section-h">
        <span>全市场动态突破雷达（按大盘多空自动切换 20H/20L）</span>
        <div class="filter-row">
          <button class="fbtn active" onclick="renderRadar('all', this)">全部</button>
          <button class="fbtn" onclick="renderRadar('crypto', this)">币安</button>
          <button class="fbtn" onclick="renderRadar('us', this)">美股</button>
          <button class="fbtn" onclick="renderRadar('hk', this)">港股</button>
        </div>
      </div>
      <div class="tbl-wrap"><table>
        <thead><tr><th>市场</th><th>标的</th><th>现价</th><th>ATR%</th><th>目标通道(20H/20L)</th><th>触发进度</th><th>下次财报</th><th>信号</th></tr></thead>
        <tbody id="radarBody"></tbody>
      </table></div>
    </div>
  </div>

  <div id="tab-reviews" class="hidden">
    <div class="card" style="margin-bottom:18px;">
      <div class="section-h"><span>每笔完成交易自动复盘总结</span><span class="meta">严格复盘、绝不自动偷改参数</span></div>
      <div id="reviewsList"></div>
    </div>
    <div class="card">
      <div class="section-h"><span>历史平仓流水 (trades.csv)</span></div>
      <div class="tbl-wrap"><table>
        <thead><tr><th>平仓时间</th><th>市场</th><th>标的</th><th>方向</th><th>入场</th><th>出场</th><th>净盈亏</th><th>R倍数</th><th>原因</th></tr></thead>
        <tbody id="tradesBody"></tbody>
      </table></div>
    </div>
  </div>

  <div id="tab-copilot" class="hidden">
    <div class="card">
      <div class="section-h"><span>Stage 1 手动交易风控校验器（师傅规矩硬编码）</span><span class="badge b-amber">默认风险 $14 · 上限 $21 · TP2 ≥ 2:1</span></div>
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
  </div>
</div>

<script>
window.__PAPER_DATA__ = {data_json};
const D = window.__PAPER_DATA__;
const S = D.state;

function switchTab(id, btn) {{
  ['overview','radar','reviews','copilot'].forEach(t => document.getElementById('tab-'+t).classList.add('hidden'));
  document.getElementById('tab-'+id).classList.remove('hidden');
  document.querySelectorAll('.tab').forEach(b => b.classList.remove('active'));
  btn.classList.add('active');
}}

function fmtMoney(v) {{
  const sign = v > 0 ? '+' : (v < 0 ? '-' : '');
  return sign + '$' + Math.abs(v).toFixed(2);
}}

function renderOverview() {{
  document.getElementById('metaLine').textContent = `轮次 #${{S.cycles}} ｜ 更新于 ${{S.last_updated}} ｜ 自动每小时云端同步`;
  const defs = [
    ['crypto', '🟡 币安加密 (5x多空)', '实盘候选'],
    ['us', '🔵 美股 (1x做多)', '前向验证'],
    ['hk', '🟣 港股 (1x做多)', '纯对照'],
  ];
  let gInit = 0, gTot = 0, gUpnl = 0, totalPos = 0;
  let cardsHtml = '';
  defs.forEach(([k, name, role]) => {{
    const sl = S.sleeves[k];
    const upnl = Object.values(sl.positions || {{}}).reduce((a,p) => a + (p.unrealized_pnl||0), 0);
    const tot = sl.cash_equity + upnl;
    const ret = (tot / sl.initial_equity - 1) * 100;
    gInit += sl.initial_equity; gTot += tot; gUpnl += upnl; totalPos += Object.keys(sl.positions||{{}}).length;
    const ri = sl.regime_info || {{}};
    let regBadge = '<span class="badge b-gray">大盘待刷新</span>';
    if (ri.regime === 'BULL') regBadge = `<span class="badge b-green">● ${{ri.leader}} BULL</span>`;
    else if (ri.regime === 'BEAR') regBadge = `<span class="badge b-red">● ${{ri.leader}} BEAR</span>`;
    const rCls = ret > 0 ? 'pos' : (ret < 0 ? 'neg' : '');
    cardsHtml += `
      <div class="card">
        <div class="card-title"><span>${{name}}</span>${{regBadge}}</div>
        <div class="big">$${{tot.toFixed(2)}}</div>
        <div class="sub"><span class="${{rCls}}">${{ret>=0?'+':''}}${{ret.toFixed(2)}}% (${{fmtMoney(upnl)}})</span><span>${{role}} · 持仓 ${{Object.keys(sl.positions||{{}}).length}}/4</span></div>
        <div class="sub"><span>已平 ${{sl.closed_trades}} 笔 (${{sl.wins}}W/${{sl.losses}}L)</span><span>费 $${{sl.total_fees.toFixed(2)}}</span></div>
      </div>`;
  }});
  const gRet = (gTot / gInit - 1) * 100;
  const gCls = gRet > 0 ? 'pos' : (gRet < 0 ? 'neg' : '');
  const summaryCard = `
    <div class="card" style="border-color:#2563eb;">
      <div class="card-title"><span>💼 合并总净值</span><span class="badge b-amber">总持仓 ${{totalPos}}</span></div>
      <div class="big">$${{gTot.toFixed(2)}}</div>
      <div class="sub"><span class="${{gCls}}">${{gRet>=0?'+':''}}${{gRet.toFixed(2)}}%</span><span>初始 $${{gInit.toFixed(0)}}</span></div>
      <div class="sub"><span>浮动盈亏 ${{fmtMoney(gUpnl)}}</span><span>策略 #43b2</span></div>
    </div>`;
  document.getElementById('kpiCards').innerHTML = summaryCard + cardsHtml;
  document.getElementById('posCountMeta').textContent = `在途 ${{totalPos}} 仓`;

  // Positions
  const pRows = [];
  ['crypto','us','hk'].forEach(k => {{
    Object.values(S.sleeves[k].positions || {{}}).forEach(p => {{
      const dist = p.side === 'LONG' ? (p.last_price - p.stop_price)/p.last_price*100 : (p.stop_price - p.last_price)/p.last_price*100;
      const cls = (p.unrealized_pnl||0) >= 0 ? 'pos' : 'neg';
      pRows.push(`<tr>
        <td><span class="badge b-gray">${{k.toUpperCase()}}</span></td>
        <td class="mono"><b>${{p.symbol}}</b></td>
        <td><span class="badge ${{p.side==='LONG'?'b-green':'b-red'}}">${{p.side}}</span></td>
        <td class="mono">${{p.entry_price.toFixed(4)}}</td>
        <td class="mono">${{p.last_price.toFixed(4)}}</td>
        <td class="mono">${{p.stop_price.toFixed(4)}}</td>
        <td class="mono">${{dist.toFixed(1)}}%</td>
        <td class="mono">$${{p.notional.toFixed(1)}}</td>
        <td class="mono">$${{p.planned_risk.toFixed(2)}}</td>
        <td class="mono ${{cls}}"><b>${{fmtMoney(p.unrealized_pnl||0)}}</b></td>
      </tr>`);
    }});
  }});
  document.getElementById('posBody').innerHTML = pRows.length ? pRows.join('') : '<tr><td colspan="10" style="color:var(--muted);text-align:center;padding:20px;">当前无持仓 — 等待日线收盘顺大盘突破信号</td></tr>';
  renderEquityChart();
}}

function renderEquityChart() {{
  const pts = D.equity_history || [];
  const box = document.getElementById('eqChart');
  if (pts.length < 2) {{
    box.innerHTML = '<div style="color:var(--muted);text-align:center;padding-top:80px;">已开始逐小时采样，积累 2 个以上时间点后自动绘制曲线。</div>';
    return;
  }}
  const W = 900, H = 200, padL = 56, padR = 16, padT = 16, padB = 26;
  const vals = pts.map(p => p.total);
  const minV = Math.min(...vals, 4190), maxV = Math.max(...vals, 4210);
  const span = Math.max(1, maxV - minV);
  const x = i => padL + (i / (pts.length - 1)) * (W - padL - padR);
  const y = v => padT + (1 - (v - minV) / span) * (H - padT - padB);
  const path = pts.map((p,i) => (i===0?'M':'L') + x(i).toFixed(1) + ',' + y(p.total).toFixed(1)).join(' ');
  const area = path + ` L${{x(pts.length-1).toFixed(1)}},${{H-padB}} L${{x(0).toFixed(1)}},${{H-padB}} Z`;
  const last = pts[pts.length-1];
  const color = last.total >= 4200 ? '#10b981' : '#ef4444';
  box.innerHTML = `<svg viewBox="0 0 ${{W}} ${{H}}" style="width:100%;height:100%;">
    <defs><linearGradient id="g" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="${{color}}" stop-opacity="0.32"/><stop offset="100%" stop-color="${{color}}" stop-opacity="0"/></linearGradient></defs>
    <line x1="${{padL}}" y1="${{y(4200).toFixed(1)}}" x2="${{W-padR}}" y2="${{y(4200).toFixed(1)}}" stroke="#374151" stroke-dasharray="4 4"/>
    <path d="${{area}}" fill="url(#g)"/>
    <path d="${{path}}" fill="none" stroke="${{color}}" stroke-width="2.5"/>
    <text x="6" y="${{padT+6}}" fill="#9ca3af" font-size="11">$${{maxV.toFixed(1)}}</text>
    <text x="6" y="${{H-padB}}" fill="#9ca3af" font-size="11">$${{minV.toFixed(1)}}</text>
    <text x="${{padL}}" y="${{H-6}}" fill="#9ca3af" font-size="11">${{pts[0].ts}}</text>
    <text x="${{W-padR-110}}" y="${{H-6}}" fill="#9ca3af" font-size="11">${{last.ts}}</text>
  </svg>`;
}}

function renderRadar(filter, btn) {{
  if (btn) {{
    document.querySelectorAll('.fbtn').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
  }}
  const markets = filter === 'all' ? ['crypto','us','hk'] : [filter];
  const cryptoBear = (S.sleeves.crypto.regime_info || {{}}).regime === 'BEAR';
  const rows = [];
  markets.forEach(m => {{
    (S.sleeves[m].scan || []).forEach(r => {{
      const useLow = (m === 'crypto' && cryptoBear);
      const targetPx = useLow ? (r.lo_20 || r.hi_20) : r.hi_20;
      const dist = useLow ? (r.vs_lo_pct ?? r.vs_hi_pct) : r.vs_hi_pct;
      rows.push({{...r, market: m, useLow, targetPx, dist}});
    }});
  }});
  rows.sort((a,b) => Math.abs(a.dist) - Math.abs(b.dist));
  document.getElementById('radarBody').innerHTML = rows.map(r => {{
    let pct, barColor, chLabel, distTxt;
    if (r.useLow) {{
      pct = Math.max(4, Math.min(100, 100 - r.dist * 3.3));
      barColor = r.dist <= 0 ? '#ef4444' : (r.dist < 5 ? '#f59e0b' : '#3b82f6');
      chLabel = `20L ${{r.targetPx.toFixed(4)}}`;
      distTxt = `🔴空 ${{r.dist>=0?'+':''}}${{r.dist.toFixed(2)}}%`;
    }} else {{
      pct = Math.max(4, Math.min(100, 100 + r.dist * 3.3));
      barColor = r.dist >= 0 ? '#10b981' : (r.dist > -5 ? '#f59e0b' : '#3b82f6');
      chLabel = `20H ${{r.targetPx.toFixed(4)}}`;
      distTxt = `🟢多 ${{r.dist>=0?'+':''}}${{r.dist.toFixed(2)}}%`;
    }}
    const name = r.label !== r.symbol ? `${{r.symbol}} (${{r.label}})` : r.symbol;
    const sig = r.signal || '-';
    let sigBadge = '<span style="color:var(--muted)">·</span>';
    if (sig === 'LONG' || sig === 'SHORT' || sig.includes('共振')) sigBadge = `<span class="badge b-green">${{sig}}</span>`;
    else if (sig !== '-') sigBadge = `<span class="badge b-amber">${{sig}}</span>`;
    const ern = r.earnings_tag || '-';
    const ernHtml = ern.startsWith('⚠️') ? `<span class="badge b-red">${{ern}}</span>` : `<span class="meta">${{ern}}</span>`;
    return `<tr>
      <td><span class="badge b-gray">${{r.market.toUpperCase()}}</span></td>
      <td class="mono"><b>${{name}}</b></td>
      <td class="mono">${{r.price.toFixed(4)}}</td>
      <td class="mono">${{r.atr_pct.toFixed(2)}}%</td>
      <td class="mono">${{chLabel}}</td>
      <td class="mono"><span class="bar-bg"><span class="bar-fg" style="width:${{pct}}%;background:${{barColor}};"></span></span>${{distTxt}}</td>
      <td>${{ernHtml}}</td>
      <td>${{sigBadge}}</td>
    </tr>`;
  }}).join('');
}}

function renderReviews() {{
  const revs = (S.recent_reviews || []).slice().reverse();
  document.getElementById('reviewsList').innerHTML = revs.length
    ? revs.map(r => `<div class="review-card">${{r.replace(/</g,'&lt;')}}</div>`).join('')
    : '<div style="color:var(--muted);padding:12px 0;">暂无已平仓交易。每完成一笔交易后，系统会自动在此追加结构化复盘并同步推送至 Telegram。</div>';
  const trs = D.trades || [];
  document.getElementById('tradesBody').innerHTML = trs.length
    ? trs.map(t => {{
        const np = parseFloat(t.net_pnl || 0);
        return `<tr>
          <td class="mono">${{t.closed_at}}</td><td>${{(t.market||'').toUpperCase()}}</td><td class="mono"><b>${{t.symbol}}</b></td>
          <td>${{t.side}}</td><td class="mono">${{parseFloat(t.entry_price).toFixed(4)}}</td><td class="mono">${{parseFloat(t.exit_price).toFixed(4)}}</td>
          <td class="mono ${{np>=0?'pos':'neg'}}"><b>${{fmtMoney(np)}}</b></td><td class="mono">${{t.r_multiple}}R</td><td>${{t.exit_reason}}</td>
        </tr>`;
      }}).join('')
    : '<tr><td colspan="9" style="color:var(--muted);text-align:center;padding:18px;">暂无历史平仓流水</td></tr>';
}}

function calcCopilot() {{
  const sym = document.getElementById('cSym').value.trim().toUpperCase();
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

  if (slDist <= 0 || tp1Dist <= 0 || tp2Dist <= 0 || entry <= 0) {{
    box.innerHTML = '<span class="badge b-red">❌ 价格顺序无效</span> 请检查入场价、止损与止盈方向是否一致。';
    return;
  }}
  const rr1 = tp1Dist / slDist, rr2 = tp2Dist / slDist;
  const qty = risk / slDist, notional = qty * entry, margin5x = notional / 5;
  const q1 = qty / 3, q2 = qty - q1;
  const blended = q1 * tp1Dist + q2 * tp2Dist;
  const reqEntry = (tp2 + 2 * sl) / 3;

  let alerts = [];
  if (riskPct > 1.5001) alerts.push(`<span class="badge b-red">🚨 风险超标</span> 当前风险 $${{risk.toFixed(2)}} (${{riskPct.toFixed(2)}}%) > 1.5% 上限 ($${{(eq*0.015).toFixed(2)}})`);
  if (rr2 < 2.0) alerts.push(`<span class="badge b-red">🚫 TP2 盈亏比不足</span> 当前 ${{rr2.toFixed(2)}}:1 < 2.0:1，需将入场价优化至 <b>${{reqEntry.toFixed(4)}}</b> 或放弃`);
  const status = alerts.length ? alerts.join('<br/>') : '<span class="badge b-green">✅ 通过师傅全部规矩（可下单）</span>';

  box.innerHTML = `
    <div style="margin-bottom:10px;">${{status}}</div>
    <div class="grid-4" style="margin-bottom:0;">
      <div><div class="meta">建议总仓位 (${{sym}})</div><div class="mono" style="font-size:18px;font-weight:700;">${{qty.toFixed(4)}}</div><div class="meta">名义 $${{notional.toFixed(1)}} · 5x保证金 $${{margin5x.toFixed(1)}}</div></div>
      <div><div class="meta">止损距离 / 风险占比</div><div class="mono" style="font-size:18px;font-weight:700;">${{(slDist/entry*100).toFixed(2)}}%</div><div class="meta">风险 $${{risk.toFixed(2)}} (${{riskPct.toFixed(2)}}%)</div></div>
      <div><div class="meta">TP1 减仓 1/3 数量</div><div class="mono" style="font-size:18px;font-weight:700;">${{q1.toFixed(4)}}</div><div class="meta">盈亏比 ${{rr1.toFixed(2)}}:1 (非主目标)</div></div>
      <div><div class="meta">TP2 主目标 2/3 数量</div><div class="mono" style="font-size:18px;font-weight:700;">${{q2.toFixed(4)}}</div><div class="meta">盈亏比 <b>${{rr2.toFixed(2)}}:1</b> · 混合预估 +$${{blended.toFixed(2)}}</div></div>
    </div>`;
}}

renderOverview();
renderRadar('all');
renderReviews();
calcCopilot();
</script>
</body>
</html>
"""
    with open(html_out_path, "w", encoding="utf-8") as f:
        f.write(html)
