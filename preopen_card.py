"""
Pre-open cards for the active index (main bot), sent once a day on the 09:10 run, kept in the chat.

Card 1 (levels):   Gap · Open · Y-High / Y-Low / Y-Close with distance from the open ·
                   Y-Range vs 10-day average · where the open sits in yesterday's range · ATM / ITM 1
Card 2 (context):  Gap type · Expiry · last 1h con box · last valid 1h EOB   (sent as a reply to card 1)

Open price: Dhan market quote (pre-open price, fixed at 09:08).
If the 09:10 run misses it, the first run after 09:15 (until 09:30) sends the cards with the 09:15 open.
"""

import json
import os
from datetime import time as dtime

import pandas as pd

IST = "Asia/Kolkata"
ON = os.getenv("PREOPEN_CARD", "1") == "1"
STEP = {"NIFTY": 50, "SENSEX": 100}
TICK = {"NIFTY": 0.05, "SENSEX": 0.01}
AVG_DAYS = 10


def _n(v):
    return f"{v:,.2f}"


def _d(v):
    """distance with sign: +178.0 / −26.9"""
    return f"{'+' if v >= 0 else '−'}{abs(v):,.1f}"


def _pos(op, lo, hi):
    """open vs a zone -> 'ABOVE ▲ +20.4' / 'BELOW ▼ −15.0' / 'INSIDE'"""
    if op > hi:
        return f"Open ABOVE ▲ {_d(op - hi)}"
    if op < lo:
        return f"Open BELOW ▼ {_d(op - lo)}"
    return "Open INSIDE"


def _expiry(name, now):
    try:
        f = os.path.join(os.path.dirname(os.getenv("STATE_FILE", "state/sent_stars.json")) or ".", "opt_contracts.json")
        with open(f) as fh:
            exp = pd.Timestamp(json.load(fh)["data"][name]["expiry"]).date()
    except Exception:
        return "—"
    today = pd.Timestamp(now).date()
    if exp == today:
        return f"TODAY ({exp:%a %d %b})"
    days = len(pd.bdate_range(pd.Timestamp(today) + pd.Timedelta(days=1), pd.Timestamp(exp)))
    return f"{exp:%a %d %b} · {days} day{'s' if days != 1 else ''}"


def card1(name, now, op, d1, src):
    y = d1.iloc[-1]
    yh, yl, yc = float(y["High"]), float(y["Low"]), float(y["Close"])
    gap = op - yc
    rng = yh - yl
    prev = d1.iloc[-AVG_DAYS - 1:-1]
    avg = float((prev["High"] - prev["Low"]).mean()) if len(prev) else 0.0
    pct = (op - yl) / rng * 100 if rng else 0.0
    where = "above range" if pct > 100 else "below range" if pct < 0 else \
        "near top" if pct >= 70 else "near bottom" if pct <= 30 else "middle"
    step = STEP.get(name, 50)
    atm = int(round(op / step)) * step
    arrow = "▲" if gap > 0 else "▼" if gap < 0 else "■"
    rows = [
        f"{'Gap':<9}{arrow} {_d(gap)} ({gap / yc * 100:+.2f}%)",
        f"{'Open':<9}{_n(op)}",
        f"{'Y-High':<9}{_n(yh):<12}{_d(op - yh)}",
        f"{'Y-Low':<9}{_n(yl):<12}{_d(op - yl)}",
        f"{'Y-Close':<9}{_n(yc):<12}{_d(op - yc)}",
        f"{'Y-Range':<9}{rng:,.1f} · {rng / avg * 100:.0f}% of {AVG_DAYS}-day avg" if avg else f"{'Y-Range':<9}{rng:,.1f}",
        f"{'Open at':<9}{pct:.0f}% of Y-range ({where})",
        f"ATM {atm} · ITM CE {atm - step} · PE {atm + step}",
    ]
    head = f"📋 <b>{name} PRE-OPEN · {now:%a %d %b} {src}</b>"
    return head + "\n<pre>" + "\n".join(rows) + "</pre>", (yh, yl, gap)


