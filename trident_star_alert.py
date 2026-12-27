"""
TRIDENT 3-Star Alert  ->  Telegram
===================================
Python copy of the TRIDENT V3.50 "star group" rule, for NIFTY and SENSEX (index),
on the 5m, 15m, 1h, 4h, 1D, 1W and 1M charts.

Star group (same kind = all swing highs OR all swing lows):
  * anchor  = an UNTAKEN chart swing whose price is EXACTLY a higher-timeframe swing price
              5m/15m chart: 1h / 4h / 1D | 1h: 4h / 1D | 4h: 1D | 1D: 1W | 1W: 1M | 1M: 3M
  * group   = anchor + the next 2 untaken chart swings after it on the same side  ->  3 stars
  * a swing is "taken" when price trades through it (high >= swing high / low <= swing low)
  * if star 2 or 3 is taken the group re-forms with the next untaken swings; anchor taken -> group ends
  * HTF swings count only after their HTF candle has closed (same as TRIDENT on history)

Swings follow TRIDENT defaults: Swing Left/Right Candles = 1 (strict), max 100 active swings per side,
HTF pivot history = last 20 pivots per timeframe, exact price match (tolerance 0).

Alerts (each sent once, only if it formed today and is still live):
  * 2 stars  = anchor + 1 untaken swing after it  -> heads-up, the next swing on that side completes the group
  * 3 stars  = complete group
Data: Dhan Data API (dhan_data.py); Yahoo Finance as backup when Dhan is not available.
"""

import json
import os
import sys
from datetime import datetime, time as dtime, timedelta

import pandas as pd
import requests

try:
    import options_alert        # options con box table (ATM +-2 CE / PE), sent on a break
except ImportError:
    options_alert = None

try:
    import preopen_card
except Exception as _e:
    preopen_card = None
    print(f"pre-open card module not loaded: {_e}")
try:
    import eob_alert            # 1h EOB alerts (normal / dark / sweep colours)
except ImportError:
    eob_alert = None

try:
    import conbox_alert         # 5m con box formed / break + trend alerts
except ImportError:
    conbox_alert = None

try:
    import dhan_data            # Dhan Data API (used when the DHAN_* secrets are set)
except ImportError:             # other bots (Global stars / laptop) don't have this file
    dhan_data = None

# ───────────────────────── SETTINGS ─────────────────────────
SYMBOLS = {"NIFTY": "^NSEI", "SENSEX": "^BSESN"}
# chart timeframes to watch (comma list in env CHART_TFS, e.g. "5m,15m")
CHART_TFS = [t.strip() for t in os.getenv("CHART_TFS", "").split(",") if t.strip()]   # "" = star alerts OFF
SKIP_15M = os.getenv("SKIP_15M", "1") == "1"   # TRIDENT default: ON (only 1h / 4h / 1D start a group)
PIVOT_LEN = 1                                  # TRIDENT "Swing Left/Right Candles"
PIV_CAP = 20                                   # TRIDENT swingTFLookback
SWING_CAP = 100                                # TRIDENT max active swing highs / lows
ALERT_2STAR = os.getenv("ALERT_2STAR", "0") == "1"   # heads-up when anchor + 1 swing exist (3rd star pending)

TG_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TG_CHAT = os.getenv("TELEGRAM_CHAT_ID", "")
STATE_FILE = os.getenv("STATE_FILE", "state/sent_stars.json")

IST = "Asia/Kolkata"
SESSION_OPEN = dtime(9, 15)
SESSION_CLOSE = dtime(15, 30)
TF_MIN = {"5m": 5, "15m": 15, "1h": 60, "4h": 240, "1D": 1440, "1W": 10080, "1M": 43200, "3M": 129600}


# ───────────────────────── DATA ─────────────────────────
def now_ist():
    return pd.Timestamp.now(tz=IST)


def fetch(ticker):
    """5m candles (last ~59 days) + daily candles (full history), IST, rounded to 2 decimals."""
    import yfinance as yf      # only used by the laptop 1m script
    t = yf.Ticker(ticker)
    m5 = t.history(interval="5m", period="59d", auto_adjust=False)
    d1 = t.history(interval="1d", period="max", auto_adjust=False)
    if m5.empty:
        raise RuntimeError(f"no 5m data for {ticker}")
    m5 = m5.tz_convert(IST)[["Open", "High", "Low", "Close"]].dropna().round(2)
    m5 = m5[(m5.index.time >= SESSION_OPEN) & (m5.index.time < SESSION_CLOSE)]
    d1 = d1[["High", "Low"]].dropna().round(2)
    d1.index = pd.to_datetime(d1.index.date)
    return m5, d1


