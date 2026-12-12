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
    return out.sort_index()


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
        symbol, inv = FUT[sym]
        sign = (1 if kind == "bull" else -1) * inv

        t_leg = pd.Timestamp(m15c.index[res["L"]])
        t_mss = pd.Timestamp(m15c.index[res["m"]])
        t_end = t_mss + pd.Timedelta(minutes=15)
        t_start = min(t_leg, t_mss - pd.Timedelta(minutes=15 * (BASE_BARS + 1)))
        t_start = max(t_start, t_end - pd.Timedelta(hours=MAX_FETCH_HOURS))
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

        kw = dict(dataset=DATASET, symbols=symbol, stype_in="continuous",
                  schema="trades", start=t_start.to_pydatetime(), end=t_req_end.to_pydatetime())
        cost = client.metadata.get_cost(**kw)
        cap = COST_CAP_BY_SYM.get(sym, COST_CAP)
        if cost > cap:
            print(f"  orderflow {sym}: narx ${cost:.2f} > ${cap}, so'rov bekor")
            return None
        df = client.timeseries.get_range(**kw).to_df()
        tr = _prep(df)
        if tr is None:
            print(f"  orderflow {sym}: bitim yo'q")
            return None
        out = compute(tr, t_leg, t_mss, sign)
        if out:
            out["cost"] = float(cost)
        return out
    except Exception as e:
        print(f"  orderflow {sym} xato:", repr(e))
        return None


def _k(x):
    a = abs(x)
    s = f"{a / 1000:.1f}K" if a >= 1000 else f"{a:.0f}"
    return ("+" if x >= 0 else "-") + s


def format_line(flow):
    """Alert xabariga qo'shiladigan qator ('' bo'lsa hech narsa qo'shilmaydi)."""
    if not flow:
        return ""
    if flow.get("lag"):
        return "\n📊 Order flow: Databento ma'lumoti kechikkan, tekshirilmadi"
    c = flow["checks"]
    mark = lambda ok: "✅" if ok else "❌"
    label = {3: "KUCHLI 🔥", 2: "O'RTACHA", 1: "ZAIF ⚠️", 0: "ZAIF ⚠️"}[flow["score"]]
    return (f"\n📊 Order flow (CME): {flow['score']}/3 {label}\n"
            f"  {mark(c['delta'])} Delta (sweep→MSS): {_k(flow['leg_delta'])} ({flow['imb'] * 100:+.0f}%)\n"
            f"  {mark(c['mss_delta'])} MSS sham delta: {_k(flow['mss_delta'])}\n"
            f"  {mark(c['vol'])} MSS hajm: {flow['vol_ratio']:.1f}x o'rtacha")


def log_row(sym, kind, ts, flow):
    """state.json ga yoziladigan qator (keyin signal natijalari bilan solishtirish uchun)."""
    row = dict(sym=sym, kind=kind, ts=pd.Timestamp(ts).isoformat())
    if flow and not flow.get("lag"):
        row.update(score=flow["score"], imb=round(flow["imb"], 3),
                   mss_delta=round(flow["mss_delta"]), vol_ratio=round(flow["vol_ratio"], 2))
    else:
        row.update(score=None)
    return row
