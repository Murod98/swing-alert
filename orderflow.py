"""
orderflow.py - M15 MSS paytida CME fyuchers bitimlaridan (Databento) hajm va delta sifatini tekshiradi.

Xavfsiz ishlaydi: kalit yo'q, kutubxona yo'q, ma'lumot kechikkan yoki xato bo'lsa
analyze() None qaytaradi va bot oldingidek (order flow qatorisiz) davom etadi.

GitHub Actions: `pip install databento` va secret DATABENTO_API_KEY kerak.
"""
import os

import pandas as pd

# ===================== SOZLAMALAR =====================
DATASET = "GLBX.MDP3"
# bot belgisi -> (Databento continuous simvol, yo'nalish ishorasi)
# USDCAD va USDJPY: fyuchers (6C, 6J) teskari kotirovka, shuning uchun ishora -1
FUT = {
    "NAS100": ("NQ.v.0", 1),
    "XAUUSD": ("GC.v.0", 1),
    "EURUSD": ("6E.v.0", 1),
    "GBPUSD": ("6B.v.0", 1),
    "USDCAD": ("6C.v.0", -1),
    "USDJPY": ("6J.v.0", -1),
}
BASE_BARS = 20           # hajm o'rtachasi uchun oldingi M15 shamlar soni
VOL_MULT = 1.3           # MSS shami hajmi o'rtachadan necha marta ko'p bo'lsa "yuqori"
DELTA_MIN_IMB = 0.05     # oyoq (sweep->MSS) delta / hajm kamida shuncha bo'lsa "tasdiq" (5%)
MAX_FETCH_HOURS = 14     # bitta so'rovda eng ko'pi bilan necha soatlik bitim
COST_CAP = 0.40          # bitta so'rov narxi shundan oshsa so'ralmaydi ($)
COST_CAP_BY_SYM = {"NAS100": 1.00}   # NQ og'ir (oyiga ~$17.4), shuning uchun yuqoriroq chegara
# narx qadami (footprint darajalari uchun)
TICK = {"NAS100": 0.25, "XAUUSD": 0.1, "EURUSD": 0.00005, "GBPUSD": 0.0001,
        "USDCAD": 0.00005, "USDJPY": 0.0000005}
ABS_PART = 0.25          # sweep shamining chekka qismi (25%)
ABS_MIN_VOL = 0.20       # shu qismda sham hajmining kamida 20% i bo'lsa
ABS_MIN_IMB = 0.10       # va qarshi tomon agressiyasi kamida 10% bo'lsa -> absorbsiya
FP_RATIO = 3.0           # footprint: diagonal imbalans necha barobar
FP_STACK = 3             # ketma-ket nechta daraja
QUIET_MULT = 0.7         # qaytishdagi o'rtacha M15 hajm MSS shami hajmining shu qismidan kam bo'lsa "sust"
MAX_LAG_MIN = 3          # Databento ma'lumoti MSS shami yopilishidan shuncha daqiqadan ko'p orqada bo'lsa o'tkazib yuboriladi
# =======================================================


def _client():
    key = os.getenv("DATABENTO_API_KEY")
    if not key:
        return None
    try:
        import databento as db
    except Exception as e:
        print("orderflow: databento o'rnatilmagan:", repr(e))
        return None
    return db.Historical(key)


def _prep(df):
    """Databento trades -> index UTC vaqt, ustunlar: size, signed (buy +, sell -)."""
    if df is None or len(df) == 0:
        return None
    ts = df["ts_event"] if "ts_event" in df.columns else df.index.to_series()
    idx = pd.DatetimeIndex(ts)
    idx = idx.tz_localize("UTC") if idx.tz is None else idx.tz_convert("UTC")
    size = df["size"].astype(float).values
    side = df["side"].astype(str).values
    signed = pd.Series(size, index=idx).where(side == "B", 0.0) \
        - pd.Series(size, index=idx).where(side == "A", 0.0)
    out = pd.DataFrame({"size": size, "signed": signed.values}, index=idx)
    if "price" in df.columns:
        out["price"] = df["price"].astype(float).values
    return out.sort_index(kind="stable")