def fetch_hourly(ticker):
    """1h candles, ~2 years (for the 1h / 4h charts)."""
    import yfinance as yf
    h = yf.Ticker(ticker).history(interval="60m", period="729d", auto_adjust=False)
    if h.empty:
        raise RuntimeError(f"no 1h data for {ticker}")
    h = h.tz_convert(IST)[["Open", "High", "Low", "Close"]].dropna().round(2)
    return h[(h.index.time >= SESSION_OPEN) & (h.index.time < SESSION_CLOSE)]


def session_close_of(ts):
    return pd.Timestamp.combine(ts.date(), SESSION_CLOSE).tz_localize(IST)


def build_bars(m5, tf, now):
    """Rebuild a timeframe from 5m candles, TradingView NSE alignment, closed candles only.
    Returns DataFrame: start, end, high, low."""
    df = m5.copy()
    if tf == "5m":
        key = df.index
    elif tf == "15m":
        key = df.index.floor("15min")
    elif tf == "1h":   # 09:15, 10:15, ... 15:15
        key = (df.index - pd.Timedelta(minutes=15)).floor("60min") + pd.Timedelta(minutes=15)
    elif tf == "4h":   # 09:15-13:15, 13:15-15:30
        day = df.index.normalize()
        second = df.index.time >= dtime(13, 15)
        key = day + pd.to_timedelta(["13h15min" if s else "9h15min" for s in second])
    elif tf == "1D":
        key = df.index.normalize() + pd.Timedelta(hours=9, minutes=15)
    else:
        raise ValueError(tf)
    g = df.groupby(key).agg(high=("High", "max"), low=("Low", "min"))
    g.index.name = "start"
    g = g.reset_index()
    g["end"] = [min(s + pd.Timedelta(minutes=TF_MIN[tf]), session_close_of(s)) for s in g["start"]]
    g = g[g["end"] <= now]                       # closed candles only
    return g[["start", "end", "high", "low"]].reset_index(drop=True)


def build_daily(d1, now):
    g = pd.DataFrame({"start": [pd.Timestamp(d).tz_localize(IST) + pd.Timedelta(hours=9, minutes=15) for d in d1.index],
                      "high": d1["High"].values, "low": d1["Low"].values})
    g["end"] = [session_close_of(s) for s in g["start"]]
    g = g[g["end"] <= now]                       # today's daily candle only after 15:30
    return g[["start", "end", "high", "low"]].reset_index(drop=True)


# ───────────────────────── TRIDENT LOGIC ─────────────────────────
def build_period(d1, tf, now):
    """1D / 1W / 1M / 3M candles from daily data (TradingView NSE: week = Mon-Fri, calendar month / quarter).
    A candle counts once its period is over (end = last day of the period, 15:30 IST)."""
    d = d1.copy()
    dates = pd.DatetimeIndex(d.index)
    if tf == "1D":
        key = dates
    elif tf == "1W":
        key = dates - pd.to_timedelta(dates.weekday, unit="D")
    elif tf == "1M":
        key = dates.to_period("M").to_timestamp()
    elif tf == "3M":
        key = dates.to_period("Q").to_timestamp()
    else:
        raise ValueError(tf)
    g = d.groupby(key).agg(high=("High", "max"), low=("Low", "min"))
    starts = pd.DatetimeIndex(g.index)
    if tf == "1D":
        ends = starts
    elif tf == "1W":
        ends = starts + pd.Timedelta(days=4)
    elif tf == "1M":
        ends = starts + pd.offsets.MonthEnd(0)
    else:
        ends = starts + pd.offsets.QuarterEnd(0)
    out = pd.DataFrame({
        "start": (starts + pd.Timedelta(hours=9, minutes=15)).tz_localize(IST),
        "end": (ends + pd.Timedelta(hours=15, minutes=30)).tz_localize(IST),
        "high": g["high"].values, "low": g["low"].values})
    out = out[out["end"] <= now]
    return out.reset_index(drop=True)