def card2(name, now, op, m5, h1, yh, yl, gap, conbox_alert, eob_alert):
    if op > yh:
        typ = "Gap up · above Y-High"
    elif op < yl:
        typ = "Gap down · below Y-Low"
    elif gap > 0:
        typ = "Gap up · inside Y-range"
    elif gap < 0:
        typ = "Gap down · inside Y-range"
    else:
        typ = "Flat · inside Y-range"
    rows = [f"{'Type':<9}{typ}", f"{'Expiry':<9}{_expiry(name, now)}"]

    # last 1h con box (same 1h box as the main bot, built from the 5m candles)
    st = None
    try:
        if conbox_alert is not None and m5 is not None and len(m5):
            st = conbox_alert.mtf_status(m5, now, TICK.get(name, 0.05))
    except Exception as e:
        print(f"pre-open: 1h box error {e}")
    if st:
        t0 = pd.Timestamp(st["firstT"], unit="ms", tz=IST)
        if st["live"]:
            state = f"running {st['dur']}"
        else:
            state = f"broke {'U' if st['brk'] == 1 else 'D' if st['brk'] == -1 else 'B'} · {st['dur']}"
        rows += [f"{'1h Box':<9}{_n(st['lo'])}–{_n(st['hi'])} ({t0:%d %b %H:%M})",
                 f"{'':<9}{state} · {_pos(op, st['lo'], st['hi'])}"]
    else:
        rows.append(f"{'1h Box':<9}none")

    # last valid 1h EOB
    r = None
    try:
        if eob_alert is not None and h1 is not None and len(h1) >= 3:
            bars = eob_alert._closed_1h(h1, now)
            _, active = eob_alert.replay(bars, TICK.get(name, 0.05))
            if active:
                r = max(active, key=lambda x: x["madeEnd"])
    except Exception as e:
        print(f"pre-open: EOB error {e}")
    if r:
        emo, col = eob_alert.COLOURS[("bear" if r["bear"] else "bull", r["hp"], r["swp"])]
        sw = pd.Timestamp(r["swT"], unit="ms", tz=IST)
        rows += [f"{'1h EOB':<9}{emo} {col} {_n(r['bot'])}–{_n(r['top'])}",
                 f"{'':<9}swing {sw:%d %b %H:%M} · {_pos(op, r['bot'], r['top'])}"]
    else:
        rows.append(f"{'1h EOB':<9}none valid")
    return f"🧭 <b>{name} OPEN CONTEXT · {now:%a %d %b}</b>\n<pre>" + "\n".join(rows) + "</pre>"


def due(state, now):
    """09:05-09:15: pre-open run | 09:15-09:30: backup run if the card was not sent yet."""
    if not ON or now.weekday() >= 5 or state.get("_preopen") == now.strftime("%Y-%m-%d"):
        return None
    t = now.time()
    if dtime(9, 5) <= t < dtime(9, 15):
        return "pre"
    if dtime(9, 15) <= t <= dtime(9, 30):
        return "late"
    return None


def run(name, state, now, send, dhan_data, conbox_alert=None, eob_alert=None, data=None):
    """Sends the two cards once a day. data = (m5, d1, h1) if already fetched."""
    mode = due(state, now)
    if not mode:
        return 0
    m5, d1, h1 = data if data else dhan_data.fetch(name, now, True)
    today = now.date()
    d1 = d1[[x.date() < today for x in d1.index]]
    if len(d1) < 2:
        print("pre-open: no daily candles")
        return 0
    yc = float(d1["Close"].iloc[-1])
    if mode == "pre":
        try:
            ltp, ohlc = dhan_data.quote(name)
        except Exception as e:
            print(f"pre-open: quote error {e} (will try after 09:15)")
            return 0
        op = ltp or ohlc.get("open", 0.0)
        if not op or abs(op - yc) < 1e-6:
            print("pre-open: no pre-open price yet / holiday (will try after 09:15)")
            return 0
        src = "09:10"
    else:
        td = m5[[x.date() == today for x in m5.index]] if m5 is not None else []
        if len(td) == 0:
            print("pre-open: no candle today (holiday?)")
            return 0
        op = float(td["Open"].iloc[0])
        src = "(09:15 open)"
    m5_old = m5[[x.date() < today for x in m5.index]] if m5 is not None else m5
    h1_old = h1[[x.date() < today for x in h1.index]] if h1 is not None else h1
    t1, (yh, yl, gap) = card1(name, now, op, d1, src)
    mid = send(t1)
    if not mid:
        return 0
    state["_preopen"] = now.strftime("%Y-%m-%d")
    t2 = card2(name, now, op, m5_old, h1_old, yh, yl, gap, conbox_alert, eob_alert)
    send(t2, reply_to=mid)
    print(f"pre-open: cards sent for {name} (open {op:.2f}, {mode})")
    return 2
