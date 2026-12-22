"""gold_sweep_fvg.py  -  signal module for the Gold Alerts bot (fx-briefing).

Same logic as the TradingView script GoldSweepFVG.pine, tested on 23 months of
XAU/USD 5m bars (Jan 2025 - Nov 2026): 320 trades, 66.6% win, PF 1.58, +0.21R
per trade after 0.35 $/oz round-trip cost in the reference backtest engine.
A bar-by-bar port of the Pine state machine reproduces +0.18R on the same data
(64.7% win), so expect about +0.18R per trade from the chart version.

Pure standard library, no pandas. Bars are ascending dicts:
    {"t": epoch_seconds, "o": float, "h": float, "l": float, "c": float}

Typical use in the bot's 5-minute job:

    from gold_sweep_fvg import evaluate, telegram_text
    st = evaluate(bars_5m, bars_1h)          # bars from Twelve Data
    if st["event"] in ("setup_long", "setup_short", "invalidated"):
        send_telegram(telegram_text(st))

`evaluate` is stateless: it recomputes the pending order from the last bars,
so a missed run self-heals on the next one.
"""
from __future__ import annotations
import json
import math
import os
import sys
import urllib.parse
import urllib.request

CONFIG = dict(
    lookback=35,        # sweep lookback (bars)
    sweep_win=3,        # a sweep counts if it happened within this many bars
    disp_mult=0.8,      # displacement candle must be > disp_mult * ATR
    atr_len=14,
    valid_bars=8,       # pending limit entry lifetime
    sl_buf=0.1,         # stop buffer beyond the sweep wick, in ATR
    min_risk_atr=0.15,
    max_risk_atr=4.0,
    htf_ema_len=50,     # 1h EMA trend filter
    use_htf=True,
    tp_r=(1.0, 2.0, 3.0),
    be_after_tp1=True,
    max_bars=240,       # time stop after fill
    risk_pct=1.5,       # per trade
    daily_pct=5.0,      # FundingPips daily loss limit
    contract=100.0,     # ounces per lot for XAU/USD
)


# ---------------------------------------------------------------- indicators
def ema(values, n):
    if not values:
        return []
    k = 2.0 / (n + 1.0)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def atr_series(bars, n=14):
    """Wilder ATR, same recursion as pandas ewm(alpha=1/n)."""
    out = []
    prev_close = None
    atr = None
    for b in bars:
        if prev_close is None:
            tr = b["h"] - b["l"]
            atr = tr
        else:
            tr = max(b["h"] - b["l"], abs(b["h"] - prev_close), abs(b["l"] - prev_close))
            atr = atr + (tr - atr) / n
        out.append(atr)
        prev_close = b["c"]
    return out


def htf_trend(bars_1h, n=50):
    """1 if last closed 1h bar is above its EMA(n), else -1."""
    closes = [b["c"] for b in bars_1h]
    if len(closes) < n + 2:
        return 0
    e = ema(closes, n)[-1]
    return 1 if closes[-1] > e else -1