def htf_pivot_events(bars, tf):
    """TRIDENT f_pivotHTF: bar j-1 is a pivot high if high[j-1] > high[j-2] and > high[j];
    known when bar j closes. Returns list of (known_time, tf, is_high, price)."""
    ev = []
    h, l, e = bars["high"].values, bars["low"].values, list(bars["end"])
    for j in range(2, len(bars)):
        if h[j - 1] > h[j - 2] and h[j - 1] > h[j]:
            ev.append((pd.Timestamp(e[j]), tf, True, float(h[j - 1])))
        if l[j - 1] < l[j - 2] and l[j - 1] < l[j]:
            ev.append((pd.Timestamp(e[j]), tf, False, float(l[j - 1])))
    ev.sort(key=lambda x: x[0])
    return ev


def push_piv(arr, v):
    """TRIDENT f_pushPiv: skip if same as last, keep last PIV_CAP."""
    if not arr or arr[-1] != v:
        arr.append(v)
        if len(arr) > PIV_CAP:
            arr.pop(0)


def anchor_tfs(chart_tf):
    """Which higher-timeframe swings can start a group (TRIDENT V3.50):
    below 1D -> 1h / 4h / 1D (15m too if not skipped) | 1D -> 1W | 1W -> 1M | 1M -> 3M"""
    if chart_tf == "1D":
        return ["1W"]
    if chart_tf == "1W":
        return ["1M"]
    if chart_tf == "1M":
        return ["3M"]
    order = (["15m"] if not SKIP_15M else []) + ["1h", "4h", "1D"]
    return [t for t in order if TF_MIN[t] > TF_MIN[chart_tf]]


def simulate(chart, events, chart_tf):
    """Walk the chart candles like TRIDENT does bar by bar.
    Returns (live groups at the last candle, {group key: (formed time, side, swings)} for every group ever formed)."""
    a_tfs = anchor_tfs(chart_tf)
    piv = {(tf, side): [] for tf in a_tfs for side in (True, False)}
    ev_i = 0
    swings = []          # dicts: lvl, hi, t, anc, anc_tf  (in push order)
    formed = {}          # group key -> candle end time when first complete
    groups = []
    H, L, S, E = chart["high"].values, chart["low"].values, list(chart["start"]), list(chart["end"])

    for k in range(len(chart)):
        bar_end = pd.Timestamp(E[k])
        # 1) HTF pivots known by this candle's close
        while ev_i < len(events) and events[ev_i][0] <= bar_end:
            _, tf, side, price = events[ev_i]
            if (tf, side) in piv:
                push_piv(piv[(tf, side)], price)
            ev_i += 1
        # 2) mitigation (before new swings)
        swings = [s for s in swings if not ((s["hi"] and H[k] >= s["lvl"]) or (not s["hi"] and L[k] <= s["lvl"]))]
        # 3) new swing at k-1 (strict, PIVOT_LEN each side)
        p = k - PIVOT_LEN
        if p - PIVOT_LEN >= 0:
            if all(H[p - j] < H[p] and H[p + j] < H[p] for j in range(1, PIVOT_LEN + 1)):
                swings.append({"lvl": float(H[p]), "hi": True, "t": pd.Timestamp(S[p]), "anc": False, "anc_tf": None})
                if sum(s["hi"] for s in swings) > SWING_CAP:
                    swings.pop(next(i for i, s in enumerate(swings) if s["hi"]))
            if all(L[p - j] > L[p] and L[p + j] > L[p] for j in range(1, PIVOT_LEN + 1)):
                swings.append({"lvl": float(L[p]), "hi": False, "t": pd.Timestamp(S[p]), "anc": False, "anc_tf": None})
                if sum(not s["hi"] for s in swings) > SWING_CAP:
                    swings.pop(next(i for i, s in enumerate(swings) if not s["hi"]))
        # 4) anchors (sticky) + groups
        for s in swings:
            if not s["anc"]:
                for tf in a_tfs:
                    if s["lvl"] in piv[(tf, s["hi"])]:
                        s["anc"], s["anc_tf"] = True, tf
                        break
        groups = []
        for side in (True, False):
            side_sw = [s for s in swings if s["hi"] == side]
            for a in range(len(side_sw)):
                if not side_sw[a]["anc"]:
                    continue
                # 3 stars = anchor + next 2 untaken swings; 2 stars = anchor + only 1 untaken swing so far
                n_after = len(side_sw) - 1 - a
                if n_after >= 2:
                    g = side_sw[a:a + 3]
                elif n_after == 1 and ALERT_2STAR:
                    g = side_sw[a:a + 2]
                else:
                    continue
                key = f"{len(g)}S|" + ("H" if side else "L") + "|" + "|".join(x["t"].isoformat() for x in g)
                if key not in formed:
                    # snapshot, so a group that breaks before the next check can still be reported
                    formed[key] = (bar_end, side, [dict(x) for x in g])
                groups.append((key, side, g))
    return groups, formed


