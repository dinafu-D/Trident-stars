"""
TRIDENT V3.57 consolidation box (chart engine) + market trend  ->  Telegram alerts, NIFTY / SENSEX 5m.

Con box = same rules as TRIDENT's chart con boxes (default settings):
  * swings: 1 candle left / right
  * a chain grows while the next swing comes within 4 candles, stays on the same trading day,
    and the box height stays within 2.5 x ATR(5); 2+ swings with a high and a low = box (highest high - lowest low)
  * overlapping / touching boxes merge into one
  * the box keeps extending until a candle CLOSES outside it: above = U, below = D;
    a later close beyond the other side = B
  * "formed" alert = as soon as the box exists (Min Bars rule removed; CB_MIN_BARS can bring it back)
  * 1h MTF box = the same engine on closed 1h candles (09:15-aligned); shown like TRIDENT's label:
    duration (45m / 3h / 2d) + U / D / B + x move from the latest 5m close

Trend (TRIDENT Market Structure, Structure Timeframe = Chart):
  * UP = last swing high HH and last swing low HL | DOWN = LH and LL | otherwise SIDEWAYS
  * confirmed = 5m close on the trend side of EMA 6
"""

import os

import pandas as pd

IST = "Asia/Kolkata"
TF_MIN = 5
MIN_BARS = int(os.getenv("CB_MIN_BARS", "1"))          # 1 = every box (TRIDENT label rule was 9)
MTF_ON = os.getenv("CB_MTF_1H", "1") == "1"            # 1h MTF box line in con box alerts / status
GAP_MAX = 4                                             # next swing within 4 candles
ATR_LEN, ATR_MULT = 5, 2.5
EMA_LEN = int(os.getenv("EMA_LEN", "6"))
WINDOW_MIN = int(os.getenv("CB_WINDOW_MIN", "20"))      # only send events from the last N minutes (no old flood)
CB_ON = os.getenv("CONBOX_ALERTS", "1") == "1"
TREND_ON = os.getenv("TREND_ALERTS", "0") == "1"       # old EMA trend alert (off)
TCHG_ON = os.getenv("TREND_CHANGE_ALERTS", "1") == "1"  # trend change: HH+HL = UP, LL+LH = DOWN (one opposite swing allowed)
OVL_ON = os.getenv("CB_OVERLAP", "0") == "1"            # same-day con box overlap alert (off)
H1_ALERTS = os.getenv("H1_BOX_ALERTS", "1") == "1"      # 1h box: 5m BREAK -> 1h CONFIRMED -> RE-IN
CHAIN_ON = os.getenv("HLLH_ALERTS", "1") == "1"         # 3+ HL / LH in a row (one LL / HH in between allowed)
CHAIN_MIN = 3
TICK = {"NIFTY": 0.05, "SENSEX": 0.01}


LAST = {}          # last replay: boxes + closes (for the status message)
STATUS = {}        # per index: (signature, text) for the combined status message
SESS_START = (9, 15)   # session start (h, m): NSE/BSE 09:15 | MCX 09:00 (set by the commodity bot)
SESS_END = (15, 30)    # session end   (h, m): NSE/BSE 15:30 | MCX 23:55
MTF = {}           # per index: current 1h MTF box line (short)
HBOX = {}          # per index: 1h MTF boxes (firstT, hi, lo) for the 5m+1h tag
STATUS_ON = os.getenv("CB_STATUS", "1") == "1"


def _ms(ts):
    return int(pd.Timestamp(ts).value // 1_000_000)


# ───────────────────────── indicators ─────────────────────────
def _atr(h, l, c, n):
    """Pine ta.atr: RMA of true range, seeded with the SMA of the first n values."""
    out, tr = [None] * len(c), []
    for i in range(len(c)):
        t = h[i] - l[i] if i == 0 else max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))
        tr.append(t)
        if i == n - 1:
            out[i] = sum(tr) / n
        elif i >= n:
            out[i] = (out[i - 1] * (n - 1) + t) / n
    return out


def _ema(c, n):
    """Pine ta.ema: seeded with the SMA of the first n closes."""
    out, a = [None] * len(c), 2 / (n + 1)
    for i in range(len(c)):
        if i == n - 1:
            out[i] = sum(c[:n]) / n
        elif i >= n:
            out[i] = a * c[i] + (1 - a) * out[i - 1]
    return out


def _overlap(t1, r1, h1, l1, t2, r2, h2, l2, tolT, tolP):
    return max(t1, t2) <= min(r1, r2) + tolT and max(l1, l2) <= min(h1, h2) + tolP


def _sessions(t1, t2):
    """Trading days (weekdays) a box touches."""
    d1, d2 = pd.Timestamp(t1, unit="ms", tz=IST).normalize(), pd.Timestamp(t2, unit="ms", tz=IST).normalize()
    return max(1, sum(1 for d in pd.date_range(d1, d2, freq="D") if d.weekday() < 5))


def _dur(rec, tf_min=TF_MIN):
    """TRIDENT box text: 45m / 1.5h / 2d"""
    bars = rec["rightIdx"] - rec["leftIdx"] + 1
    ss = _sessions(rec["firstT"], rec["rightT"])
    mins = bars * tf_min
    if ss > 1:
        return f"{ss}d"
    if mins < 60:
        return f"{int(round(mins))}m"
    h = mins / 60
    return (f"{h:.1f}".rstrip("0").rstrip(".")) + "h"