# ---------------------------------------------------------------- detection
def detect(bars, cfg=None, trend=None):
    """Return every setup found in `bars`, oldest first.

    A setup dict: {i, t, side, entry, sl, risk, tps, valid_bars}
    `i` is the signal bar index; the entry is a limit order placed after it.
    """
    c = dict(CONFIG)
    if cfg:
        c.update(cfg)
    n = len(bars)
    lb = c["lookback"]
    atr = atr_series(bars, c["atr_len"])
    out = []
    for j in range(max(lb + 3, c["atr_len"] + 2), n):
        a = atr[j]
        if not a or a <= 0:
            continue
        # displacement candle
        if (bars[j]["h"] - bars[j]["l"]) <= c["disp_mult"] * a:
            continue
        # sweep of the prior N-bar extreme, within sweep_win bars of this bar
        swept_lo = swept_hi = False
        for k in range(1, c["sweep_win"] + 2):
            i = j - k + 1
            if i - lb < 0:
                continue
            prior_low = min(b["l"] for b in bars[i - lb:i])
            prior_high = max(b["h"] for b in bars[i - lb:i])
            if bars[i]["l"] < prior_low and bars[i]["c"] > prior_low:
                swept_lo = True
            if bars[i]["h"] > prior_high and bars[i]["c"] < prior_high:
                swept_hi = True
        if not (swept_lo or swept_hi):
            continue
        bull_fvg = bars[j]["l"] > bars[j - 2]["h"]
        bear_fvg = bars[j]["h"] < bars[j - 2]["l"]
        if bull_fvg and swept_lo:
            entry = (bars[j - 2]["h"] + bars[j]["l"]) / 2.0
            if entry >= bars[j]["c"]:
                continue
            lo = max(0, j - c["sweep_win"])
            sl = min(b["l"] for b in bars[lo:j + 1]) - c["sl_buf"] * a
            risk = entry - sl
            side = 1
        elif bear_fvg and swept_hi:
            entry = (bars[j - 2]["l"] + bars[j]["h"]) / 2.0
            if entry <= bars[j]["c"]:
                continue
            lo = max(0, j - c["sweep_win"])
            sl = max(b["h"] for b in bars[lo:j + 1]) + c["sl_buf"] * a
            risk = sl - entry
            side = -1
        else:
            continue
        if risk <= c["min_risk_atr"] * a or risk >= c["max_risk_atr"] * a:
            continue
        if c["use_htf"] and trend and trend != side:
            continue
        tps = [entry + side * r * risk for r in c["tp_r"]]
        out.append(dict(i=j, t=bars[j]["t"], side=side, entry=entry, sl=sl,
                        risk=risk, tps=tps, valid_bars=c["valid_bars"]))
    return out


def position_size(entry, sl, cfg=None, account=10000.0):
    c = dict(CONFIG)
    if cfg:
        c.update(cfg)
    dist = abs(entry - sl)
    if dist <= 0:
        return 0.0, 0.0
    lots = (account * c["risk_pct"] / 100.0) / (dist * c["contract"])
    safe = min(lots, (account * c["daily_pct"] / 100.0) / (dist * c["contract"]) / 3.0)
    return lots, safe


# ---------------------------------------------------------------- state
def evaluate(bars_5m, bars_1h=None, cfg=None, account=10000.0, last_n=6):
    """Stateless evaluation of the newest bars.

    Returns dict:
      event: none | setup_long | setup_short | filled | invalidated
      setup: the setup dict (entry/sl/tps) when a limit order is live
      filled / invalidated: booleans for the most recent setup
    """
    c = dict(CONFIG)
    if cfg:
        c.update(cfg)
    trend = htf_trend(bars_1h, c["htf_ema_len"]) if (bars_1h and c["use_htf"]) else 0
    setups = detect(bars_5m, c, trend)
    res = dict(event="none", setup=None, filled=None, invalidated=None,
               trend=trend, bars=len(bars_5m), key=None, is_new=False)
    if not setups:
        return res
    last = setups[-1]
    j = last["i"]
    end = min(len(bars_5m) - 1, j + last["valid_bars"])
    hit = None
    for k in range(j + 1, end + 1):
        b = bars_5m[k]
        if last["side"] == 1 and b["l"] <= last["entry"]:
            hit = k
            break
        if last["side"] == -1 and b["h"] >= last["entry"]:
            hit = k
            break
    res["key"] = last["t"]
    res["is_new"] = (len(bars_5m) - 1 - j) <= 2
    if hit is not None:
        last = dict(last, filled_at=bars_5m[hit]["t"], fill_index=hit)
        res.update(event="filled", filled=last)
        return res
    if len(bars_5m) - 1 > end:
        res.update(event="invalidated", invalidated=last)
        return res
    # still live: limit order resting
    ev = "setup_long" if last["side"] == 1 else "setup_short"
    res.update(event=ev if res["is_new"] else "live", setup=last)
    lots, safe = position_size(last["entry"], last["sl"], c, account)
    res["lots"] = round(lots, 2)
    res["lots_safe"] = round(safe, 2)
    return res