# ───────────────────────── STATE + TELEGRAM ─────────────────────────
def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state):
    cutoff = (now_ist() - pd.Timedelta(days=10)).isoformat()
    msgs = {k: v for k, v in state.get("_msgs", {}).items() if v[1] >= cutoff}
    keep = {k: v for k, v in state.items() if k.startswith("_")}      # boards, EOB tables, option status, offsets
    state = {k: v for k, v in state.items() if not k.startswith("_") and v >= cutoff}
    state.update(keep)
    state["_msgs"] = msgs
    state["_last_run"] = now_ist().isoformat()
    os.makedirs(os.path.dirname(STATE_FILE) or ".", exist_ok=True)
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=1)


OPT_TG_TOKEN = os.getenv("OPT_TELEGRAM_BOT_TOKEN", "")
OPT_TG_CHAT = os.getenv("OPT_TELEGRAM_CHAT_ID", "") or TG_CHAT


def _tg_send(token, chat, text, reply_to=None, silent=False):
    if not token or not chat:
        print("[no Telegram secrets] would send:\n" + text)
        return -1
    body = {"chat_id": chat, "text": text, "parse_mode": "HTML"}
    if silent:
        body["disable_notification"] = True
    if reply_to and reply_to > 0:
        body["reply_to_message_id"] = reply_to
        body["allow_sending_without_reply"] = True
    try:
        r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage", json=body, timeout=20)
    except Exception as e:
        print("Telegram error:", str(e).replace(token, "***"))
        return None
    if not r.ok:
        print("Telegram error:", r.status_code, r.text)
        return None
    return r.json()["result"]["message_id"]


def send(text, reply_to=None, silent=False):
    """Send on the main bot. Returns message id (truthy) or None if it failed."""
    return _tg_send(TG_TOKEN, TG_CHAT, text, reply_to, silent)


def send_photo(png, caption="", silent=False):
    """Picture + HTML caption on the main bot (TG_TOKEN / TG_CHAT may be pointed at another bot)."""
    if not TG_TOKEN or not TG_CHAT:
        print("[no Telegram secrets] would send a picture:\n" + caption)
        return -1
    data = {"chat_id": TG_CHAT, "caption": caption, "parse_mode": "HTML"}
    if silent:
        data["disable_notification"] = "true"
    try:
        r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendPhoto", data=data, timeout=30,
                          files={"photo": ("chart.png", png, "image/png")})
    except Exception as e:
        print("Telegram photo error:", str(e).replace(TG_TOKEN, "***"))
        return None
    if not r.ok:
        print("Telegram photo error:", r.status_code, r.text[:200])
        return None
    return r.json()["result"]["message_id"]


def _tg_del(token, chat, mid):
    try:
        r = requests.post(f"https://api.telegram.org/bot{token}/deleteMessage", timeout=20,
                          json={"chat_id": chat, "message_id": mid})
        return r.ok
    except Exception as e:
        print("Telegram delete error:", str(e).replace(token, "***"))
        return False


def del_main(mid):
    """Delete a main-bot message (used to move the board to the bottom)."""
    return bool(TG_TOKEN and mid and mid > 0 and _tg_del(TG_TOKEN, TG_CHAT, mid))


def del_opt(mid):
    """Delete an options-bot message (main bot if it was sent there as fallback)."""
    if OPT_TG_TOKEN and mid and mid > 0 and _tg_del(OPT_TG_TOKEN, OPT_TG_CHAT, mid):
        return True
    return del_main(mid)