def _bar(tr, start):
    """start dan boshlanadigan M15 sham ichidagi bitimlar."""
    return tr[(tr.index >= start) & (tr.index < start + pd.Timedelta(minutes=15))]


def cvd_divergence(tr, t_swing, t_sweep, d):
    """d=+1: narx sweep qilgan tubda CVD oldingi tubdagidan yuqori bo'lsa True (d=-1: teskari).
    Ikki ekstremum narxi ham fyuchers bitimlaridan olinadi."""
    a, b = _bar(tr, t_swing), _bar(tr, t_sweep)
    if a.empty or b.empty:
        return None
    ia = int((d * a.price.values).argmin())
    ib = int((d * b.price.values).argmin())
    if not d * b.price.values[ib] < d * a.price.values[ia]:
        return False             # fyuchersda yangi ekstremum bo'lmagan
    ta, tb = a.index[ia], b.index[ib]
    between = float(tr.signed[(tr.index > ta) & (tr.index <= tb)].sum())
    return d * between > 0


def absorption(tr, t_sweep, d):
    """Sweep shamining chekkasida qarshi tomon agressiv urdi, lekin narx o'tolmay qaytdi."""
    b = _bar(tr, t_sweep)
    if b.empty:
        return None
    lo, hi = float(b.price.min()), float(b.price.max())
    if hi <= lo:
        return False
    pos = (b.price - lo) / (hi - lo)
    if d < 0:
        pos = 1 - pos            # 0 = sweep ekstremumi
    edge = b[pos <= ABS_PART]
    vol = float(edge["size"].sum())
    if vol < ABS_MIN_VOL * float(b["size"].sum()):
        return False
    against = -d * float(edge.signed.sum()) / vol
    return bool(against >= ABS_MIN_IMB and pos.iloc[-1] >= 0.5)


def stacked_imbalance(tr, t_mss, d, tick):
    """MSS shami footprintida d tomonga ketma-ket diagonal imbalanslar soni (eng uzun qator)."""
    b = _bar(tr, t_mss)
    if b.empty:
        return 0
    lvl = (b.price / tick).round().astype("int64")
    buy = b.signed.clip(lower=0).groupby(lvl).sum()
    sell = (-b.signed).clip(lower=0).groupby(lvl).sum()
    levels = range(int(lvl.min()), int(lvl.max()) + 1)
    buy, sell = buy.reindex(levels, fill_value=0.0), sell.reindex(levels, fill_value=0.0)
    # bull: p dagi xarid va p-1 dagi sotuv; bear: p dagi sotuv va p+1 dagi xarid
    main, other = (buy, sell.shift(1)) if d > 0 else (sell, buy.shift(-1))
    floor = 0.5 * float(b["size"].sum()) / len(levels)      # mayda darajalar hisobga olinmaydi
    hit = (main >= FP_RATIO * other) & (main >= floor) & (main > 0) & other.notna()
    best = run = 0
    for x in hit.values:
        run = run + 1 if x else 0
        best = max(best, run)
    return int(best)


def compute(tr, t_leg_start, t_mss_start, sign):
    """
    tr: _prep() natijasi. t_leg_start: sweep shami boshlanishi, t_mss_start: MSS shami boshlanishi (UTC).
    sign: +1 (bull, delta musbat kerak) yoki -1 (bear / teskari kotirovka).
    Qaytadi dict yoki None.
    """
    t_end = t_mss_start + pd.Timedelta(minutes=15)
    bars = tr.resample("15min").agg({"size": "sum", "signed": "sum"})
    full = pd.date_range(t_mss_start - pd.Timedelta(minutes=15 * BASE_BARS),
                         t_mss_start, freq="15min", tz="UTC")
    bars = bars.reindex(full, fill_value=0.0)

    if t_mss_start not in bars.index:
        return None
    mss_vol = float(bars.loc[t_mss_start, "size"])
    mss_delta = float(bars.loc[t_mss_start, "signed"])
    base = bars["size"].iloc[:-1]
    base = base[base > 0]
    if mss_vol <= 0 or len(base) < 5:
        return None
    vol_ratio = mss_vol / float(base.mean())

    leg = tr[(tr.index >= t_leg_start) & (tr.index < t_end)]
    leg_vol = float(leg["size"].sum())
    if leg_vol <= 0:
        return None
    leg_delta = float(leg["signed"].sum())
    imb = leg_delta / leg_vol

    checks = {
        "delta": (sign * imb) >= DELTA_MIN_IMB,
        "mss_delta": (sign * mss_delta) > 0,
        "vol": vol_ratio >= VOL_MULT,
    }
    score = sum(checks.values())
    return dict(leg_delta=leg_delta, leg_vol=leg_vol, imb=imb, mss_delta=mss_delta,
                mss_vol=mss_vol, vol_ratio=vol_ratio, checks=checks, score=score)