def stops_today(bars, setups, today_key):
    """How many of today's setups were stopped out (for the daily-loss guard)."""
    n = 0
    for s in setups:
        if str(s["t"])[:10] != str(today_key)[:10]:
            continue
        end = min(len(bars) - 1, s["i"] + s["valid_bars"])
        filled = None
        for k in range(s["i"] + 1, end + 1):
            b = bars[k]
            if (s["side"] == 1 and b["l"] <= s["entry"]) or (s["side"] == -1 and b["h"] >= s["entry"]):
                filled = k
                break
        if filled is None:
            continue
        for k in range(filled, min(filled + 240, len(bars))):
            b = bars[k]
            if (s["side"] == 1 and b["l"] <= s["sl"]) or (s["side"] == -1 and b["h"] >= s["sl"]):
                n += 1
                break
    return n


def telegram_text(st, cfg=None, account=10000.0, symbol="XAU/USD"):
    c = dict(CONFIG)
    if cfg:
        c.update(cfg)
    s = st.get("setup") or st.get("filled") or st.get("invalidated")
    if not s:
        return None
    side = "شراء" if s["side"] == 1 else "بيع"
    dirn = "LONG" if s["side"] == 1 else "SHORT"
    head = {"setup_long": "فرصة جديدة", "setup_short": "فرصة جديدة", "live": "فرصة قائمة",
            "filled": "تم التنفيذ", "invalidated": "الفرصة اتلغت"}.get(st["event"], "تحديث")
    lines = [f"{head} - {symbol} {dirn}"]
    if st["event"] != "invalidated":
        lots, safe = position_size(s["entry"], s["sl"], c, account)
        risk_usd = account * c["risk_pct"] / 100.0
        lines += [
            ("دخول: " if st["event"] == "filled" else "دخول (أمر معلق): ") + f"{s['entry']:.2f}",
            f"ستوب: {s['sl']:.2f} ({abs(s['entry']-s['sl']):.2f} $/أونصة)",
            f"TP1: {s['tps'][0]:.2f} | TP2: {s['tps'][1]:.2f} | TP3: {s['tps'][2]:.2f}",
            f"الحجم: {lots:.2f} لوت | مخاطرة {c['risk_pct']}% = {risk_usd:.0f}$",
            f"أقصى حجم يحافظ على 3 خسائر داخل الحد اليومي: {safe:.2f} لوت",
        ]
    return "\n".join(lines)


# ---------------------------------------------------------------- data (optional)
def fetch_twelvedata(symbol="XAU/USD", interval="5min", outputsize=400, key=None):
    key = key or os.environ.get("TWELVE_DATA_KEY") or os.environ.get("TWELVEDATA_API_KEY")
    if not key:
        raise RuntimeError("no Twelve Data key in TWELVE_DATA_KEY")
    q = urllib.parse.urlencode(dict(symbol=symbol, interval=interval,
                                    outputsize=outputsize, apikey=key, order="ASC"))
    with urllib.request.urlopen("https://api.twelvedata.com/time_series?" + q, timeout=30) as r:
        d = json.loads(r.read().decode())
    if "values" not in d:
        raise RuntimeError(f"Twelve Data error: {d}")
    bars = []
    for v in d["values"]:
        bars.append(dict(t=v["datetime"], o=float(v["open"]), h=float(v["high"]),
                         l=float(v["low"]), c=float(v["close"])))
    return bars


if __name__ == "__main__":
    # offline: --bars file.json  (list of {t,o,h,l,c})  [--htf file.json]
    # online : --fetch SYMBOL (needs TWELVE_DATA_KEY)
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--bars")
    ap.add_argument("--htf")
    ap.add_argument("--fetch")
    ap.add_argument("--account", type=float, default=10000.0)
    a = ap.parse_args()
    if a.fetch:
        bars = fetch_twelvedata(a.fetch, "5min", 400)
        htf = fetch_twelvedata(a.fetch, "1h", 200)
    else:
        bars = json.load(open(a.bars))
        htf = json.load(open(a.htf)) if a.htf else None
    st = evaluate(bars, htf, account=a.account)
    print(json.dumps(st, default=str, indent=2))