def opt_asks(state):
    """Texts typed to the OPTIONS bot (your chat only) since the last run: 'eob', '84000', '84000PE'."""
    if not OPT_TG_TOKEN:
        return []
    try:
        r = requests.get(f"https://api.telegram.org/bot{OPT_TG_TOKEN}/getUpdates", timeout=20,
                         params={"offset": int(state.get("_optupd", 0)) + 1, "timeout": 0})
        res = r.json().get("result", []) if r.ok else []
    except Exception as e:
        print("Telegram getUpdates error:", str(e).replace(OPT_TG_TOKEN, "***"))
        return []
    out = []
    for u in res:
        state["_optupd"] = max(int(state.get("_optupd", 0)), int(u["update_id"]))
        m = u.get("message") or {}
        if str(m.get("chat", {}).get("id")) == str(OPT_TG_CHAT) and m.get("text"):
            out.append(m["text"])
    if out:
        print(f"options bot requests: {out}")
    return out


def send_opt(text, reply_to=None, silent=False):
    """Send option messages on the separate options bot; falls back to the main bot if not set up."""
    if OPT_TG_TOKEN:
        mid = _tg_send(OPT_TG_TOKEN, OPT_TG_CHAT, text, reply_to, silent)
        if mid:
            return mid
        print("Options bot failed, sending on main bot instead")
    return send(text, reply_to, silent)


DELETE_TAKEN = os.getenv("DELETE_TAKEN", "1") == "1"   # delete an alert once its star group is taken


def remember_msg(state, skey, mid, text):
    if DELETE_TAKEN and isinstance(mid, int) and not isinstance(mid, bool) and mid > 0:
        state.setdefault("_msgs", {})[skey] = [mid, now_ist().isoformat(), text.split("\n")[0]]


def _tg_edit(token, chat, mid, text):
    try:
        r = requests.post(f"https://api.telegram.org/bot{token}/editMessageText", timeout=20, json={
            "chat_id": chat, "message_id": mid, "parse_mode": "HTML", "text": text})
        return r.ok or "not modified" in r.text
    except Exception as e:
        print("Telegram edit error:", str(e).replace(token, "***"))
        return False


def edit_msg(mid, text):
    """Replace the text of a message the bot sent earlier."""
    if not TG_TOKEN or not TG_CHAT or not mid or mid <= 0:
        print(f"[no Telegram secrets] would edit message {mid}:\n{text}")
        return True
    return _tg_edit(TG_TOKEN, TG_CHAT, mid, text)


def edit_opt(mid, text):
    """Edit an option message: options bot first, main bot if it was sent there (fallback)."""
    if OPT_TG_TOKEN and mid and mid > 0 and _tg_edit(OPT_TG_TOKEN, OPT_TG_CHAT, mid, text):
        return True
    return edit_msg(mid, text)


def delete_msg(mid, head):
    """Delete a bot message. Telegram only allows deleting within 48 h; older ones are edited to say TAKEN."""
    if not TG_TOKEN or not TG_CHAT or mid <= 0:
        print(f"[no Telegram secrets] would delete message {mid}")
        return True
    api = f"https://api.telegram.org/bot{TG_TOKEN}"
    try:
        r = requests.post(f"{api}/deleteMessage", json={"chat_id": TG_CHAT, "message_id": mid}, timeout=20)
        if r.ok:
            return True
        r = requests.post(f"{api}/editMessageText", timeout=20, json={
            "chat_id": TG_CHAT, "message_id": mid, "parse_mode": "HTML", "text": f"❌ TAKEN — <s>{head}</s>"})
        return r.ok or "not found" in r.text or "not modified" in r.text
    except Exception as e:
        print("Telegram delete error:", e)
        return False   # try again next check


def delete_taken(state, prefix, live_keys):
    """Delete sent alerts (for this symbol + timeframe) whose star group is no longer live."""
    if not DELETE_TAKEN:
        return 0
    msgs, n = state.get("_msgs", {}), 0
    for skey, (mid, _, head) in list(msgs.items()):
        if skey.startswith(prefix) and skey[len(prefix):] not in live_keys:
            if delete_msg(mid, head):
                msgs.pop(skey)
                n += 1
    return n


def fmt_t(ts):
    return ts.strftime("%d %b %H:%M")