def _fetch(client, sym, start, end):
    """Bitimlar (narx chegarasi bilan). Qaytadi (tr, narx) yoki (None, 0)."""
    kw = dict(dataset=DATASET, symbols=FUT[sym][0], stype_in="continuous",
              schema="trades", start=start.to_pydatetime(), end=end.to_pydatetime())
    cost = client.metadata.get_cost(**kw)
    cap = COST_CAP_BY_SYM.get(sym, COST_CAP)
    if cost > cap:
        print(f"  orderflow {sym}: narx ${cost:.2f} > ${cap}, so'rov bekor")
        return None, 0.0
    tr = _prep(client.timeseries.get_range(**kw).to_df())
    if tr is None:
        print(f"  orderflow {sym}: bitim yo'q")
    return tr, float(cost)


def _available(client):
    avail = pd.Timestamp(client.metadata.get_dataset_range(dataset=DATASET)["end"])
    return avail.tz_localize("UTC") if avail.tzinfo is None else avail.tz_convert("UTC")


def analyze_entry(sym, kind, mss_ts, mss_vol, now):
    """Narx entry zonaga qaytganda: reaksiya deltasi va qaytish hajmi. Qaytadi dict yoki None."""
    try:
        if sym not in FUT:
            return None
        client = _client()
        if client is None:
            return None
        d = (1 if kind == "bull" else -1) * FUT[sym][1]
        avail = _available(client)
        if avail < now - pd.Timedelta(minutes=MAX_LAG_MIN):
            return dict(lag=True)
        end = min(now, avail)
        after_mss = pd.Timestamp(mss_ts) + pd.Timedelta(minutes=15)
        start = max(min(after_mss, end - pd.Timedelta(minutes=15)),
                    end - pd.Timedelta(hours=MAX_FETCH_HOURS))
        tr, cost = _fetch(client, sym, start, end)
        if tr is None:
            return None
        last = tr[tr.index >= end - pd.Timedelta(minutes=15)]
        vol = float(last["size"].sum())
        delta = float(last.signed.sum())
        back = tr[tr.index >= after_mss]
        quiet = None
        if mss_vol and len(back):
            bars = back["size"].resample("15min").sum()
            minutes = max((end - after_mss).total_seconds() / 60, 1)
            per_bar = float(bars.sum()) / max(minutes / 15, 1)
            quiet = bool(per_bar < QUIET_MULT * mss_vol)
        return dict(entry_delta=delta, entry_ok=None if vol <= 0 else bool(d * delta > 0),
                    quiet=quiet, cost=cost)
    except Exception as e:
        print(f"  orderflow entry {sym} xato:", repr(e))
        return None


def format_entry_line(flow):
    if not flow:
        return ""
    if flow.get("lag"):
        return "\n📊 Order flow (entry): Databento ma'lumoti kechikkan, tekshirilmadi"
    return ("\n📊 Order flow (entry, oxirgi 15 daqiqa):\n"
            f"  {_mark(flow['entry_ok'])} Reaksiya deltasi: {_k(flow['entry_delta'])}\n"
            f"  {_mark(flow['quiet'])} Qaytish sust hajmda")


