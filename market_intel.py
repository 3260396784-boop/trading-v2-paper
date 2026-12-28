"""
Market Intelligence Fetcher (WallstreetCN-style 7x24 News + Macro Calendar + Stock Earnings).

Zero external dependencies (Python stdlib only). Uses ONLY public read-only endpoints:
1. WallstreetCN public 7x24 live newsflash (global, US stocks, crypto)
2. WallstreetCN public global macro economic calendar (4 parallel 12-day windows: -2d..+46d
   covering NFP, CPI, Core PCE, FOMC, GDP, Retail Sales, ISM PMI, Jobless Claims, China data)
3. Dual-source Earnings Calendar:
   - All tracked US + HK pool earnings dates from state/paper_state.json
   - Nasdaq official public earnings calendar (next 20 days: pre/after-market, EPS forecast,
     last-year EPS, market cap for pool stocks + Wall Street >=$40B mega-caps)

Outputs -> state/market_intel.json in ~8-12 seconds total.
"""

import concurrent.futures
import json
import os
import re
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Tuple

from equity_client import DEFAULT_HK_UNIVERSE, DEFAULT_US_UNIVERSE, HK_NAMES

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_DIR = os.path.join(BASE_DIR, "state")
INTEL_FILE = os.path.join(STATE_DIR, "market_intel.json")
PAPER_STATE_FILE = os.path.join(STATE_DIR, "paper_state.json")

CST = timezone(timedelta(hours=8))
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"

US_NAMES = {
    "NVDA": "英伟达", "AAPL": "苹果", "MSFT": "微软", "TSLA": "特斯拉",
    "META": "Meta", "AMZN": "亚马逊", "GOOGL": "谷歌", "AMD": "AMD",
    "PLTR": "Palantir", "COIN": "Coinbase", "AVGO": "博通", "NFLX": "奈飞",
    "ORCL": "甲骨文", "CRM": "Salesforce", "UBER": "优步", "TSM": "台积电",
    "ARM": "Arm", "MSTR": "MicroStrategy", "HOOD": "Robinhood", "MU": "美光",
    "CRWD": "CrowdStrike", "SHOP": "Shopify", "JPM": "摩根大通", "GS": "高盛",
    "WFC": "富国银行", "BAC": "美国银行", "C": "花旗集团", "MS": "摩根士丹利",
    "BLK": "贝莱德", "UNH": "联合健康", "JNJ": "强生", "PG": "宝洁",
    "LLY": "礼来", "ASML": "阿斯麦", "BABA": "阿里巴巴", "PDD": "拼多多",
    "WMT": "沃尔玛", "COST": "开市客", "IBM": "IBM", "INTC": "英特尔",
    "QCOM": "高通", "TXN": "德州仪器", "GE": "通用电气", "CAT": "卡特彼勒",
    "V": "Visa", "MA": "万事达", "XOM": "埃克森美孚", "CVX": "雪佛龙",
    "DAL": "达美航空", "TSMC": "台积电", "MS": "摩根士丹利", "SCHW": "嘉信理财",
}

CORE_MACRO_KEYWORDS = (
    "非农", "失业率", "PCE", "CPI", "PPI", "美联储", "FOMC", "利率", "鲍威尔",
    "GDP", "初请失业金", "零售销售", "ISM", "PMI", "ADP", "密歇根", "JOLTs",
    "耐用品", "消费者信心", "LPR", "社融", "M2", "央行", "国债",
)

SPOTLIGHT_DEFS = [
    ("NFP", "美国非农就业 (NFP)", ("非农",), "🔥 核弹级：剧烈波动 BTC / 纳指 / 黄金 / 美元"),
    ("CPI", "美国 CPI 通胀", ("CPI",), "🔥 核弹级：直接定价美联储降息路径"),
    ("PCE", "美国核心 PCE", ("PCE",), "🔥 核弹级：美联储最青睐通胀指标"),
    ("FOMC", "美联储利率 / 纪要", ("美联储", "FOMC", "联邦基金"), "🔥 核弹级：决定全球流动性预期"),
    ("GDP", "美国 GDP / 零售", ("GDP", "零售销售"), "⚡ 重点：衡量美国经济软/硬着陆"),
    ("PMI", "ISM / 制造业 PMI", ("ISM", "PMI", "初请失业金"), "⚡ 高频：经济景气度与就业脉冲"),
]