def message(name, tf, side, g, formed_at, last_price, live=True):
    """Neat star alert:
    🔴 NIFTY 5m · 3 STARS ★★★
    On swing HIGHS (resistance)
    1st ★  24612.30 · 23 Nov 10:05 · on 1h swing
    2nd ★  24605.10 · 23 Nov 10:40 · 0.03% from 1st
    3rd ★  24598.55 · 23 Nov 11:15 · 0.03% from 2nd"""
    ft = (lambda t: t.strftime("%d %b %Y")) if tf in ("1D", "1W", "1M") else fmt_t
    n = len(g)
    lines = [f"{'🔴' if side else '🟢'} <b>{name} {tf} · {n} STARS {'★' * n}</b>",
             "On swing HIGHS (resistance)" if side else "On swing LOWS (support)",
             f"1st ★  {g[0]['lvl']:.2f} · {ft(g[0]['t'])} · on {g[0]['anc_tf']} swing"]
    names = ["1st", "2nd", "3rd"]
    for i, x in enumerate(g[1:], start=1):
        prev = g[i - 1]["lvl"]
        pct = abs(x["lvl"] - prev) / prev * 100          # gap from the previous star
        lines.append(f"{names[i]} ★  {x['lvl']:.2f} · {ft(x['t'])} · {pct:.2f}% from {names[i - 1]}")
    return "\n".join(lines)