# ───────────────────────── replay ─────────────────────────
def replay(m5, tick, tf_min=TF_MIN):
    """Walk the closed candles like TRIDENT. Returns a list of events (oldest first)."""
    t = [_ms(x) for x in m5.index]
    t_idx = {x: k for k, x in enumerate(t)}
    end = [x + tf_min * 60000 for x in t]
    H, L, C = list(m5["High"]), list(m5["Low"]), list(m5["Close"])
    n = len(C)
    dayEnd = [_ms(pd.Timestamp(x).normalize() + pd.Timedelta(hours=SESS_END[0], minutes=SESS_END[1])) for x in m5.index]
    atr = _atr(H, L, C, ATR_LEN)
    ema = _ema(C, EMA_LEN)
    tolT, tolP = 1 * tf_min * 60000, tick

    recs = []
    cAct = cStopped = False
    cFirstIdx = cFirstT = cLastIdx = cLastT = cDayEnd = cCnt = 0
    cHi = cLo = None
    cBox = curRec = None
    curId, recCounter = -1, 0
    fm_ids, bk_prev = set(), {}
    # trend
    lastH = lastL = None
    hT = lT = 0
    pivH = pivL = None
    trLastAl = 0
    trState, lastHt, lastLt = 0, None, None          # trend state (HH+HL = UP, LL+LH = DOWN) for change alerts
    allsw = []                                      # every swing: (time, price, tag HH/LH/HL/LL)
    events = []
    # HL / LH chains: list of (price, time, tag) incl. the starting swing; one opposite swing allowed (not back to back)
    loPrev = hiPrev = None
    loChain, loCnt, loBad = [], 0, False
    hiChain, hiCnt, hiBad = [], 0, False

    for i in range(n):
        close = C[i]
        # ── (A) every box: close outside -> U / D | later close beyond the other side -> B | else extend
        for rr in reversed(recs):
            if rr["live"] and not rr["dead"]:
                if close > rr["hi"] or close < rr["lo"]:
                    rr["live"] = False
                    rr["brk"] = rr["brk1"] = 1 if close > rr["hi"] else -1
                    rr["brkIdx"] = i
                    rr["rightT"], rr["rightIdx"], rr["chg"] = t[i], i, i
                else:
                    rr["rightIdx"], rr["rightT"], rr["chg"] = i, t[i], i
            elif not rr["dead"] and rr["brk"] in (1, -1):
                if (rr["brk"] == 1 and close < rr["lo"]) or (rr["brk"] == -1 and close > rr["hi"]):
                    rr["brk"], rr["chg"], rr["bIdx"] = 2, i, i
        if curRec is not None and not curRec["live"]:
            cStopped = True
            if curRec["dead"]:
                cBox = None

        # ── (B) swings confirmed on this candle (pivot at i-1, 1 left / 1 right)
        p = i - 1
        sw = []
        if p >= 1:
            if H[p] > H[p - 1] and H[p] > H[p + 1]:
                sw.append((True, H[p]))
            if L[p] < L[p - 1] and L[p] < L[p + 1]:
                sw.append((False, L[p]))
        for isH, sv in sw:
            sIdx, sT, sDE = p, t[p], dayEnd[p]
            nHi = (sv if cHi is None else max(cHi, sv)) if isH else cHi
            nLo = cLo if isH else (sv if cLo is None else min(cLo, sv))
            can = False
            if cAct and not cStopped:
                gapOk = sIdx - cLastIdx <= GAP_MAX
                winOk = sT < cDayEnd
                sizeOk = atr[i] is None or nHi is None or nLo is None or (nHi - nLo) <= ATR_MULT * atr[i]
                can = gapOk and winOk and sizeOk
            if can:
                cLastIdx, cLastT, cCnt, cHi, cLo = sIdx, sT, cCnt + 1, nHi, nLo
            else:
                cAct, cStopped = True, False
                cFirstIdx, cFirstT, cLastT, cDayEnd, cLastIdx, cCnt = sIdx, sT, sT, sDE, sIdx, 1
                cHi, cLo = (sv, None) if isH else (None, sv)
                cBox = curRec = None
                curId = -1
            if cAct and not cStopped and cCnt >= 2 and cHi is not None and cLo is not None:
                cRightT, rI = t[i], i
                if cBox is None:
                    mrg = None
                    for cand in reversed(recs):
                        if not cand["dead"] and _overlap(cFirstT, cRightT, cHi, cLo, cand["firstT"], cand["rightT"],
                                                         cand["hi"], cand["lo"], tolT, tolP):
                            mrg = cand
                            break
                    if mrg is not None:
                        cFirstIdx, cFirstT, cDayEnd = mrg["leftIdx"], mrg["firstT"], mrg["dayEnd"]
                        cHi, cLo = max(cHi, mrg["hi"]), min(cLo, mrg["lo"])
                        cLastT = max(cLastT, mrg["lastT"])
                        mrg.update(live=True, brk=0, brk1=0, leftIdx=cFirstIdx, rightIdx=rI)
                        cBox = curRec = mrg
                        curId = mrg["id"]
                    else:
                        recCounter += 1
                        curRec = dict(id=recCounter, leftIdx=cFirstIdx, firstT=cFirstT, lastT=cLastT, dayEnd=cDayEnd,
                                      rightT=cRightT, rightIdx=rI, hi=cHi, lo=cLo, live=True, dead=False, chg=0,
                                      brk=0, brk1=0)
                        cBox = curRec
                        curId = recCounter
                        recs.append(curRec)
                        if len(recs) > 100:
                            recs.pop(0)
                    # closes already printed after the last swing
                    hitJ = -1
                    for j in range(cLastIdx + 1, i + 1):
                        if C[j] > cHi or C[j] < cLo:
                            curRec["rightIdx"] = j
                            cStopped = True
                            curRec["live"] = False
                            curRec["brk"] = curRec["brk1"] = 1 if C[j] > cHi else -1
                            curRec["brkIdx"] = j
                            hitJ = j
                            break
                    if hitJ >= 0:
                        for j2 in range(hitJ + 1, i + 1):
                            if (curRec["brk"] == 1 and C[j2] < cLo) or (curRec["brk"] == -1 and C[j2] > cHi):
                                curRec["brk"] = 2
                                curRec["bIdx"] = j2
                                break
                else:
                    cBox["rightIdx"] = rI
                if curRec is not None:
                    curRec.update(hi=cHi, lo=cLo, rightT=cRightT, lastT=cLastT, chg=i)
                    if curRec["live"]:
                        curRec["rightIdx"] = rI

        # ── (C) merge pass: boxes changed on this candle vs all others (the older box keeps its id)
        mi2 = len(recs) - 1
        while mi2 >= 0:
            if mi2 < len(recs):
                ra = recs[mi2]
                if not ra["dead"] and ra["chg"] >= i - 1:
                    for mj in range(len(recs)):
                        if mj == mi2:
                            continue
                        rb = recs[mj]
                        if not rb["dead"] and _overlap(ra["firstT"], ra["rightT"], ra["hi"], ra["lo"],
                                                       rb["firstT"], rb["rightT"], rb["hi"], rb["lo"], tolT, tolP):
                            kp, dp = (ra, rb) if mi2 < mj else (rb, ra)
                            drop = max(mi2, mj)
                            kp["hi"], kp["lo"] = max(kp["hi"], dp["hi"]), min(kp["lo"], dp["lo"])
                            kp["leftIdx"] = min(kp["leftIdx"], dp["leftIdx"])
                            kp["firstT"] = min(kp["firstT"], dp["firstT"])
                            kp["rightT"] = max(kp["rightT"], dp["rightT"])
                            kp["lastT"] = max(kp["lastT"], dp["lastT"])
                            kp["live"] = kp["live"] or dp["live"]
                            bA, bB = kp["brk"], dp["brk"]
                            kp["brk"] = 0 if kp["live"] else (2 if (bA == 2 or bB == 2 or (bA and bB and bA != bB))
                                                             else (bA if bA else bB))
                            kp["brk1"] = 0 if kp["live"] else (bA if bA in (1, -1) else bB if bB in (1, -1)
                                                              else (kp["brk1"] or dp["brk1"]))
                            kp["brkIdx"] = max(kp.get("brkIdx", -1), dp.get("brkIdx", -1))
                            kp["bIdx"] = max(kp.get("bIdx", -1), dp.get("bIdx", -1))
                            kp["chg"] = i
                            kp["rightIdx"] = i if kp["live"] else t_idx.get(kp["rightT"], i)   # TRIDENT: bar at rightT
                            dp["live"], dp["dead"] = False, True
                            if dp["id"] == curId:
                                curId, curRec, cBox = kp["id"], kp, kp
                            if kp["id"] == curId:
                                cHi, cLo, cFirstIdx, cFirstT, cLastT = kp["hi"], kp["lo"], kp["leftIdx"], kp["firstT"], kp["lastT"]
                                cStopped = not kp["live"]
                            recs.pop(drop)
                            break
            mi2 -= 1

        # ── (D) trend: HH / LH, HL / LL from the same 1-left / 1-right swings + EMA confirmation
        for isH, sv in sw:
            if isH:
                if lastH is not None and sv != lastH:
                    hT = 1 if sv > lastH else -1
                    allsw.append((t[p], sv, "HH" if hT == 1 else "LH"))
                lastH, pivH, lastHt = sv, sv, t[p]
            else:
                if lastL is not None and sv != lastL:
                    lT = 1 if sv > lastL else -1
                    allsw.append((t[p], sv, "HL" if lT == 1 else "LL"))
                lastL, pivL, lastLt = sv, sv, t[p]
        # HL / LH chain (same swings and labels as TRIDENT: compared with the previous swing low / high)
        for isH, sv in sw:
            if not isH:
                if loPrev is not None and sv != loPrev[0]:
                    if sv > loPrev[0]:                      # HL
                        if not loChain:
                            loChain, loCnt = [(loPrev[0], loPrev[1], "")], 0
                        loChain.append((sv, t[p], "HL"))
                        loCnt += 1
                        loBad = False
                        if loCnt >= CHAIN_MIN:
                            events.append(dict(kind="HL", end=end[i], key=f"HL|{t[p]}", n=loCnt,
                                               chain=list(loChain), trend=None, close=close, st=trState,
                                               sw=[x for x in allsw if x[0] >= loChain[0][1]]))
                    elif loChain:                           # LL inside a chain
                        if loBad:                           # 2nd LL back to back -> chain broken
                            loChain, loCnt, loBad = [], 0, False
                        else:
                            loChain.append((sv, t[p], "LL"))
                            loBad = True
                loPrev = (sv, t[p])
            else:
                if hiPrev is not None and sv != hiPrev[0]:
                    if sv < hiPrev[0]:                      # LH
                        if not hiChain:
                            hiChain, hiCnt = [(hiPrev[0], hiPrev[1], "")], 0
                        hiChain.append((sv, t[p], "LH"))
                        hiCnt += 1
                        hiBad = False
                        if hiCnt >= CHAIN_MIN:
                            events.append(dict(kind="LH", end=end[i], key=f"LH|{t[p]}", n=hiCnt,
                                               chain=list(hiChain), trend=None, close=close, st=trState,
                                               sw=[x for x in allsw if x[0] >= hiChain[0][1]]))
                    elif hiChain:                           # HH inside a chain
                        if hiBad:                           # 2nd HH back to back -> chain broken
                            hiChain, hiCnt, hiBad = [], 0, False
                        else:
                            hiChain.append((sv, t[p], "HH"))
                            hiBad = True
                hiPrev = (sv, t[p])
        trDir = 1 if (hT == 1 and lT == 1) else -1 if (hT == -1 and lT == -1) else 0
        eSide = 0 if ema[i] is None else (1 if close > ema[i] else -1 if close < ema[i] else 0)
        trConf = trDir if (trDir != 0 and eSide == trDir) else 0
        trend = dict(dir=trDir, hT=hT, lT=lT, eSide=eSide, ema=ema[i], conf=trConf, lastH=lastH, lastL=lastL)
        if trDir != 0 and trDir != trState:            # trend change: both last high and low flipped
            if trState != 0:
                last2 = sorted([(lastHt, lastH, "HH" if hT == 1 else "LH"), (lastLt, lastL, "HL" if lT == 1 else "LL")])
                events.append(dict(kind="TC", end=end[i], key=f"TC|{t[i]}", frm=trState, to=trDir,
                                   sw=last2, recent=list(allsw[-10:]), trend=dict(dir=trDir), close=close))
            trState = trDir
        trend["st"] = trState
        if trConf != 0 and trConf != trLastAl:
            events.append(dict(kind="T", end=end[i], key=f"T|{t[i]}", trend=trend, close=close))
            trLastAl = trConf

        # ── (E) con box events on this candle (box must show its label: Min Bars)
        for r in recs:
            if r["chg"] != i or r["dead"]:
                continue
            bars = r["rightIdx"] - r["leftIdx"] + 1
            if bars < MIN_BARS:
                continue
            snap = dict(hi=r["hi"], lo=r["lo"], firstT=r["firstT"], dur=_dur(r, tf_min))
            if r["id"] not in fm_ids:
                fm_ids.add(r["id"])
                events.append(dict(kind="F", end=end[i], key=f"F|{r['firstT']}", box=snap, trend=trend, close=close))
                # price overlap with EARLIER boxes of the same day (separate in time, so TRIDENT keeps them apart)
                day = pd.Timestamp(r["firstT"], unit="ms", tz=IST).date()
                ovl = []
                for o in recs:
                    if o is r or o["dead"] or o["firstT"] >= r["firstT"]:
                        continue
                    if o["rightIdx"] - o["leftIdx"] + 1 < MIN_BARS:
                        continue
                    if pd.Timestamp(o["firstT"], unit="ms", tz=IST).date() != day:
                        continue
                    zlo, zhi = max(o["lo"], r["lo"]), min(o["hi"], r["hi"])
                    if zlo <= zhi:
                        ovl.append(dict(hi=o["hi"], lo=o["lo"], firstT=o["firstT"], rightT=o["rightT"],
                                        brk=o["brk"], brk1=o["brk1"], dur=_dur(o, tf_min), zlo=zlo, zhi=zhi))
                if ovl:
                    events.append(dict(kind="O", end=end[i], key=f"O|{r['firstT']}", box=snap, ovl=ovl,
                                       trend=trend, close=close))
            prev = bk_prev.get(r["id"], 0)
            if r["brk"] != prev:
                bk_prev[r["id"]] = r["brk"]
                if r["brk"] in (1, -1, 2):
                    k = "U" if r["brk"] == 1 else "D" if r["brk"] == -1 else "B"
                    events.append(dict(kind=k, end=end[i], key=f"{k}|{r['firstT']}|{t[i]}", box=snap,
                                       trend=trend, close=close))
    LAST.update(recs=recs, C=C, t=t, end=end, tr=(trend if n else None), allsw=allsw)   # final state
    return events