def _get_json(url: str, timeout: int = 8, referer: str = "https://wallstreetcn.com/") -> Dict:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json, text/plain, */*",
            "Referer": referer,
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _cst_str(ts: int, fmt: str = "%Y-%m-%d %H:%M") -> str:
    return datetime.fromtimestamp(ts, tz=CST).strftime(fmt)


def fetch_wscn_lives(limit_global: int = 35) -> List[Dict]:
    """Fetch 7x24 global, US-stock, and crypto live newsflashes in parallel."""
    channels = [
        ("global-channel", limit_global, "全球"),
        ("us-stock-channel", 15, "美股"),
        ("blockchain-channel", 12, "加密"),
    ]

    def _one(ch_def):
        ch, lim, default_cat = ch_def
        url = f"https://api-one-wscn.awtmt.com/apiv1/content/lives?channel={ch}&client=pc&limit={lim}"
        try:
            payload = _get_json(url, timeout=8)
            return default_cat, (payload.get("data", {}).get("items") or [])
        except Exception:
            return default_cat, []

    merged: Dict[int, Dict] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
        for default_cat, items in ex.map(_one, channels):
            for it in items:
                iid = it.get("id")
                if not iid:
                    continue
                ts = int(it.get("display_time") or 0)
                text = (it.get("content_text") or "").strip()
                title = (it.get("title") or "").strip()
                if not text and not title:
                    continue
                score = int(it.get("score") or 1)
                ch_list = it.get("channels") or []
                if "blockchain-channel" in ch_list or default_cat == "加密":
                    cat = "加密"
                elif "us-stock-channel" in ch_list or default_cat == "美股":
                    cat = "美股"
                elif any(k in (title + text) for k in ("美联储", "非农", "CPI", "PCE", "央行", "GDP", "关税", "美债", "降息")):
                    cat = "宏观"
                else:
                    cat = default_cat

                prev = merged.get(iid)
                if prev is None or score > prev["score"]:
                    merged[iid] = {
                        "id": iid,
                        "ts": ts,
                        "time_cst": _cst_str(ts, "%m-%d %H:%M") if ts else "",
                        "date_cst": _cst_str(ts, "%Y-%m-%d") if ts else "",
                        "title": title,
                        "text": text[:500],
                        "score": score,
                        "important": score >= 2,
                        "category": cat,
                        "uri": it.get("uri") or "",
                    }

    out = sorted(merged.values(), key=lambda x: x["ts"], reverse=True)
    return out[:55]


def fetch_wscn_macro_calendar() -> Tuple[List[Dict], List[Dict]]:
    """
    Fetch WallstreetCN macro calendar across 4 parallel 12-day windows (-2d..+46d).
    Returns (events, us_core_spotlight).
    """
    now_ts = int(time.time())
    windows = [
        (now_ts - 2 * 86400, now_ts + 10 * 86400),
        (now_ts + 10 * 86400, now_ts + 22 * 86400),
        (now_ts + 22 * 86400, now_ts + 34 * 86400),
        (now_ts + 34 * 86400, now_ts + 46 * 86400),
    ]

    def _one(win):
        st, ed = win
        url = f"https://api-one-wscn.awtmt.com/apiv1/finance/macrodatas?start={st}&end={ed}"
        try:
            payload = _get_json(url, timeout=9)
            return payload.get("data", {}).get("items") or []
        except Exception:
            return []

    raw_items: List[Dict] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        for chunk in ex.map(_one, windows):
            raw_items.extend(chunk)

    events: List[Dict] = []
    seen = set()
    for it in raw_items:
        eid = it.get("id")
        if eid in seen:
            continue
        seen.add(eid)
        pub_ts = int(it.get("public_date") or 0)
        if pub_ts <= 0:
            continue
        country = (it.get("country") or "").strip()
        cid = (it.get("country_id") or "").strip().upper()
        title = (it.get("title") or "").strip()
        imp = int(it.get("importance") or 1)
        is_core_kw = any(k.lower() in title.lower() for k in CORE_MACRO_KEYWORDS)

        if imp < 2 and not (cid in ("US", "CN") and is_core_kw):
            continue

        unit = (it.get("unit") or "").strip()
        actual = str(it.get("actual") or "").strip()
        forecast = str(it.get("forecast") or "").strip()
        previous = str(it.get("previous") or "").strip()

        def _fmt_val(v: str) -> str:
            if not v or v == "--":
                return "-"
            return f"{v}{unit}" if (unit and not v.endswith(unit)) else v

        events.append({
            "id": eid,
            "ts": pub_ts,
            "time_cst": _cst_str(pub_ts, "%m-%d %H:%M"),
            "full_cst": _cst_str(pub_ts, "%Y-%m-%d %H:%M"),
            "date_cst": _cst_str(pub_ts, "%Y-%m-%d"),
            "country": country or cid,
            "country_id": cid,
            "title": title,
            "importance": imp,
            "actual": _fmt_val(actual),
            "forecast": _fmt_val(forecast),
            "previous": _fmt_val(previous),
            "released": bool(actual and actual != "--"),
            "is_core": is_core_kw,
            "type": it.get("calendar_type") or "FD",
        })

    events.sort(key=lambda x: x["ts"])

    spotlight: List[Dict] = []
    us_future = [e for e in events if e["country_id"] == "US" and e["ts"] >= now_ts - 3600]
    used_ids = set()
    for code, label, kws, impact in SPOTLIGHT_DEFS:
        candidates = [
            e for e in us_future
            if e["id"] not in used_ids and any(k.lower() in e["title"].lower() for k in kws)
        ]
        if not candidates:
            continue
        high = [e for e in candidates if e["importance"] >= 3]
        match = high[0] if high else candidates[0]
        used_ids.add(match["id"])
        spotlight.append({
            "code": code,
            "label": label,
            "impact": impact,
            "title": match["title"],
            "ts": match["ts"],
            "full_cst": match["full_cst"],
            "importance": match["importance"],
            "previous": match["previous"],
            "forecast": match["forecast"],
            "actual": match["actual"],
            "released": match["released"],
        })

    return events[:180], spotlight


def _parse_mcap_usd(raw: str) -> float:
    if not raw:
        return 0.0
    digits = re.sub(r"[^0-9.]", "", str(raw))
    try:
        return float(digits)
    except ValueError:
        return 0.0


def _fmt_mcap(v: float) -> str:
    if v >= 1e12:
        return f"${v / 1e12:.2f}T"
    if v >= 1e9:
        return f"${v / 1e9:.0f}B"
    return "-"


def fetch_stock_earnings_calendar() -> List[Dict]:
    """
    Combine tracked US + HK pool earnings from paper_state.json + Nasdaq public earnings
    calendar across the next 20 calendar days (weekdays, Wall St >= $40B mega-caps & pool).
    """
    etfs = {"SPY", "QQQ", "IWM", "2800.HK"}
    pool_us = {s for s in DEFAULT_US_UNIVERSE if s not in etfs}
    pool_hk = {s for s in DEFAULT_HK_UNIVERSE if s not in etfs}
    pool_all = pool_us | pool_hk

    today_dt = datetime.now(CST).date()
    today_str = today_dt.strftime("%Y-%m-%d")
    records: Dict[str, Dict] = {}

    if os.path.exists(PAPER_STATE_FILE):
        try:
            with open(PAPER_STATE_FILE, "r", encoding="utf-8") as f:
                ps = json.load(f)
            for mk in ("us", "hk"):
                for r in (ps.get("sleeves", {}).get(mk, {}).get("scan") or []):
                    sym = r.get("symbol")
                    if not sym or sym in etfs:
                        continue
                    tag = r.get("earnings_tag") or ""
                    m = re.search(r"(\d{4}-\d{2}-\d{2})", tag)
                    if not m:
                        continue
                    ed = m.group(1)
                    if ed < today_str:
                        continue
                    dt_obj = datetime.strptime(ed, "%Y-%m-%d").date()
                    dleft = (dt_obj - today_dt).days
                    records[sym] = {
                        "symbol": sym,
                        "name": HK_NAMES.get(sym) or US_NAMES.get(sym) or r.get("label") or sym,
                        "market": mk.upper(),
                        "in_pool": True,
                        "date": ed,
                        "days_left": dleft,
                        "blackout": dleft <= 3,
                        "session": "-",
                        "eps_est": "-",
                        "last_eps": "-",
                        "mcap": "-",
                    }
        except Exception:
            pass

    dates_to_fetch = []
    for offset in range(0, 21):
        d = today_dt + timedelta(days=offset)
        if d.weekday() < 5:
            dates_to_fetch.append(d.strftime("%Y-%m-%d"))

    session_map = {
        "time-pre-market": "盘前",
        "time-after-hours": "盘后",
        "time-not-supplied": "待定",
    }

    def _fetch_day(dt_str: str) -> List[Dict]:
        url = f"https://api.nasdaq.com/api/calendar/earnings?date={dt_str}"
        try:
            payload = _get_json(url, timeout=5, referer="https://www.nasdaq.com/")
            rows = (payload.get("data") or {}).get("rows") or []
        except Exception:
            return []
        hits = []
        dt_obj = datetime.strptime(dt_str, "%Y-%m-%d").date()
        dleft = (dt_obj - today_dt).days
        for r in rows:
            sym = (r.get("symbol") or "").strip().upper()
            if not sym:
                continue
            mcap = _parse_mcap_usd(r.get("marketCap") or "")
            if sym not in pool_us and mcap < 40e9:
                continue
            hits.append({
                "symbol": sym,
                "name": US_NAMES.get(sym) or (r.get("name") or sym)[:24],
                "market": "US",
                "in_pool": sym in pool_all,
                "date": dt_str,
                "days_left": dleft,
                "blackout": dleft <= 3,
                "session": session_map.get(r.get("time") or "", "待定"),
                "eps_est": r.get("epsForecast") or "-",
                "last_eps": r.get("lastYearEPS") or "-",
                "mcap": _fmt_mcap(mcap),
            })
        return hits

    # Quick single-date probe first so slow/blocked Nasdaq never stalls a 15m cycle
    if dates_to_fetch:
        probe_hits = _fetch_day(dates_to_fetch[0])
        for rec in probe_hits:
            records[rec["symbol"]] = rec
        # Only fan out if probe returned data cleanly (or check next 12 weekdays)
        if len(dates_to_fetch) > 1:
            try:
                _get_json(f"https://api.nasdaq.com/api/calendar/earnings?date={dates_to_fetch[1]}", timeout=4, referer="https://www.nasdaq.com/")
                with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
                    for hits in ex.map(_fetch_day, dates_to_fetch[1:13]):
                        for rec in hits:
                            records[rec["symbol"]] = rec
            except Exception:
                pass

    out = sorted(records.values(), key=lambda x: (x["days_left"], not x["in_pool"], x["symbol"]))
    return out


def refresh_market_intel(force: bool = False) -> Dict:
    """Refresh state/market_intel.json in parallel (~8-12s)."""
    os.makedirs(STATE_DIR, exist_ok=True)
    existing: Dict = {}
    if os.path.exists(INTEL_FILE):
        try:
            with open(INTEL_FILE, "r", encoding="utf-8") as f:
                existing = json.load(f)
        except Exception:
            existing = {}

    now_ts = int(time.time())
    last_ern_ts = int(existing.get("earnings_updated_epoch") or 0)
    need_earnings = force or (now_ts - last_ern_ts >= 10800) or not existing.get("earnings")

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
        f_lives = ex.submit(fetch_wscn_lives)
        f_macro = ex.submit(fetch_wscn_macro_calendar)
        f_earn = ex.submit(fetch_stock_earnings_calendar) if need_earnings else None

        lives = f_lives.result()
        macro_events, spotlight = f_macro.result()
        earnings = f_earn.result() if f_earn else existing.get("earnings", [])

    intel = {
        "updated_at": _cst_str(now_ts, "%Y-%m-%d %H:%M:%S CST"),
        "updated_epoch": now_ts,
        "earnings_updated_epoch": now_ts if need_earnings else last_ern_ts,
        "lives": lives if lives else existing.get("lives", []),
        "macro_events": macro_events if macro_events else existing.get("macro_events", []),
        "us_core_spotlight": spotlight if spotlight else existing.get("us_core_spotlight", []),
        "earnings": earnings if earnings else existing.get("earnings", []),
    }

    tmp = INTEL_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(intel, f, ensure_ascii=False, indent=2)
    os.replace(tmp, INTEL_FILE)
    return intel


def refresh_market_intel_safe(force: bool = False) -> Dict:
    try:
        return refresh_market_intel(force=force)
    except Exception:
        return {}


if __name__ == "__main__":
    t0 = time.time()
    data = refresh_market_intel(force=True)
    print(
        f"Market Intel OK in {time.time()-t0:.1f}s @ {data['updated_at']} | "
        f"lives={len(data['lives'])} macro={len(data['macro_events'])} "
        f"spotlight={len(data['us_core_spotlight'])} earnings={len(data['earnings'])}"
    )
    for sp in data["us_core_spotlight"]:
        print(f"  [{sp['code']}] {sp['full_cst']} ({sp['importance']}★) | {sp['title']} | 前:{sp['previous']} 预:{sp['forecast']}")
    for er in data["earnings"][:8]:
        print(f"  [EARN] {er['date']} (D-{er['days_left']}) {er['market']} {er['symbol']}({er['name']}) {er['session']} EPS:{er['eps_est']} 前:{er['last_eps']} {er['mcap']}")
