"""sweep_results.py - the running record of what the sweep bot signalled.

This is a record of SIGNALS, not of anyone's account. Fady may take none, some or
all of them, and at whatever size, so nothing here is his performance and nothing
here is a broker statement. It answers one question: if someone had taken every
signal the bot posted, at the configured risk, what happened?

Files it keeps:
  reports/sweep_history.json  the trades and the last daily-summary date
  results.json                machine-readable summary, open trade, recent trades
  results.md                  the same as a table someone can read in the repo

Outcomes, per trade, with a third of the position at each target:
  stop      stopped before TP1                        -1.00R
  expired   never filled inside the 8-bar window       0.00R
  tp1       TP1 hit, stop moved to entry, then out     +0.33R
  tp2       TP2 hit, then out at entry                 +1.00R
  tp3       all three targets hit                      +2.00R
  time      still open after 240 bars, closed at market  the R it had at that bar

Every run re-walks each unresolved trade over the bars it already fetched, so a
missed run only delays the record, it never loses a trade.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone, timedelta

HIST_F = "reports/sweep_history.json"
JSON_F = "results.json"
MD_F = "results.md"
TIME_STOP_BARS = 240
MAX_TRADES = 2000

# prop challenge defaults (FundingPips 2-step standard)
CHALLENGE = dict(target_pct=8.0, max_loss_pct=10.0)


def _iso(ts):
    return datetime.fromtimestamp(int(ts), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


PLATFORM_TZ_HOURS = 3          # the bot's day boundary: 00:00 at UTC+3


def _day(iso_str):
    """The bot's own trading day for an ISO UTC timestamp (UTC+3), so the record
    agrees with the daily stop guard and the prop firm's server day."""
    if not iso_str:
        return ""
    try:
        dt = datetime.strptime(iso_str, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except Exception:
        return iso_str[:10]
    return (dt + timedelta(hours=PLATFORM_TZ_HOURS)).strftime("%Y-%m-%d")


def platform_today(now=None):
    now = now or datetime.now(timezone.utc)
    return (now + timedelta(hours=PLATFORM_TZ_HOURS)).strftime("%Y-%m-%d")


def load(path=HIST_F):
    try:
        h = json.load(open(path))
    except Exception:
        h = {}
    h.setdefault("trades", [])
    h.setdefault("last_summary_day", None)
    h.setdefault("since", _iso(datetime.now(timezone.utc).timestamp()))
    return h


def save(h, path=HIST_F):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    h["trades"] = sorted(h["trades"], key=lambda t: t.get("signal", ""))[-MAX_TRADES:]
    with open(path, "w") as f:
        json.dump(h, f, ensure_ascii=False, indent=1)


def find(h, key):
    for t in h["trades"]:
        if str(t.get("id")) == str(key):
            return t
    return None


# ---------------------------------------------------------------- recording
def record_setup(h, setup, announced, symbol="XAU/USD"):
    """Add or update one setup. \`announced\` is whether the alert actually went out."""
    key = str(setup["t"])
    t = find(h, key)
    if t is None:
        t = dict(
            id=key,
            symbol=symbol,
            signal=_iso(setup["t"]),
            side="long" if setup["side"] == 1 else "short",
            entry=round(setup["entry"], 2),
            stop=round(setup["sl"], 2),
            tp=[round(x, 2) for x in setup["tps"]],
            risk=round(setup["risk"], 4),
            valid_bars=int(setup.get("valid_bars") or 8),
            announced=bool(announced),
            filled=False,
            filled_at=None,
            filled_ts=None,
            tp_hit=[False, False, False],
            bars=0,
            outcome="open",
            r=None,
            closed_at=None,
        )
        h["trades"].append(t)
    else:
        t["announced"] = bool(t.get("announced")) or bool(announced)
    return t


def _close(t, outcome, r, ts):
    t["outcome"] = outcome
    t["r"] = round(r, 3)
    t["closed_at"] = _iso(ts)


def update(h, bars5):
    """Walk every unresolved trade forward on the bars we already have."""
    idx = {b["t"]: i for i, b in enumerate(bars5)}
    last_i = len(bars5) - 1
    for t in h["trades"]:
        if t.get("outcome") != "open":
            continue
        side = 1 if t["side"] == "long" else -1
        entry, stop, tps = t["entry"], t["stop"], t["tp"]
        risk = t["risk"] or 1e-9

        if t.get("filled"):
            k = idx.get(int(t.get("filled_ts") or 0))
            if k is None:
                continue                      # fill bar scrolled out of the window
        else:
            j = idx.get(int(t["id"]))
            if j is None:
                continue                      # signal bar scrolled out; leave it alone
            k = None
            for m in range(j + 1, min(len(bars5), j + t["valid_bars"] + 1)):
                b = bars5[m]
                if (side == 1 and b["l"] <= entry) or (side == -1 and b["h"] >= entry):
                    k = m
                    break
            if k is None:
                if last_i > j + t["valid_bars"]:
                    _close(t, "expired", 0.0, bars5[min(last_i, j + t["valid_bars"])]["t"])
                continue
            t["filled"] = True
            t["filled_ts"] = bars5[k]["t"]
            t["filled_at"] = _iso(bars5[k]["t"])

        rem = 1.0
        realized = 0.0
        hit = [False, False, False]
        for m in range(k, len(bars5)):
            b = bars5[m]
            t["bars"] = m - k + 1
            for n in range(3):
                if hit[n]:
                    continue
                lvl = tps[n]
                if (side == 1 and b["h"] >= lvl) or (side == -1 and b["l"] <= lvl):
                    hit[n] = True
                    realized += (n + 1) / 3.0
                    rem -= 1 / 3.0
                else:
                    break
            t["tp_hit"] = hit
            if hit[2]:
                _close(t, "tp3", realized, b["t"])
                break
            eff = entry if hit[0] else stop      # breakeven once TP1 is touched
            if (side == 1 and b["l"] <= eff) or (side == -1 and b["h"] >= eff):
                if hit[0]:
                    _close(t, "tp1" if not hit[1] else "tp2", realized, b["t"])
                else:
                    _close(t, "stop", realized - rem, b["t"])
                break
            if t["bars"] >= TIME_STOP_BARS:
                move = (b["c"] - entry) * side / risk
                label = "tp2" if hit[1] else ("tp1" if hit[0] else "time")
                _close(t, label, realized + rem * move, b["t"])
                break
    return h


# ---------------------------------------------------------------- summary
def summarize(h, risk_pct=1.5, daily_loss_pct=5.0, account=10000.0):
    trades = h["trades"]
    closed = [t for t in trades if t.get("outcome") not in ("open", None)]
    rs = [t["r"] or 0.0 for t in closed]
    wins = [x for x in rs if x > 0]
    losses = [x for x in rs if x < 0]

    by_day = {}
    for t in closed:
        d = _day(t.get("closed_at"))
        by_day[d] = round(by_day.get(d, 0.0) + (t["r"] or 0.0), 3)

    total = round(sum(rs), 3)
    # equity curve in R, and the deepest fall from a peak
    peak = cum = dd = 0.0
    for t in sorted(closed, key=lambda x: x.get("closed_at") or ""):
        cum += t["r"] or 0.0
        peak = max(peak, cum)
        dd = min(dd, cum - peak)

    return dict(
        since=h.get("since"),
        setups=len(trades),
        announced=sum(1 for t in trades if t.get("announced")),
        filled=sum(1 for t in trades if t.get("filled")),
        closed=len(closed),
        expired=sum(1 for t in closed if t["outcome"] == "expired"),
        open=sum(1 for t in trades if t.get("outcome") == "open"),
        wins=len(wins),
        losses=len(losses),
        win_rate=round(100.0 * len(wins) / max(1, len(wins) + len(losses)), 1),
        r_total=total,
        r_avg=round(total / max(1, len(closed)), 3),
        best_day=round(max(by_day.values()), 3) if by_day else 0.0,
        worst_day=round(min(by_day.values()), 3) if by_day else 0.0,
        max_dd=round(dd, 3),
        days=len(by_day),
        by_day=by_day,
        risk_pct=risk_pct,
        daily_loss_pct=daily_loss_pct,
        account=account,
        profit_pct=round(total * risk_pct, 2),
        worst_day_pct=round((min(by_day.values()) if by_day else 0.0) * risk_pct, 2),
        drawdown_pct=round(dd * risk_pct, 2),
        to_target_pct=round(max(0.0, CHALLENGE["target_pct"] - total * risk_pct), 2),
    )


def today_row(h, day=None):
    day = day or platform_today()
    rows = [t for t in h["trades"] if _day(t.get("closed_at") or t.get("signal")) == day]
    closed = [t for t in rows if t.get("outcome") not in ("open", None)]
    rs = [t["r"] or 0.0 for t in closed]
    return dict(
        date=day,
        setups=sum(1 for t in rows if _day(t.get("signal")) == day),
        filled=sum(1 for t in rows if t.get("filled")),
        wins=len([x for x in rs if x > 0]),
        losses=len([x for x in rs if x < 0]),
        r=round(sum(rs), 3),
    )


def open_trade(h):
    for t in reversed(h["trades"]):
        if t.get("outcome") == "open":
            return t
    return None


# ---------------------------------------------------------------- outputs
def write_outputs(h, risk_pct=1.5, account=10000.0, symbol="XAU/USD", daily_loss_pct=5.0):
    s = summarize(h, risk_pct, daily_loss_pct, account)
    payload = dict(
        generated=_iso(datetime.now(timezone.utc).timestamp()),
        symbol=symbol,
        note="Records what the bot signalled. Not the user's account, not a broker record.",
        challenge=dict(
            name="FundingPips 2-step standard",
            target_pct=CHALLENGE["target_pct"],
            max_loss_pct=CHALLENGE["max_loss_pct"],
            daily_loss_pct=daily_loss_pct,
            profit_pct=s["profit_pct"],
            to_target_pct=s["to_target_pct"],
            worst_day_pct=s["worst_day_pct"],
            drawdown_pct=s["drawdown_pct"],
        ),
        summary=s,
        today=today_row(h),
        open=open_trade(h),
        trades=list(reversed(h["trades"][-40:])),
    )
    with open(JSON_F, "w") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    with open(MD_F, "w") as f:
        f.write(_markdown(payload))
    return payload


def _markdown(p):
    s, c = p["summary"], p["challenge"]
    L = []
    L.append("# Sweep bot results\n")
    L.append("What the bot signalled, at %s%% risk. Not the user's account.\n" % s["risk_pct"])
    L.append("Updated %s\n" % p["generated"])
    L.append("| | |")
    L.append("|---|---|")
    L.append("| Setups | %d (%d announced) |" % (s["setups"], s["announced"]))
    L.append("| Filled | %d |" % s["filled"])
    L.append("| Closed | %d (wins %d / losses %d, %.1f%%) |" % (s["closed"], s["wins"], s["losses"], s["win_rate"]))
    L.append("| Expired unfilled | %d |" % s["expired"])
    L.append("| Running total | %+.2fR (%+.2f%%) |" % (s["r_total"], s["profit_pct"]))
    L.append("| Average | %+.3fR |" % s["r_avg"])
    L.append("| Best day / worst day | %+.2fR / %+.2fR |" % (s["best_day"], s["worst_day"]))
    L.append("| Max drawdown | %.2fR (%.2f%%) |" % (s["max_dd"], s["drawdown_pct"]))
    L.append("| Days recorded | %d |" % s["days"])
    L.append("")
    L.append("## Prop challenge\n")
    L.append("| | |")
    L.append("|---|---|")
    L.append("| Profit towards %s%% target | %+.2f%% (%s%% to go) |" % (c["target_pct"], c["profit_pct"], c["to_target_pct"]))
    L.append("| Worst day against %s%% daily limit | %+.2f%% |" % (c["daily_loss_pct"], c["worst_day_pct"]))
    L.append("| Current drawdown against %s%% max | %.2f%% |" % (c["max_loss_pct"], c["drawdown_pct"]))
    L.append("")
    t = p.get("open")
    if t:
        L.append("## Open trade\n")
        L.append("%s %s, entry %.2f, stop %.2f, TP %.2f / %.2f / %.2f, filled %s, %d bars held\n"
                 % (t["symbol"], t["side"].upper(), t["entry"], t["stop"], t["tp"][0], t["tp"][1], t["tp"][2],
                    t.get("filled_at") or "no", t.get("bars") or 0))
    L.append("## Recent trades\n")
    L.append("| signal (UTC) | side | entry | stop | filled | outcome | R | closed (UTC) |")
    L.append("|---|---|---|---|---|---|---|---|")
    for t in p["trades"][:30]:
        L.append("| %s | %s | %.2f | %.2f | %s | %s | %s | %s |" % (
            t.get("signal"), t["side"], t["entry"], t["stop"],
            "yes" if t.get("filled") else "no", t.get("outcome"),
            "" if t.get("r") is None else "%+.2f" % t["r"], t.get("closed_at") or ""))
    L.append("")
    return "\n".join(L)


# ---------------------------------------------------------------- daily message
def _cairo_offset(now):
    """Cairo runs on UTC+2, or UTC+3 while Egypt's daylight saving is on (late April to late October)."""
    return 3 if 5 <= now.month <= 9 else 2


def _summary_utc_hour(now):
    """09:00 in Cairo, expressed in UTC: 07:00 in winter, 06:00 in summer.

    Morning, not midnight: Fady reads it before the London open, not half asleep.
    """
    return (9 - _cairo_offset(now)) % 24


def daily_text(h, risk_pct=1.5, daily_loss_pct=5.0, symbol="XAU/USD", day=None):
    now = datetime.now(timezone.utc)
    day = day or platform_today(now)
    row = today_row(h, day)
    s = summarize(h, risk_pct, daily_loss_pct)
    d, m = day[8:10], day[5:7]
    L = ["ملخص يوم %s/%s - %s" % (d, m, symbol)]
    L.append("فرص: %d | تنفيذ: %d | اتلغت: %d" % (row["setups"], row["filled"],
                                                  max(0, row["setups"] - row["filled"])))
    L.append("كسبانة: %d | خسرانة: %d" % (row["wins"], row["losses"]))
    L.append("نتيجة اليوم: %+.2fR (%+.2f%%)" % (row["r"], row["r"] * risk_pct))
    if s["r_total"] < 0:
        L.append("الإجمالي من البداية: %+.2fR (%+.2f%%) - البوت خسران لحد دلوقتي"
                 % (s["r_total"], s["profit_pct"]))
    else:
        L.append("الإجمالي من البداية: %+.2fR (%+.2f%%) من %d صفقة"
                 % (s["r_total"], s["profit_pct"], s["closed"]))
    L.append("التحدي: %+.2f%% من %.0f%% | أسوأ يوم: %+.2f%% من -%.0f%% | تراجع حالي: %.2f%% من -%.0f%%"
             % (s["profit_pct"], CHALLENGE["target_pct"], s["worst_day_pct"], daily_loss_pct,
                s["drawdown_pct"], CHALLENGE["max_loss_pct"]))
    L.append("(أرقام إشارات البوت، مش حسابك)")
    return "\n".join(L)


def maybe_daily_summary(h, send, risk_pct=1.5, account=10000.0, symbol="XAU/USD", daily_loss_pct=5.0):
    """Send the day's summary once, at 09:00 Cairo, covering the day that just closed."""
    now = datetime.now(timezone.utc)
    send_h = _summary_utc_hour(now)
    # a morning window only: 09:00-15:00 Cairo. If every run in it failed, the day
    # is picked up by the next morning's summary instead of landing at a random hour.
    if not (send_h <= now.hour < send_h + 6):
        return False
    # the bot day that ended at 21:00 UTC yesterday
    day = (now + timedelta(hours=PLATFORM_TZ_HOURS) - timedelta(days=1)).strftime("%Y-%m-%d")
    if h.get("last_summary_day") == day:
        return False
    txt = daily_text(h, risk_pct, daily_loss_pct, symbol, day)
    if send(txt):
        h["last_summary_day"] = day
        return True
    return False