# ───────────────────────── 1h MTF box (same engine on 1h candles) ─────────────────────────
def hourly(m5, now):
    """Closed 1h candles from 5m, NSE/BSE alignment 09:15, 10:15 ... 15:15 (last one ends 15:30)."""
    if m5 is None or len(m5) == 0:
        return m5
    df = m5[[(_ms(x) + TF_MIN * 60000) <= _ms(now) for x in m5.index]]
    starts = []
    for x in df.index:
        base = x.normalize() + pd.Timedelta(hours=SESS_START[0], minutes=SESS_START[1])
        starts.append(base + pd.Timedelta(hours=int((x - base) // pd.Timedelta(hours=1))))
    g = df.groupby(starts)
    h = pd.DataFrame({"Open": g["Open"].first() if "Open" in df else g["Close"].first(),
                      "High": g["High"].max(), "Low": g["Low"].min(), "Close": g["Close"].last()})
    ends = [min(x + pd.Timedelta(hours=1), x.normalize() + pd.Timedelta(hours=SESS_END[0], minutes=SESS_END[1])) for x in h.index]
    return h[[e <= pd.Timestamp(now) for e in ends]]


def _mins(n5):
    """number of 5m candles -> 45m / 1h20m"""
    m = int(n5) * TF_MIN
    return f"{m // 60}h{m % 60:02d}m" if m >= 60 else f"{m}m"


def mtf_status(m5, now, tick):
    """Latest 1h MTF con box, TRIDENT-style: duration text (45m / 3h / 2d) from the 1h candles,
    break U / D / B on a 1h close, x move from the latest 5m close. None if no 1h box."""
    h = hourly(m5, now)
    if h is None or len(h) < 4:
        return None
    saved = dict(LAST)
    try:
        replay(h, tick, tf_min=60)
        recs = [r for r in LAST["recs"] if not r["dead"]]
        ht = list(LAST["t"])
    finally:
        LAST.clear()
        LAST.update(saved)
    if not recs:
        return None
    r = max(recs, key=lambda x: (x["rightT"], x["firstT"]))
    closed = m5[[(_ms(x) + TF_MIN * 60000) <= _ms(now) for x in m5.index]]
    c = float(closed["Close"].iloc[-1])
    hi, lo = r["hi"], r["lo"]
    rg = (hi - lo) or 1e-9
    side = 0 if r["live"] else (r["brk"] if r["brk"] in (1, -1) else -r["brk1"])
    x = (c - lo) / rg if side >= 0 else (hi - c) / rg
    bi = r.get("bIdx", -1) if r["brk"] == 2 else r.get("brkIdx", -1)
    brk_t = None
    if 0 <= bi < len(ht):                                   # close time of the 1h candle (last one ends 15:30)
        st = pd.Timestamp(ht[bi], unit="ms", tz=IST)
        brk_t = _ms(min(st + pd.Timedelta(hours=1), st.normalize() + pd.Timedelta(hours=SESS_END[0], minutes=SESS_END[1])))
    return dict(hi=hi, lo=lo, firstT=r["firstT"], live=r["live"], brk=r["brk"], side=side, x=x,
                dur=_dur(r, 60), brk_t=brk_t, close=c)


def mtf_boxes(m5, now, tick):
    """All 1h MTF boxes (not merged away): list of (firstT, hi, lo)."""
    h = hourly(m5, now)
    if h is None or len(h) < 4:
        return []
    saved = dict(LAST)
    try:
        replay(h, tick, tf_min=60)
        return [(r["firstT"], r["hi"], r["lo"], r["rightT"], r["live"]) for r in LAST["recs"] if not r["dead"]]
    finally:
        LAST.clear()
        LAST.update(saved)


def box_tag(b, hboxes):
    """'5m+1h' when the 5m box lies inside a 1h box that started before it and was still running then, else '5m'."""
    for hb in hboxes:
        ft, hi, lo = hb[0], hb[1], hb[2]
        running = len(hb) < 5 or hb[4] or hb[3] >= b["firstT"]       # 1h box still running when the 5m box formed
        if running and ft <= b["firstT"] and lo <= b["lo"] and b["hi"] <= hi:
            return "5m+1h"
    return "5m"


def _p(v):
    """84,120 for big numbers, 371.20 for option premiums"""
    return f"{v:,.0f}" if abs(v) >= 10000 else f"{v:,.2f}"


def mtf_short(st):
    """3h · in 0.5  |  3h U 1.30x  |  — (no 1h box)"""
    if not st:
        return "—"
    if st["live"]:
        x = st["x"]
        lvl = 1.0 if x >= 1 else 0.75 if x >= 0.75 else 0.5 if x >= 0.5 else 0.25 if x >= 0.25 else 0.0
        if st["lo"] <= st["close"] <= st["hi"]:
            return f"{st['dur']} · in {lvl:g}"
        return f"{st['dur']} · 5m {'above' if st['close'] > st['hi'] else 'below'}"
    lab = "U" if st["brk"] == 1 else "D" if st["brk"] == -1 else "B"
    return f"{st['dur']} {lab} {st['x']:.1f}x"


def mtf_line(st, now):
    """📦 1h box 24500.00–24620.00 · 3h · inside at 0.5   |   📦 1h box ... · 3h U 1.30x · broke 11:15"""
    if not st:
        return "📦 1h box: none"
    d = pd.Timestamp(st["firstT"], unit="ms", tz=IST)
    old = f" ({d:%d %b})" if d.date() != pd.Timestamp(now).date() else ""
    box = f"📦 1h box{old} {st['lo']:.2f}–{st['hi']:.2f}"
    if st["live"]:
        x = st["x"]
        lvl = 1.0 if x >= 1 else 0.75 if x >= 0.75 else 0.5 if x >= 0.5 else 0.25 if x >= 0.25 else 0.0
        where = f"inside at {lvl:g}" if st["lo"] <= st["close"] <= st["hi"] else \
            f"5m {'above' if st['close'] > st['hi'] else 'below'} box (1h not closed out)"
        return f"{box} · {st['dur']} · {where}"
    lab = "U" if st["brk"] == 1 else "D" if st["brk"] == -1 else "B"
    when = ""
    if st["brk_t"]:
        bt = pd.Timestamp(st["brk_t"], unit="ms", tz=IST)
        when = f" · broke {bt:%H:%M}" if bt.date() == pd.Timestamp(now).date() else f" · broke {bt:%d %b %H:%M}"
    return f"{box} · {st['dur']} {lab} {st['x']:.2f}x{when}"

# ───────────────────────── messages ─────────────────────────
def _fmt_t(ms):
    return pd.Timestamp(ms, unit="ms", tz=IST).strftime("%d %b %H:%M")


def _trend_line(tr):
    """Trend: UP ▲ (HH + HL) · above EMA6 ✓"""
    d = "UP ▲" if tr["dir"] == 1 else "DOWN ▼" if tr["dir"] == -1 else "SIDEWAYS ↔"
    s = ("HH" if tr["hT"] == 1 else "LH" if tr["hT"] == -1 else "-") + " + " + \
        ("HL" if tr["lT"] == 1 else "LL" if tr["lT"] == -1 else "-")
    e = "above" if tr["eSide"] == 1 else "below" if tr["eSide"] == -1 else "on"
    ok = " ✓" if tr["conf"] != 0 else ""
    return f"Trend: {d} ({s}) · {e} EMA{EMA_LEN}{ok}"


def _tr_word(d):
    return "UP" if d == 1 else "DOWN" if d == -1 else "SIDE"


SEND_PHOTO = None      # set by the bot script: SEND_PHOTO(png_bytes, caption_html) -> message id (chart pictures)
CHART_ON = os.getenv("CHAIN_CHART", "1") == "1"


def _swing_rows(rows):
    """numbered table: #  Swing  Time  Price (same numbers as on the chart picture)"""
    last_day = pd.Timestamp(rows[-1][0], unit="ms", tz=IST).date()

    def tm(ms):
        x = pd.Timestamp(ms, unit="ms", tz=IST)
        return x.strftime("%H:%M") if x.date() == last_day else x.strftime("%d%b %H:%M")
    return [f"{'#':<4}{'Swing':<7}{'Time':<12}Price"] + \
           [f"{i + 1:<4}{tag:<7}{tm(x):<12}{_p(v)}" for i, (x, v, tag) in enumerate(rows)]


def swing_png(title, rows):
    """Line chart of the swings, points numbered 1, 2, 3 ... (green HH / HL, red LH / LL). PNG bytes or None."""
    try:
        import io
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception as e:
        print("chart: matplotlib missing", e)
        return None
    x = list(range(len(rows)))
    y = [v for _, v, _ in rows]
    col = {"HH": "#2E7D32", "HL": "#2E7D32", "LH": "#C62828", "LL": "#C62828"}
    last_day = pd.Timestamp(rows[-1][0], unit="ms", tz=IST).date()
    fig, ax = plt.subplots(figsize=(6, 3.2), dpi=150)
    ax.plot(x, y, color="#2962FF", lw=1.8, zorder=1)
    for i, (t, v, tag) in enumerate(rows):
        c = col.get(tag, "#555555")
        high = tag in ("HH", "LH")
        ax.scatter(i, v, color=c, s=24, zorder=2)
        ax.annotate(str(i + 1), (i, v), textcoords="offset points", xytext=(0, 7 if high else -14),
                    ha="center", fontsize=9, color=c, fontweight="bold")
    labels = []
    for t, _, _ in rows:
        d = pd.Timestamp(t, unit="ms", tz=IST)
        labels.append(d.strftime("%H:%M") if d.date() == last_day else d.strftime("%d%b\n%H:%M"))
    ax.set_xticks(x)
    ax.set_xticklabels(labels, rotation=45, fontsize=7)
    ax.tick_params(axis="y", labelsize=7)
    ax.grid(alpha=0.25)
    ax.margins(y=0.15)
    ax.set_title(title, fontsize=10, loc="left")
    for sp in ax.spines.values():
        sp.set_visible(False)
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png")
    plt.close(fig)
    return buf.getvalue()


SW30_ON = os.getenv("SWING_CHART_30M", "1") == "1"   # 5m swing chart every 30 min (previous day | today)
SW15_ON = os.getenv("SWING_CHART_15M", "1") == "1"   # 15m swing chart every hour
DELETE_MSG = None      # set by the bot script: DELETE_MSG(message_id) — the previous chart is deleted
LABEL_HOURS = 2        # HH / HL / LH / LL text only on the swings of the last 2 hours
EOB_HEX = {("bull", False, False): "#43A047", ("bull", True, False): "#1B5E20",
           ("bear", False, False): "#E53935", ("bear", True, False): "#B71C1C",
           ("bull", False, True): "#1E88E5", ("bull", True, True): "#0D47A1",
           ("bear", False, True): "#8E24AA", ("bear", True, True): "#4A148C"}


def bars(m5, now, minutes):
    """Closed N-minute candles from 5m, aligned to the session start (09:15 NSE / 09:00 MCX)."""
    if minutes == TF_MIN:
        return m5[[(_ms(x) + TF_MIN * 60000) <= _ms(now) for x in m5.index]]
    df = m5[[(_ms(x) + TF_MIN * 60000) <= _ms(now) for x in m5.index]]
    step = pd.Timedelta(minutes=minutes)
    starts = []
    for x in df.index:
        base = x.normalize() + pd.Timedelta(hours=SESS_START[0], minutes=SESS_START[1])
        starts.append(base + step * int((x - base) // step))
    g = df.groupby(starts)
    b = pd.DataFrame({"Open": g["Open"].first() if "Open" in df else g["Close"].first(),
                      "High": g["High"].max(), "Low": g["Low"].min(), "Close": g["Close"].last()})
    ends = [min(x + step, x.normalize() + pd.Timedelta(hours=SESS_END[0], minutes=SESS_END[1])) for x in b.index]
    return b[[e <= pd.Timestamp(now) for e in ends]]


def swing_day_png(title, rows, days, today, label_from, eobs):
    """Swings of the previous trading day + today, one dashed line between the days.
    HH / HL / LH / LL text only from label_from (last 2 hours); older swings are plain points.
    EOB = arrow on its swing point (▼ bear above, ▲ bull below) in the EOB colour."""
    try:
        import io
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception as e:
        print("chart: matplotlib missing", e)
        return None
    col = {"HH": "#2E7D32", "HL": "#2E7D32", "LH": "#C62828", "LL": "#C62828"}
    x = list(range(len(rows)))
    y = [v for _, v, _ in rows]
    rg = (max(y) - min(y)) or 1
    dts = [pd.Timestamp(t, unit="ms", tz=IST).date() for t, _, _ in rows]
    pos = {(t, round(v, 4)): i for i, (t, v, _) in enumerate(rows)}
    fig, ax = plt.subplots(figsize=(7.5, 3.6), dpi=150)
    ax.plot(x, y, color="#2962FF", lw=1.5, zorder=1)
    for i, (t, v, tag) in enumerate(rows):
        c = col.get(tag, "#555555")
        recent = t >= label_from
        ax.scatter(i, v, color=c if recent else "#90A4AE", s=18 if recent else 10, zorder=3)
        if recent:
            high = tag in ("HH", "LH")
            ax.annotate(tag, (i, v), textcoords="offset points", xytext=(0, 6 if high else -12), ha="center",
                        fontsize=7, color=c, fontweight="bold")
    for e in eobs:                                         # EOB arrows on their swing points
        i = pos.get((e["swT"], round(e["lvl"], 4)))
        if i is None:
            continue
        c = EOB_HEX[("bear" if e["bear"] else "bull", e["hp"], e["swp"])]
        ax.annotate("▼" if e["bear"] else "▲", (i, y[i]), textcoords="offset points",
                    xytext=(0, 16 if e["bear"] else -28), ha="center", fontsize=12, color=c, zorder=4)
    top = max(y) + rg * 0.18
    for d in days:
        idx = [i for i, dd in enumerate(dts) if dd == d]
        if not idx:
            continue
        ax.text((idx[0] + idx[-1]) / 2, top, f"Today {d:%d %b}" if d == today else f"{d:%d %b}",
                ha="center", fontsize=8, color="#555555")
        if idx[0] > 0:
            ax.axvline(idx[0] - 0.5, color="#555555", lw=1.2, ls="--")
    ax.set_xticks([])
    ax.tick_params(axis="y", labelsize=7)
    ax.grid(alpha=0.25)
    ax.margins(y=0.3)
    ax.set_title(title, fontsize=10, loc="left")
    for sp in ax.spines.values():
        sp.set_visible(False)
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png")
    plt.close(fig)
    return buf.getvalue()


def swing_chart(name, m5, state, now, tf_min, every_min, send_photo=None):
    """Swing chart of the previous trading day + today on tf_min candles, every every_min minutes.
    The previous chart of the same kind is deleted (only the latest stays)."""
    sp = send_photo or SEND_PHOTO
    if not sp:
        return 0
    now = pd.Timestamp(now)
    slot = now.floor(f"{every_min}min")
    if now < now.normalize() + pd.Timedelta(hours=SESS_START[0], minutes=SESS_START[1] + max(15, tf_min * 3)):
        return 0
    key = f"{name}|SW{tf_min}|{slot:%Y-%m-%d %H:%M}"
    if key in state:
        return 0
    closed5 = m5[[(_ms(x) + TF_MIN * 60000) <= _ms(now) for x in m5.index]]
    if closed5.empty or now - (closed5.index[-1] + pd.Timedelta(minutes=TF_MIN)) > pd.Timedelta(minutes=15):
        return 0                                      # market closed (no new candle) -> no chart
    b = bars(m5, now, tf_min)
    if len(b) < 10:
        return 0
    saved = dict(LAST)
    try:
        replay(b, TICK.get(name, 0.05), tf_min=tf_min)
        allsw = list(LAST.get("allsw") or [])
        tr = (LAST.get("tr") or {}).get("st", 0)
    finally:
        LAST.clear()
        LAST.update(saved)
    days = sorted({x.date() for x in b.index})[-2:]
    rows = [r for r in allsw if pd.Timestamp(r[0], unit="ms", tz=IST).date() in days]
    if len(rows) < 2:
        return 0
    eobs = []
    try:
        import eob_alert
        eo, _ = eob_alert.replay(b, TICK.get(name, 0.05), tf_ms=tf_min * 60000)
        eobs = [e for e in eo if not e["invalid"] and pd.Timestamp(e["swT"], unit="ms", tz=IST).date() in days]
    except Exception as e:
        print(f"{name} chart EOB: {e}")
    title = f"{name} {tf_min}m swings · {slot:%H:%M} · {_tr_word(tr)}"
    png = swing_day_png(title, rows, days, now.date(), _ms(now) - LABEL_HOURS * 3600000, eobs)
    if not png:
        return 0
    mid = sp(png, f"📊 <b>{title}</b>")
    if not mid:
        return 0
    state[key] = now.isoformat()
    lk = f"_swchart_{name}_{tf_min}"
    old = state.get(lk)
    if old and DELETE_MSG and old != mid:
        try:
            DELETE_MSG(old)
        except Exception as e:
            print("chart delete error:", e)
    state[lk] = mid if isinstance(mid, int) and mid > 0 else None
    return 1


def swing30(name, m5, state, now, send_photo=None):
    """5m swing chart every 30 min + 15m swing chart every hour (each replaces its previous one)."""
    n = 0
    if SW30_ON:
        n += swing_chart(name, m5, state, now, 5, 30, send_photo)
    if SW15_ON:
        n += swing_chart(name, m5, state, now, 15, 60, send_photo)
    return n


def _chain_rows(ev):
    up = ev["kind"] == "HL"
    rows = ev.get("sw") or [(x, v, tag or ("L" if up else "H")) for v, x, tag in ev["chain"]]
    return rows[-16:]


def _chain_title(name, ev, html=True):
    up = ev["kind"] == "HL"
    when = pd.Timestamp(ev["end"] - TF_MIN * 60000, unit="ms", tz=IST).strftime("%H:%M")
    t = f"{name} 5m · {_tr_word(ev.get('st', 0))} · {'HL' if up else 'LH'} ×{ev['n']} · {when}"
    return (f"{'📈' if up else '📉'} <b>{t}</b>") if html else t


def _chain_message(name, ev):
    """📈 SENSEX 5m · UP · HL ×4 · 11:10  +  numbered table of every swing in the chain"""
    return _chain_title(name, ev) + "\n<pre>" + "\n".join(_swing_rows(_chain_rows(ev))) + "</pre>"


def _tc_rows(ev):
    return ev.get("recent") or ev["sw"]


def _tc_message(name, ev):
    """🔄 SENSEX 5m · TREND CHANGE · 11:30 / DOWN → UP / recent swings (numbered)"""
    when = pd.Timestamp(ev["end"] - TF_MIN * 60000, unit="ms", tz=IST).strftime("%H:%M")
    return (f"🔄 <b>{name} 5m · TREND CHANGE · {when}</b>\n{_tr_word(ev['frm'])} → {_tr_word(ev['to'])}\n<pre>"
            + "\n".join(_swing_rows(_tc_rows(ev))) + "</pre>")


M5 = {}                # per index: closed 5m candles of this run (for the chain / trend change chart)


def swing_time_png(title, rows, m5, tick):
    """Chain / trend change chart on real 5m time: grey 5m close, orange EMA 6, blue swing line numbered
    1, 2, 3 ... (same numbers as the table), valid 5m EOBs = shaded zone from the EOB candle + arrow on the swing.
    None if it cannot be drawn (the caller then uses the plain swing chart)."""
    try:
        import io
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from matplotlib.patches import Rectangle
    except Exception as e:
        print("chart: matplotlib missing", e)
        return None
    if m5 is None or len(m5) < 10 or not rows:
        return None
    t2i = {_ms(x): i for i, x in enumerate(m5.index)}
    if any(t not in t2i for t, _, _ in rows):
        return None
    i0 = max(0, t2i[rows[0][0]] - 3)
    seg = m5.iloc[i0:]
    ema = m5["Close"].ewm(span=EMA_LEN, adjust=False).mean().iloc[i0:]
    xs = list(range(i0, len(m5)))
    fig, ax = plt.subplots(figsize=(7, 3.6), dpi=150)
    ax.plot(xs, seg["Close"], color="#B0BEC5", lw=0.9, label="5m close", zorder=1)
    ax.plot(xs, ema, color="#FB8C00", lw=1.4, label=f"EMA {EMA_LEN}", zorder=2)
    col = {"HH": "#2E7D32", "HL": "#2E7D32", "LH": "#C62828", "LL": "#C62828"}
    sx = [t2i[t] for t, _, _ in rows]
    ax.plot(sx, [v for _, v, _ in rows], color="#2962FF", lw=1.8, label="swings", zorder=3)
    for n, (x, (t, v, tag)) in enumerate(zip(sx, rows)):
        c = col.get(tag, "#555555")
        high = tag in ("HH", "LH", "H")
        ax.scatter(x, v, color=c, s=22, zorder=4)
        ax.annotate(str(n + 1), (x, v), textcoords="offset points", xytext=(0, 7 if high else -14),
                    ha="center", fontsize=9, color=c, fontweight="bold")
    try:
        import eob_alert
        eo, _ = eob_alert.replay(m5.iloc[max(0, i0 - 150):], tick, tf_ms=TF_MIN * 60000)
        for e in eo:
            if e["invalid"] or e["swT"] not in t2i or t2i[e["swT"]] < i0:
                continue
            c = EOB_HEX[("bear" if e["bear"] else "bull", e["hp"], e["swp"])]
            bx = max(t2i.get(e["boxT"], t2i[e["swT"]]), i0)
            ax.add_patch(Rectangle((bx - 0.5, e["bot"]), len(m5) - bx, e["top"] - e["bot"],
                                   color=c, alpha=0.2, lw=0, zorder=0))
            ax.annotate("▼" if e["bear"] else "▲", (t2i[e["swT"]], e["lvl"]), textcoords="offset points",
                        xytext=(0, 18 if e["bear"] else -30), ha="center", fontsize=11, color=c, zorder=5)
    except Exception as e:
        print("chart EOB error:", e)
    step = max(1, len(xs) // 12)
    ticks = xs[::step]
    last_day = m5.index[-1].date()
    ax.set_xticks(ticks)
    ax.set_xticklabels([m5.index[i].strftime("%H:%M") if m5.index[i].date() == last_day
                        else m5.index[i].strftime("%d%b\n%H:%M") for i in ticks], rotation=45, fontsize=7)
    for i in xs[1:]:                                       # dashed line where a new day starts
        if m5.index[i].date() != m5.index[i - 1].date():
            ax.axvline(i - 0.5, color="#555555", lw=1, ls="--")
    ax.tick_params(axis="y", labelsize=7)
    ax.grid(alpha=0.25)
    ax.margins(y=0.22)
    ax.set_title(title, fontsize=10, loc="left")
    ax.legend(fontsize=7, loc="upper left", frameon=False)
    for sp in ax.spines.values():
        sp.set_visible(False)
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png")
    plt.close(fig)
    return buf.getvalue()


def send_chart(name, ev, txt, send):
    """HL / LH chain and trend change: picture + the table as its caption; text message if that fails."""
    if CHART_ON and SEND_PHOTO and ev["kind"] in ("HL", "LH", "TC"):
        if ev["kind"] == "TC":
            when = pd.Timestamp(ev["end"] - TF_MIN * 60000, unit="ms", tz=IST).strftime("%H:%M")
            title, rows = f"{name} 5m · TREND {_tr_word(ev['frm'])} → {_tr_word(ev['to'])} · {when}", _tc_rows(ev)
        else:
            title, rows = _chain_title(name, ev, html=False), _chain_rows(ev)
        m5 = M5.get(name)
        if m5 is not None:                                  # only candles up to the alert's candle
            m5 = m5[[_ms(x) < ev["end"] for x in m5.index]]
        png = None
        try:
            png = swing_time_png(title, rows, m5, TICK.get(name, 0.05))
        except Exception as e:
            print("time chart error:", e)
        png = png or swing_png(title, rows)
        if png:
            try:
                mid = SEND_PHOTO(png, txt[:1020])
                if mid:
                    return mid
            except Exception as e:
                print("chart send error:", e)
    return send(txt)


def _targets(lo, hi, side):
    rg = hi - lo
    return [(m, lo + m * rg if side == 1 else hi - m * rg) for m in (1.5, 2.0, 2.5)]


def message(name, ev, tag="5m"):
    """Index 5m alerts (aligned tables)."""
    if ev["kind"] in ("HL", "LH"):
        return _chain_message(name, ev)
    if ev["kind"] == "TC":
        return _tc_message(name, ev)
    if ev["kind"] == "O":
        return _overlap_message(name, ev)
    tr = ev["trend"]
    when = pd.Timestamp(ev["end"] - TF_MIN * 60000, unit="ms", tz=IST).strftime("%H:%M")
    if ev["kind"] == "T":
        up = tr["conf"] == 1
        return f"{'📈' if up else '📉'} <b>{name} 5m · TREND {'UP' if up else 'DOWN'} · {when}</b>"
    b = ev["box"]
    st = {"F": "NEW", "U": "U", "D": "D", "B": "B", "R": "In"}[ev["kind"]]
    if ev.get("edited"):
        st = "In"
    if ev["kind"] == "R" and ev.get("rside"):
        st = f"In ({ev['rside']})"
    title = {"F": "NEW BOX", "R": "RE-IN"}.get(ev["kind"], "BREAK")
    head = f"🔔 <b>{name} 5m · {title} · {when}</b>" + (f" · upd {ev['upd']}" if ev.get("upd") else "")
    rows = [f"{'Box':<8}{'Time':<6}{'Status':<8}Trend", f"{tag:<8}{b['dur']:<6}{st:<8}{_tr_word(tr.get('st', tr['dir']))}"]
    if ev["kind"] not in ("F", "R"):
        side = 1 if ev["kind"] == "U" else -1 if ev["kind"] == "D" else (1 if ev["close"] > b["hi"] else -1)
        rows += [f"{f'{m:g}x':<8}{_p(lv)}" for m, lv in _targets(b["lo"], b["hi"], side)]
    return head + "\n<pre>" + "\n".join(rows) + "</pre>"


# ───────────────────────── live con box status (one combined message, sent only on change) ─────────────────────────
def _side_txt(b):
    return "UP ⬆" if b == 1 else "DOWN ⬇" if b == -1 else "BOTH SIDES"


def _hm(ms, with_date=False):
    x = pd.Timestamp(ms, unit="ms", tz=IST)
    return x.strftime("%d %b %H:%M" if with_date else "%H:%M")


def _status_block(name, now):
    """(signature, text):  📦 SENSEX · 11:05 · 84,120.50  +  Box / Time / Status"""
    recs, C, t = LAST.get("recs") or [], LAST.get("C") or [], LAST.get("t") or []
    head = f"📦 <b>{name}</b> · {pd.Timestamp(now):%H:%M}" + (f" · {C[-1]:,.2f}" if C else "")
    boxes = [r for r in recs if not r["dead"] and r["rightIdx"] - r["leftIdx"] + 1 >= MIN_BARS]
    hdr = f"{'Box':<8}{'Time':<6}Status"
    if not boxes or not C:
        return (f"{name}|none", head + "\n<pre>" + hdr + "\n—</pre>")
    r = max(boxes, key=lambda x: (x["rightT"], x["firstT"]))          # latest box, like TRIDENT
    tag = box_tag(r, HBOX.get(name, []))
    d = pd.Timestamp(r["firstT"], unit="ms", tz=IST).date()
    if d != pd.Timestamp(now).date():
        head += f" · box from {d:%d %b}"
    st = "In" if r["live"] else {1: "U", -1: "D", 2: "B"}.get(r["brk"], "?")
    return (f"{name}|{r['firstT']}|{st}|{tag}", head + "\n<pre>" + hdr + "\n" + f"{tag:<8}{_dur(r):<6}{st}" + "</pre>")


def order_names(now):
    """Index with the NEAREST option expiry first (expiry day -> that index on top); same expiry -> NIFTY first.
    Uses the options contract list (state/opt_contracts.json); falls back to Wed-Thu SENSEX first."""
    import json
    today = pd.Timestamp(now).strftime("%Y-%m-%d")
    try:
        f = os.path.join(os.path.dirname(os.getenv("STATE_FILE", "state/sent_stars.json")) or ".", "opt_contracts.json")
        with open(f) as fh:
            c = json.load(fh)
        exp = {k: v["expiry"] for k, v in c["data"].items()}
        if c.get("date") == today and "NIFTY" in exp and "SENSEX" in exp:
            return sorted(["NIFTY", "SENSEX"], key=lambda k: (exp[k], k != "NIFTY"))
    except Exception:
        pass
    wd = pd.Timestamp(now).weekday()          # Mon 0 ... Sun 6
    return ["SENSEX", "NIFTY"] if wd in (2, 3) else ["NIFTY", "SENSEX"]


def send_status(state, now, send, edit=None, delete=None, moved=False):
    """Index con box board: ONE message, edited silently every 5 min. When an alert was sent this run
    (moved=True) the old board is deleted and a fresh one is sent silently, so it stays at the bottom."""
    if not STATUS_ON or not STATUS:
        return 0
    last = state.setdefault("_cbstat", {})
    txt = "\n\n".join(STATUS[k][1] for k in order_names(now) if k in STATUS)
    today = pd.Timestamp(now).strftime("%Y-%m-%d")
    mid = last.get("mid")
    if mid and last.get("day") == today:
        if moved and delete:
            delete(mid)
        elif last.get("text") == txt or (edit and edit(mid, txt)):
            last["text"] = txt
            return 0
    try:
        mid = send(txt, silent=True)
    except TypeError:
        mid = send(txt)
    if mid:
        last.update(mid=mid if isinstance(mid, int) and mid > 0 else None, day=today, text=txt)
        return 1
    return 0


def _overlap_message(name, ev):
    b = ev["box"]
    lines = [f"🔀 <b>{name} 5m · CON BOX OVERLAP (same day)</b>"]
    for o in ev["ovl"]:
        st = "still active" if o["brk"] == 0 else f"broke {'UP' if o['brk1'] == 1 else 'DOWN'}" + (" (then B)" if o["brk"] == 2 else "")
        lines.append(f"Earlier box: {o['lo']:.2f} – {o['hi']:.2f} · {_hm(o['firstT'])}–{_hm(o['rightT'])} · {st}")
    lines.append(f"New box:     {b['lo']:.2f} – {b['hi']:.2f} · from {_hm(b['firstT'])}")
    for o in ev["ovl"]:
        lines.append(f"Overlap zone: {o['zlo']:.2f} – {o['zhi']:.2f} ({o['zhi'] - o['zlo']:.2f} pts)")
    return "\n".join(lines)


# ───────────────────────── run (called from trident_star_alert.main) ─────────────────────────
def _lifecycle(name, state, now, send, edit, new_mids):
    """Latest 5m box: NEW / RE-IN alerts are edited every 5 min while price is inside (Time, Box, Trend);
    RE-IN alert when a broken box is re-entered; BREAK alert again when it breaks after a re-entry."""
    recs, C = LAST.get("recs") or [], LAST.get("C") or []
    boxes = [r for r in recs if not r["dead"] and r["rightIdx"] - r["leftIdx"] + 1 >= MIN_BARS]
    if not boxes or not C:
        return 0
    r = max(boxes, key=lambda x: (x["rightT"], x["firstT"]))
    c = C[-1]
    st = "In" if r["live"] or r["lo"] <= c <= r["hi"] else ("U" if c > r["hi"] else "D")
    lcs = state.setdefault("_cblc", {})
    today = pd.Timestamp(now).strftime("%Y-%m-%d")
    lc = lcs.get(name)
    tag = box_tag(r, HBOX.get(name, []))
    box = dict(hi=r["hi"], lo=r["lo"], firstT=r["firstT"], dur=_dur(r))
    tr = LAST.get("tr") or dict(dir=0)
    endnow = _ms(now) - (_ms(now) % (TF_MIN * 60000))
    sent = 0
    if not lc or lc.get("firstT") != r["firstT"] or lc.get("day") != today:
        nm = new_mids.get(r["firstT"])
        lc = dict(day=today, firstT=r["firstT"], st=st, rein=False,
                  mid=nm[0] if nm else None, kind="F", end=nm[1] if nm else endnow, text=None)
        lcs[name] = lc
        return sent                                   # just sent (or first look): start editing next run
    else:
        prev = lc["st"]
        if prev in ("U", "D") and st == "In":                       # broken box re-entered
            ev = dict(kind="R", box=box, trend=tr, end=endnow, close=c, rside=prev)
            txt = message(name, ev, tag)
            mid = send(txt)
            if mid:
                sent += 1
                lc.update(rein=True, mid=mid, kind="R", end=endnow, text=txt, rside=prev)
                lc["st"] = st
                lcs[name] = lc
                return sent
        elif lc.get("rein") and prev == "In" and st in ("U", "D"):   # breaks again after re-entry
            if r["firstT"] not in new_mids.get("_brk", set()):        # not already sent as a TRIDENT U/D/B now
                ev = dict(kind=st, box=box, trend=tr, end=endnow, close=c)
                if send(message(name, ev, tag)):
                    sent += 1
            lc["rein"] = False
        lc["st"] = st
    # live edit of the NEW / RE-IN alert while inside; freeze once it breaks
    if lc.get("mid") and isinstance(lc["mid"], int) and lc["mid"] > 0:
        if st == "In":
            ev = dict(kind=lc["kind"], box=box, trend=tr, end=lc["end"], close=c, edited=True, rside=lc.get("rside"),
                      upd=pd.Timestamp(endnow - TF_MIN * 60000, unit="ms", tz=IST).strftime("%H:%M"))
            txt = message(name, ev, tag)
            if txt != lc.get("text") and edit and edit(lc["mid"], txt):
                lc["text"] = txt
        else:
            lc["mid"] = None
    lcs[name] = lc
    return sent


def h1_side(st):
    """5m close vs the 1h box: 'U' / 'D' / 'In'"""
    return "U" if st["close"] > st["hi"] else "D" if st["close"] < st["lo"] else "In"


def h1_transitions(prev, st):
    """1h box changes for one chart. prev = stored dict or None. Returns (events, new stored dict).
    events: '5mU' / '5mD' (5m close broke the 1h box), '1hU' / '1hD' (1h close confirmed), 'RE-IN'."""
    s5 = h1_side(st)
    conf = st["side"] if not st["live"] and st["side"] in (1, -1) else 0
    cur = dict(firstT=st["firstT"], s5=s5, conf=0, mid=None)
    if not prev or prev.get("firstT") != st["firstT"]:
        cur["conf"] = conf                                   # new box / first look: nothing to alert
        return [], cur
    cur.update(conf=prev.get("conf", 0), mid=prev.get("mid"))
    ev = []
    if s5 in ("U", "D") and prev["s5"] != s5:
        ev.append("5m" + s5)
    elif s5 == "In" and prev["s5"] in ("U", "D"):
        ev.append("RE-IN " + prev["s5"])                    # side it had broken before coming back
    if conf and not cur["conf"] and s5 == ("U" if conf == 1 else "D"):
        ev.append("1h" + s5)
        cur["conf"] = conf
    if s5 == "In" and not conf:
        cur["conf"] = 0
    return ev, cur


def _h1_alerts(name, closed, state, now, send):
    """Index 1h MTF box: 5m BREAK -> 1h CONFIRMED (reply) -> RE-IN."""
    st = mtf_status(closed, now, TICK.get(name, 0.05))
    if not st:
        return 0
    lcs = state.setdefault("_h1lc", {})
    evs, cur = h1_transitions(lcs.get(name), st)
    tr = (LAST.get("tr") or {}).get("st", 0)
    endnow = _ms(now) - (_ms(now) % (TF_MIN * 60000))
    when = pd.Timestamp(endnow - TF_MIN * 60000, unit="ms", tz=IST).strftime("%H:%M")
    sent = 0
    for e in evs:
        if e.startswith("5m"):
            side = 1 if e == "5mU" else -1
            rows = [f"{'Box':<6}{'Time':<6}{'Status':<8}Trend", f"{'1h':<6}{st['dur']:<6}{e[2]:<8}{_tr_word(tr)}"]
            rows += [f"{f'{m:g}x':<6}{_p(lv)}" for m, lv in _targets(st["lo"], st["hi"], side)]
            mid = send(f"🔔 <b>{name} 1h BOX · 5m BREAK · {when}</b>\n<pre>" + "\n".join(rows) + "</pre>")
            if mid:
                cur["mid"] = mid if isinstance(mid, int) and mid > 0 else None
        elif e.startswith("1h"):
            bt = pd.Timestamp(st["brk_t"], unit="ms", tz=IST).strftime("%H:%M") if st.get("brk_t") else when
            rows = [f"{'Box':<6}{'Time':<6}Status", f"{'1h':<6}{st['dur']:<6}{e[2]}"]
            mid = send(f"✅ <b>{name} 1h BOX · 1h CONFIRMED · {bt}</b>\n<pre>" + "\n".join(rows) + "</pre>",
                       reply_to=cur.get("mid"))
        else:
            rows = [f"{'Box':<6}{'Time':<6}Status", f"{'1h':<6}{st['dur']:<6}In ({e[-1]})"]
            mid = send(f"🔔 <b>{name} 1h BOX · RE-IN · {when}</b>\n<pre>" + "\n".join(rows) + "</pre>")
            cur["mid"] = None
        sent += 1 if mid else 0
    lcs[name] = cur
    return sent


def run(name, m5, state, now, send, edit=None):
    if not (CB_ON or TREND_ON or CHAIN_ON or STATUS_ON or TCHG_ON):
        return 0
    closed = m5[[(_ms(x) + TF_MIN * 60000) <= _ms(now) for x in m5.index]]
    if len(closed) < 10:
        return 0
    if MTF_ON:
        try:
            MTF[name] = "1h box: " + mtf_short(mtf_status(closed, now, TICK.get(name, 0.05)))
            HBOX[name] = mtf_boxes(closed, now, TICK.get(name, 0.05))
        except Exception as e:
            print(f"{name} 1h MTF box error {e}")
            MTF.pop(name, None)
            HBOX.pop(name, None)
    events = replay(closed, TICK.get(name, 0.05))
    M5[name] = closed
    if STATUS_ON:
        STATUS[name] = _status_block(name, now)
    cutoff = _ms(now) - WINDOW_MIN * 60000
    sent, new_mids = 0, {}
    for ev in events:
        if ev["kind"] == "T" and not TREND_ON:
            continue
        if ev["kind"] in ("HL", "LH") and not CHAIN_ON:
            continue
        if ev["kind"] in ("F", "U", "D", "B", "O") and not CB_ON:
            continue
        if ev["kind"] == "O" and not OVL_ON:
            continue
        if ev["kind"] == "TC" and not TCHG_ON:
            continue
        skey = f"{name}|cb5|{ev['key']}"
        if skey in state or ev["end"] < cutoff:
            continue
        tag = box_tag(ev["box"], HBOX.get(name, [])) if "box" in ev else "5m"
        txt = message(name, ev, tag)
        mid = send_chart(name, ev, txt, send)
        if mid:
            state[skey] = now.isoformat()
            sent += 1
            if ev["kind"] == "F":
                new_mids[ev["box"]["firstT"]] = (mid, ev["end"])
            elif ev["kind"] in ("U", "D", "B"):
                new_mids.setdefault("_brk", set()).add(ev["box"]["firstT"])
    if CB_ON:
        try:
            sent += _lifecycle(name, state, now, send, edit, new_mids)
        except Exception as e:
            print(f"{name} con box live update error {e}")
    if CB_ON and H1_ALERTS:
        try:
            sent += _h1_alerts(name, closed, state, now, send)
        except Exception as e:
            print(f"{name} 1h box alert error {e}")
    print(f"{name} 5m con box / HL-LH: {sum(e['kind'] == 'F' for e in events)} boxes, "
          f"{sum(e['kind'] in ('HL', 'LH') for e in events)} HL/LH chain alerts in history, sent {sent}"
          + (f" | {MTF[name]}" if MTF.get(name) else ""))
    try:
        sent += swing30(name, m5, state, now)
    except Exception as e:
        print(f"{name} 30-min swing chart error {e}")
    return sent
