#!/usr/bin/env python3
"""sweep-alerts: posts the tested gold sweep+FVG setups to Telegram.

ANALYSIS ONLY. No broker, no account, no order placement anywhere in this file.

Runs next to the existing gold-monitor job. It is off unless SWEEP_ALERTS_ENABLED
is "1"/"true", and it keeps its own state in reports/sweep_state.json, so it never
writes state.json or the existing reports.

Settings (repository variables, or plain env for a local run):
  SWEEP_ALERTS_ENABLED   "true" to turn the job on            (default off)
  SWEEP_RISK_PCT         risk per trade in percent            (default 1.5)
  SWEEP_ACCOUNT          account size in dollars              (default 10000)
  SWEEP_MAX_DAILY_STOPS  stop issuing setups after N stop-outs (default 2, 0 = off)
  SWEEP_DAILY_LOSS_PCT   the prop firm's daily loss limit %    (default 5.0)
  SWEEP_SYMBOL           Twelve Data symbol                   (default XAU/USD)
"""
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta

import gold_sweep_fvg as S
import sweep_results as R

# ---------------------------------------------------------------- settings
def _env(name, default, cast=float):
    """GitHub passes an empty string for an unset repository variable; treat that as unset."""
    raw = str(os.environ.get(name, "") or "").strip()
    if not raw:
        return default
    try:
        return cast(raw)
    except ValueError:
        return default


ENABLED = str(os.environ.get("SWEEP_ALERTS_ENABLED", "") or "").strip().lower() in ("1", "true", "yes")
RISK_PCT = _env("SWEEP_RISK_PCT", 1.5, float)
ACCOUNT = _env("SWEEP_ACCOUNT", 10000.0, float)
MAX_DAILY_STOPS = _env("SWEEP_MAX_DAILY_STOPS", 2, int)
DAILY_LOSS_PCT = _env("SWEEP_DAILY_LOSS_PCT", 5.0, float)
SYMBOL = os.environ.get("SWEEP_SYMBOL", "XAU/USD")

STATE_F = "reports/sweep_state.json"
TD_KEY = os.environ.get("TWELVE_DATA_API_KEY", "")
TOK = os.environ.get("TELEGRAM_BOT_TOKEN", "")
CHAT = os.environ.get("TELEGRAM_CHAT_ID", "")
CFG = dict(risk_pct=RISK_PCT, daily_pct=DAILY_LOSS_PCT)


def log(*a):
    print(*a, flush=True)


def send(text):
    if not (TOK and CHAT):
        log("telegram not configured")
        return False
    data = urllib.parse.urlencode({"chat_id": CHAT, "text": text, "disable_web_page_preview": "true"}).encode()
    try:
        urllib.request.urlopen("https://api.telegram.org/bot%s/sendMessage" % TOK, data, timeout=20)
        return True
    except Exception as e:
        log("telegram failed:", e)
        return False


# ---------------------------------------------------------------- data
def td_series(interval, n):
    """One Twelve Data request (one credit) -> bars oldest-first."""
    q = urllib.parse.urlencode(dict(symbol=SYMBOL, interval=interval, outputsize=n,
                                    apikey=TD_KEY, timezone="UTC", order="ASC"))
    with urllib.request.urlopen("https://api.twelvedata.com/time_series?" + q, timeout=30) as r:
        d = json.loads(r.read().decode())
    if "values" not in d:
        raise RuntimeError(str(d)[:200])
    out = []
    for v in d["values"]:
        t = int(datetime.fromisoformat(v["datetime"]).replace(tzinfo=timezone.utc).timestamp())
        out.append(dict(t=t, o=float(v["open"]), h=float(v["high"]), l=float(v["low"]), c=float(v["close"])))
    out.sort(key=lambda b: b["t"])
    return out


def resample_1h(bars5):
    """1h bars from 5m bars; the last (partial) hour is dropped by the caller."""
    out, cur, key = [], None, None
    for b in bars5:
        k = b["t"] // 3600
        if k != key:
            if cur:
                out.append(cur)
            cur = dict(t=k * 3600, o=b["o"], h=b["h"], l=b["l"], c=b["c"])
            key = k
        else:
            cur["h"] = max(cur["h"], b["h"])
            cur["l"] = min(cur["l"], b["l"])
            cur["c"] = b["c"]
    if cur:
        out.append(cur)
    return out


# ---------------------------------------------------------------- state
def load_state():
    try:
        st = json.load(open(STATE_F))
    except Exception:
        st = {}
    st.setdefault("sent", {})
    st.setdefault("open", None)
    st.setdefault("stops_day", {"date": None, "n": 0})
    return st