def analyze(sym, m15c, res, kind, now):
    """
    m15c: yopilgan M15 shamlar (UTC index). res: check_mss() natijasi (L, m indekslari bor).
    kind: 'bull' | 'bear'. Qaytadi dict yoki None.
    """
    try:
        if sym not in FUT:
            return None
        client = _client()
        if client is None:
            return None
        inv = FUT[sym][1]
        sign = (1 if kind == "bull" else -1) * inv

        t_leg = pd.Timestamp(m15c.index[res["L"]])
        t_mss = pd.Timestamp(m15c.index[res["m"]])
        t_end = t_mss + pd.Timedelta(minutes=15)
        t_start = min(t_leg, t_mss - pd.Timedelta(minutes=15 * (BASE_BARS + 1)))
        t_sk = pd.Timestamp(m15c.index[res["sk"]])
        t_start = min(t_start, t_sk)
        t_start = max(t_start, t_end - pd.Timedelta(hours=MAX_FETCH_HOURS))
        t_sweep = pd.Timestamp(m15c.index[res["L"]])
        if t_leg < t_start:
            t_leg = t_start

        # Databento ma'lumoti qayergacha yetib kelgan
        rng = client.metadata.get_dataset_range(dataset=DATASET)
        avail = pd.Timestamp(rng["end"])
        avail = avail.tz_localize("UTC") if avail.tzinfo is None else avail.tz_convert("UTC")
        if avail < t_end - pd.Timedelta(minutes=MAX_LAG_MIN):
            print(f"  orderflow {sym}: Databento kechikkan (mavjud: {avail}, kerak: {t_end})")
            return dict(lag=True)
        t_req_end = min(t_end, avail)

        tr, cost = _fetch(client, sym, t_start, t_req_end)
        if tr is None:
            return None
        out = compute(tr, t_leg, t_mss, sign)
        if out:
            out["cost"] = cost
            out["cvd_div"] = cvd_divergence(tr, t_sk, t_sweep, sign) if t_sk >= t_start else None
            out["absorb"] = absorption(tr, t_sweep, sign) if t_sweep >= t_start else None
            out["stack"] = stacked_imbalance(tr, t_mss, sign, TICK[sym])
            out["footprint"] = out["stack"] >= FP_STACK
        return out
    except Exception as e:
        print(f"  orderflow {sym} xato:", repr(e))
        return None


def _k(x):
    a = abs(x)
    s = f"{a / 1000:.1f}K" if a >= 1000 else f"{a:.0f}"
    return ("+" if x >= 0 else "-") + s


def _mark(ok):
    return "➖" if ok is None else ("✅" if ok else "❌")


def format_line(flow):
    """Alert xabariga qo'shiladigan qator ('' bo'lsa hech narsa qo'shilmaydi)."""
    if not flow:
        return ""
    if flow.get("lag"):
        return "\n📊 Order flow: Databento ma'lumoti kechikkan, tekshirilmadi"
    c = flow["checks"]
    mark = _mark
    label = {3: "KUCHLI 🔥", 2: "O'RTACHA", 1: "ZAIF ⚠️", 0: "ZAIF ⚠️"}[flow["score"]]
    return (f"\n📊 Order flow (CME): {flow['score']}/3 {label}\n"
            f"  {mark(c['delta'])} Delta (sweep→MSS): {_k(flow['leg_delta'])} ({flow['imb'] * 100:+.0f}%)\n"
            f"  {mark(c['mss_delta'])} MSS sham delta: {_k(flow['mss_delta'])}\n"
            f"  {mark(c['vol'])} MSS hajm: {flow['vol_ratio']:.1f}x o'rtacha\n"
            f"  {mark(flow.get('cvd_div'))} CVD divergensiya\n"
            f"  {mark(flow.get('absorb'))} Absorbsiya (sweep)\n"
            f"  {mark(flow.get('footprint'))} Footprint: {flow.get('stack', 0)} ketma-ket imbalans")


def log_row(sym, kind, ts, flow):
    """state.json ga yoziladigan qator (keyin signal natijalari bilan solishtirish uchun)."""
    row = dict(sym=sym, kind=kind, ts=pd.Timestamp(ts).isoformat())
    if flow and not flow.get("lag"):
        row.update(score=flow["score"], imb=round(flow["imb"], 3),
                   mss_delta=round(flow["mss_delta"]), vol_ratio=round(flow["vol_ratio"], 2),
                   cvd_div=flow.get("cvd_div"), absorb=flow.get("absorb"), stack=flow.get("stack"))
    else:
        row.update(score=None)
    return row