# ───────────────────────── MAIN ─────────────────────────
def main():
    now = now_ist()
    if conbox_alert:
        conbox_alert.SEND_PHOTO = send_photo           # HL / LH chain + trend change as a chart picture
        conbox_alert.DELETE_MSG = del_main             # previous 30-min / 1h swing chart is deleted
    force = os.getenv("FORCE", "0") == "1"
    if preopen_card and now.weekday() < 5 and dtime(9, 5) <= now.time() < dtime(9, 15):
        # 09:10 run: pre-open cards only (open price is fixed at 09:08), then exit
        state = load_state()
        if preopen_card.due(state, now) and dhan_data and dhan_data.enabled():
            try:
                if options_alert:
                    options_alert.load_contracts(now)
            except Exception as e:
                print(f"contract list error {e}")
            name = conbox_alert.order_names(now)[0] if conbox_alert else "NIFTY"
            try:
                preopen_card.run(name, state, now, send, dhan_data, conbox_alert, eob_alert)
            except Exception as e:
                print(f"pre-open card error {e}")
            save_state(state)
        if not force:
            print("pre-open run done, exit")
            return 0
    if not force and (now.weekday() >= 5 or not (dtime(9, 15) <= now.time() <= dtime(15, 40))):
        print("outside market hours, exit")
        return 0
    state = load_state()
    today = now.date()
    sent_any = 0
    data_errors = []
    dhan_m5 = {}                # index 5m candles from Dhan (for the options table)
    active = None
    if os.getenv("ONE_INDEX", "1") == "1" and conbox_alert:
        # only the index with the nearest option expiry (expiry day -> that index); all features, both bots
        try:
            if options_alert:
                options_alert.load_contracts(now)
        except Exception as e:
            print(f"contract list error {e} (using the weekday rule)")
        active = conbox_alert.order_names(now)[0]
        print(f"active index (nearest expiry): {active}")
    for name, ticker in SYMBOLS.items():
        if active and name != active:
            continue
        want_h1 = any(t in ("1h", "4h") for t in CHART_TFS) or bool(eob_alert and eob_alert.EOB_ON)
        src = "Dhan"
        try:
            if not (dhan_data and dhan_data.enabled()):
                raise RuntimeError("Dhan secrets DHAN_CLIENT_ID / DHAN_PIN / DHAN_TOTP_SECRET not set")
            m5, d1, h1 = dhan_data.fetch(name, now, want_h1)
        except Exception as e:
            # Dhan not available (no subscription, login problem, ...) -> Yahoo Finance backup
            print(f"{name}: Dhan data error {e} -> using Yahoo")
            data_errors.append(f"{name}: {str(e)[:150]}")
            try:
                src = "Yahoo"
                m5, d1 = fetch(ticker)
                h1 = fetch_hourly(ticker) if want_h1 else None
            except Exception as e2:
                print(f"{name}: Yahoo data error {e2}")
                data_errors[-1] += f" | Yahoo also failed: {str(e2)[:100]}"
                continue
        print(f"{name}: data from {src}, last 5m candle {m5.index[-1]:%d %b %H:%M}")
        if src == "Dhan":
            dhan_m5[name] = m5
            if preopen_card and preopen_card.due(state, now) == "late":
                # backup: the 09:10 run missed the cards -> send them now with the 09:15 open
                try:
                    sent_any += preopen_card.run(name, state, now, send, dhan_data, conbox_alert, eob_alert,
                                                 data=(m5, d1, h1))
                except Exception as e:
                    print(f"pre-open card error {e}")
        if conbox_alert:
            try:
                sent_any += conbox_alert.run(name, m5, state, now, send, edit_msg)
            except Exception as e:
                print(f"{name}: con box error {e}")
        if eob_alert:
            try:
                sent_any += eob_alert.run(name, h1, state, now, send, edit_msg, remember_msg, delete_taken)
            except Exception as e:
                print(f"{name}: EOB error {e}")
        intraday_htf = {"15m": build_bars(m5, "15m", now), "1h": build_bars(m5, "1h", now),
                        "4h": build_bars(m5, "4h", now), "1D": build_daily(d1, now)}
        for tf in CHART_TFS:
            # each chart timeframe uses one data source for chart + HTF swings, so prices match exactly
            if tf in ("5m", "15m"):
                chart, htf = build_bars(m5, tf, now), intraday_htf
            elif tf in ("1h", "4h"):
                if h1 is None:
                    continue
                chart = build_bars(h1, tf, now)
                htf = {"4h": build_bars(h1, "4h", now), "1D": build_bars(h1, "1D", now)}
            elif tf in ("1D", "1W", "1M"):
                chart = build_period(d1, tf, now)
                htf = {"1W": build_period(d1, "1W", now), "1M": build_period(d1, "1M", now),
                       "3M": build_period(d1, "3M", now)}
            else:
                print(f"unknown timeframe {tf}")
                continue
            if len(chart) < 5:
                continue
            events = []
            for atf in anchor_tfs(tf):
                events += htf_pivot_events(htf[atf], atf)
            events.sort(key=lambda x: x[0])
            groups, formed = simulate(chart, events, tf)
            last_price = float(m5["Close"].iloc[-1])
            live_keys = {key for key, _, _ in groups}
            for key, (f_at, side, g) in sorted(formed.items(), key=lambda kv: kv[1][0]):
                skey = f"{name}|{tf}|{key}"
                # 5m-4h: formed today | 1D/1W/1M: formed in the last 4 days (a month can end on a weekend)
                recent = f_at.date() == now.date() if tf not in ("1D", "1W", "1M") else (now - f_at) <= pd.Timedelta(days=4)
                if skey in state or not recent:
                    continue
                if key in live_keys:
                    txt = message(name, tf, side, g, f_at, last_price)
                    mid = send(txt)
                    if mid:
                        state[skey] = now.isoformat()
                        remember_msg(state, skey, mid, txt)
                        sent_any += 1
                else:
                    state[skey] = now.isoformat()
                    # broke before any check saw it -> no message (only live groups are alerted)
            gone = delete_taken(state, f"{name}|{tf}|", live_keys)
            if gone:
                print(f"{name} {tf}: deleted {gone} alert(s) whose group was taken")
            print(f"{name} {tf}: {len(chart)} candles, {sum(len(g) == 3 for _, _, g in groups)} 3-star, {sum(len(g) == 2 for _, _, g in groups)} 2-star live")
    main_sent = sent_any                       # main-bot alerts this run -> move the index board to the bottom
    if options_alert and dhan_m5 and dhan_data and dhan_data.enabled():
        try:
            sent_any += options_alert.run(dhan_m5, state, now, send_opt, dhan_data.fetch_option, edit_opt,
                                          opt_asks(state), delete=del_opt)
        except Exception as e:
            print(f"options error {e}")
    if conbox_alert:
        try:
            sent_any += conbox_alert.send_status(state, now, send, edit_msg, delete=del_main, moved=main_sent > 0)
        except Exception as e:
            print(f"con box status error {e}")
    if data_errors:
        # tell you on Telegram, at most once an hour, so a Dhan problem never goes unnoticed
        last = state.get("_dhan_warn", "")
        if not last or now - pd.Timestamp(last) > pd.Timedelta(hours=1):
            send("⚠️ <b>Dhan data not working</b>\nUsing Yahoo for now (alerts may be a few minutes late)\nReason: " + " | ".join(data_errors))
            state["_dhan_warn"] = now.isoformat()
    save_state(state)
    print(f"sent {sent_any} alert(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