def save_state(st):
    os.makedirs("reports", exist_ok=True)
    keys = sorted(st["sent"].items(), key=lambda kv: kv[1])[-200:]
    st["sent"] = dict(keys)
    with open(STATE_F, "w") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------- main
def main():
    if not ENABLED:
        log("sweep alerts disabled (SWEEP_ALERTS_ENABLED is not true)")
        return 0
    if not TD_KEY:
        log("no TWELVE_DATA_API_KEY, nothing to do")
        return 0

    try:
        bars5 = td_series("5min", 1000)
    except Exception as e:
        log("data fetch failed:", e)
        return 0
    if len(bars5) < 400:
        log("not enough bars:", len(bars5))
        return 0

    htf = resample_1h(bars5)[:-1]          # only closed 1h bars
    st = load_state()

    today = (datetime.now(timezone.utc) + timedelta(hours=3)).date().isoformat()  # platform day
    if st["stops_day"].get("date") != today:
        st["stops_day"] = {"date": today, "n": 0}

    # 1) did the open trade hit its stop since the last run?
    op = st.get("open")
    if op:
        for b in bars5:
            if b["t"] <= op.get("t", 0):
                continue
            # stop moves to breakeven once TP1 is touched
            if not op.get("be") and op.get("tp1") is not None:
                t1 = (op["side"] == 1 and b["h"] >= op["tp1"]) or (op["side"] == -1 and b["l"] <= op["tp1"])
                if t1:
                    op["be"] = True
                    op["sl"] = op["entry"]
            hit = (op["side"] == 1 and b["l"] <= op["sl"]) or (op["side"] == -1 and b["h"] >= op["sl"])
            if hit:
                if op.get("be"):
                    # breakeven exit after TP1: not a loss, does not count toward the daily guard
                    log("breakeven exit after TP1")
                    send("خروج على الدخول بعد TP1 - %s (مش خسارة)" % SYMBOL)
                else:
                    st["stops_day"]["n"] += 1
                    log("stop hit, losses today:", st["stops_day"]["n"])
                    send("ستوب - %s\nخسائر اليوم: %d" % (SYMBOL, st["stops_day"]["n"]))
                op = None
                break
        st["open"] = op

    # 2) evaluate the newest closed bar
    try:
        ev = S.evaluate(bars5, htf, CFG, account=ACCOUNT)
    except Exception as e:
        log("evaluate failed:", e)
        return 0
    key = str(ev.get("key"))
    log("event:", ev.get("event"), "key:", key, "is_new:", ev.get("is_new"))

    blocked = MAX_DAILY_STOPS > 0 and st["stops_day"]["n"] >= MAX_DAILY_STOPS

    if ev.get("event") in ("setup_long", "setup_short") and ev.get("is_new") and key not in st["sent"]:
        if blocked:
            log("daily stop limit reached, setup suppressed")
        else:
            txt = S.telegram_text(ev, CFG, ACCOUNT, SYMBOL)
            if txt and send(txt):
                st["sent"][key] = ev["setup"]["t"]
    elif ev.get("event") == "filled" and ("fill:" + key) not in st["sent"]:
        f = ev["filled"]
        st["sent"]["fill:" + key] = f.get("filled_at", ev["key"])
        st["open"] = {"t": f.get("filled_at", ev["key"]), "side": f["side"],
                      "entry": f["entry"], "sl": f["sl"],
                      "tp1": (f.get("tps") or [None])[0], "be": False}
        # only announce a fill whose setup we already announced
        if key in st["sent"]:
            txt = S.telegram_text(ev, CFG, ACCOUNT, SYMBOL)
            if txt:
                send(txt)

    # 3) keep the running record: what the bot signalled, not anyone's account
    try:
        hist = R.load()
        s = ev.get("setup") or ev.get("filled") or ev.get("invalidated")
        if s:
            R.record_setup(hist, s, announced=(str(s.get("t")) in st["sent"]), symbol=SYMBOL)
        R.update(hist, bars5)
        R.write_outputs(hist, RISK_PCT, ACCOUNT, SYMBOL, DAILY_LOSS_PCT)
        if R.maybe_daily_summary(hist, send, RISK_PCT, ACCOUNT, SYMBOL, DAILY_LOSS_PCT):
            log("daily summary sent for", hist.get("last_summary_day"))
        R.save(hist)
    except Exception as e:
        log("results layer failed:", e)

    save_state(st)
    return 0


if __name__ == "__main__":
    sys.exit(main())
