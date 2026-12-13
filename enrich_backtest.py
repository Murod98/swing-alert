"""
enrich_backtest.py - backtest_signals.csv dagi order flow ustunlarini Databento bitimlaridan to'ldiradi
va yutgan/yutqazgan savdolarni solishtiradi.

Ishga tushirish (o'z kompyuteringda):
  pip install databento pandas numpy
  Windows (cmd):  set DATABENTO_API_KEY=db-xxxxxxxx
  Linux/Mac:      export DATABENTO_API_KEY=db-xxxxxxxx
  python enrich_backtest.py backtest_signals.csv

Natija: backtest_signals_flow.csv (to'ldirilgan) va oxirida konsolda solishtirma jadval.
Skript avval JAMI narxni hisoblab ko'rsatadi va tasdiq so'raydi (MAX_BUDGET dan oshsa to'xtaydi).

Ustunlar ta'rifi (hammasi SIGNAL TOMONIGA nisbatan: musbat = signal foydasiga):
  entry_delta   : entry dan oldingi oxirgi yopilgan M15 shamning delta si (kontraktlarda)
  flow          : oxirgi 1 soat (4 ta M15) delta / hajm (-1..+1)
  cvd_div       : 1 = oxirgi 1 soatda narx yangi ekstremum qildi, CVD qilmadi (divergensiya)
  absorb        : 1 = oxirgi sham: hajm >=1.3x, diapazon kichik, delta signalga TESKARI (so'rildi)
  footprint     : oxirgi shamdagi signal tomonidagi ketma-ket (stacked) diagonal imbalance darajalari soni (3:1)
  sust_qaytish  : 1 = qaytish (pullback) paytida hajm so'ndi: oxirgi 2 sham hajmi < 0.8x oldingi 4 sham o'rtachasi
Ta'riflarni o'zgartirish mumkin, chegaralar pastdagi SOZLAMALAR da.
"""
import os
import sys

import numpy as np
import pandas as pd

# ===================== SOZLAMALAR =====================
DATASET = "GLBX.MDP3"
# belgi -> (Databento simvol, yo'nalish ishorasi, tick o'lchami)
FUT = {
    "NAS100": ("NQ.v.0", 1, 0.25),
    "XAUUSD": ("GC.v.0", 1, 0.10),
    "EURUSD": ("6E.v.0", 1, 0.00005),
    "GBPUSD": ("6B.v.0", 1, 0.0001),
    "USDCAD": ("6C.v.0", -1, 0.00005),     # teskari kotirovka
    "USDJPY": ("6J.v.0", -1, 0.0000005),   # teskari kotirovka
}
LOOKBACK_BARS = 12      # entry dan oldin nechta M15 sham (3 soat)
VOL_MULT = 1.3
IMB_RATIO = 3.0         # diagonal imbalance nisbati
IMB_MIN_VOL = 3         # imbalance hisoblanishi uchun minimal hajm (kontrakt)
STACK_MIN = 3           # "stacked" uchun ketma-ket darajalar soni
MAX_BUDGET = 15.0       # jami narx shundan oshsa to'xtaydi ($)
TZ_LOCAL = "Asia/Tashkent"
# =======================================================


def prep(df):
    ts = df["ts_event"] if "ts_event" in df.columns else df.index.to_series()
    idx = pd.DatetimeIndex(ts)
    idx = idx.tz_localize("UTC") if idx.tz is None else idx.tz_convert("UTC")
    size = df["size"].astype(float).values
    side = df["side"].astype(str).values
    signed = np.where(side == "B", size, np.where(side == "A", -size, 0.0))
    out = pd.DataFrame({"price": df["price"].astype(float).values, "size": size,
                        "signed": signed, "side": side}, index=idx)
    return out.sort_index()


def make_bars(tr):
    g = tr.resample("15min")
    bars = pd.DataFrame({
        "open": g["price"].first(), "high": g["price"].max(), "low": g["price"].min(),
        "close": g["price"].last(), "vol": g["size"].sum(), "delta": g["signed"].sum(),
    })
    return bars.dropna(subset=["open"])


def stacked_imbalance(tr_bar, tick, sign):
    """Signal tomonidagi eng uzun ketma-ket diagonal imbalance qatori uzunligi."""
    if tr_bar.empty:
        return 0
    lvl = np.round(tr_bar["price"].values / tick).astype(np.int64)
    buy = pd.Series(np.where(tr_bar["side"].values == "B", tr_bar["size"].values, 0.0)).groupby(lvl).sum()
    sell = pd.Series(np.where(tr_bar["side"].values == "A", tr_bar["size"].values, 0.0)).groupby(lvl).sum()
    flags = set()
    for L in buy.index.union(sell.index):
        if sign > 0:   # xaridor imbalance: ask[L] vs bid[L-1]
            a, b = buy.get(L, 0.0), sell.get(L - 1, 0.0)
        else:          # sotuvchi imbalance: bid[L] vs ask[L+1]
            a, b = sell.get(L, 0.0), buy.get(L + 1, 0.0)
        if a >= IMB_MIN_VOL and a >= IMB_RATIO * max(b, 1.0):
            flags.add(int(L))
    best = run = 0
    for L in sorted(flags):
        run = run + 1 if (L - 1) in flags else 1
        best = max(best, run)
    return best


def features(tr, entry_utc, sign, tick):
    """tr: prep() natijasi. Qaytadi dict yoki None."""
    cut = entry_utc.floor("15min")                   # shu vaqtgacha yopilgan shamlar
    t0 = cut - pd.Timedelta(minutes=15 * LOOKBACK_BARS)
    tr = tr[(tr.index >= t0) & (tr.index < cut)]
    if tr.empty:
        return None
    bars = make_bars(tr)
    full = pd.date_range(t0, cut - pd.Timedelta(minutes=15), freq="15min", tz="UTC")
    bars = bars.reindex(full)
    if bars["vol"].fillna(0).iloc[-1] <= 0 or bars["vol"].notna().sum() < 8:
        return None
    last = bars.iloc[-1]
    prev = bars.iloc[:-1].dropna()

    entry_delta = sign * float(last["delta"])

    r4 = bars.iloc[-4:].dropna()
    flow = sign * float(r4["delta"].sum()) / float(r4["vol"].sum()) if r4["vol"].sum() > 0 else 0.0

    cvd = bars["delta"].fillna(0).cumsum()
    rec, pri = bars.iloc[-4:], bars.iloc[-8:-4]
    crec, cpri = cvd.iloc[-4:], cvd.iloc[-8:-4]
    if sign > 0:
        div = rec["low"].min() < pri["low"].min() and crec.min() > cpri.min()
    else:
        div = rec["high"].max() > pri["high"].max() and crec.max() < cpri.max()

    base_vol = prev["vol"].iloc[-8:].mean()
    rng = (prev["high"] - prev["low"]).iloc[-8:]
    last_rng = float(last["high"] - last["low"])
    absorb = bool(last["vol"] >= VOL_MULT * base_vol and last_rng <= rng.median()
                  and sign * float(last["delta"]) < 0)

    last_tr = tr[tr.index >= cut - pd.Timedelta(minutes=15)]
    fp = stacked_imbalance(last_tr, tick, sign)

    v2 = bars["vol"].iloc[-2:].mean()
    v4 = bars["vol"].iloc[-6:-2].mean()
    sust = bool(v4 > 0 and v2 < 0.8 * v4)

    return dict(entry_delta=round(entry_delta), flow=round(flow, 3), cvd_div=int(div),
                absorb=int(absorb), footprint=int(fp), sust_qaytish=int(sust),
                vol_ratio=round(float(last["vol"] / base_vol), 2) if base_vol > 0 else np.nan)


def summarize(df):
    """Har belgi uchun: belgi bor/yo'q bo'lganda savdolar soni, o'rtacha R va yutuq %."""
    rules = {
        "entry_delta > 0 (delta signal tomonda)": df["entry_delta"] > 0,
        "flow > +5% (1 soatlik delta signal tomonda)": df["flow"] > 0.05,
        "cvd_div = 1 (CVD divergensiya)": df["cvd_div"] == 1,
        "absorb = 1 (so'rilish)": df["absorb"] == 1,
        "footprint >= 3 (stacked imbalance)": df["footprint"] >= 3,
        "sust_qaytish = 1 (qaytishda hajm so'ngan)": df["sust_qaytish"] == 1,
        "vol_ratio >= 1.3 (oxirgi sham hajmi baland)": df["vol_ratio"] >= 1.3,
    }
    rows = []
    for name, mask in rules.items():
        for flag, m in (("HA", mask), ("YO'Q", ~mask)):
            sub = df[m]
            for rc in ("R_LL", "R_2R"):
                s = sub[rc].dropna()
                rows.append(dict(belgi=name, qiymat=flag, R=rc, n=len(s),
                                 jami_R=round(s.sum(), 2),
                                 o_rtacha=round(s.mean(), 2) if len(s) else np.nan,
                                 yutuq_pct=round((s > 0).mean() * 100) if len(s) else np.nan))
    out = pd.DataFrame(rows)
    return out.pivot_table(index=["belgi", "qiymat"], columns="R",
                           values=["n", "jami_R", "yutuq_pct"], aggfunc="first")


def main(path):
    key = os.environ.get("DATABENTO_API_KEY")
    if not key:
        sys.exit("DATABENTO_API_KEY o'rnatilmagan (faylning boshidagi ko'rsatmaga qara)")
    import databento as db
    client = db.Historical(key)

    df = pd.read_csv(path)
    local = pd.to_datetime(df["toshkent_vaqti"], format="%d.%m.%Y %H:%M")
    df["utc"] = local.dt.tz_localize(TZ_LOCAL).dt.tz_convert("UTC")

    jobs = []
    total = 0.0
    for i, r in df.iterrows():
        if r["sym"] not in FUT:
            print(f"#{i} {r['sym']}: noma'lum belgi, o'tkazildi")
            continue
        symbol, inv, tick = FUT[r["sym"]]
        sign = (1 if r["side"] == "BUY" else -1) * inv
        end = r["utc"].floor("15min")
        start = end - pd.Timedelta(minutes=15 * LOOKBACK_BARS)
        kw = dict(dataset=DATASET, symbols=symbol, stype_in="continuous", schema="trades",
                  start=start.to_pydatetime(), end=end.to_pydatetime())
        cost = client.metadata.get_cost(**kw)
        total += cost
        jobs.append((i, kw, sign, tick, r["utc"]))
    print(f"\nSignallar: {len(jobs)} ta. JAMI taxminiy narx: ${total:.2f} (limit ${MAX_BUDGET})")
    if total > MAX_BUDGET:
        sys.exit("Narx limitdan oshdi, to'xtatildi (MAX_BUDGET ni oshirsang bo'ladi).")
    if os.environ.get("AUTO_YES") == "1":
        print("AUTO_YES=1: tasdiqsiz davom etamiz (MAX_BUDGET himoyasi bor)")
    elif input("Davom etamizmi? (y/n): ").strip().lower() != "y":
        sys.exit("Bekor qilindi.")

    cols = ["flow", "cvd_div", "absorb", "footprint", "entry_delta", "sust_qaytish", "vol_ratio"]
    for c in cols:
        df[c] = np.nan
    for i, kw, sign, tick, entry in jobs:
        try:
            tr = prep(client.timeseries.get_range(**kw).to_df())
            f = features(tr, entry, sign, tick)
        except Exception as e:
            print(f"#{i} xato: {e!r}")
            continue
        if f is None:
            print(f"#{i} {df.at[i, 'sym']}: ma'lumot yetarli emas")
            continue
        for k, v in f.items():
            df.at[i, k] = v
        print(f"#{i} {df.at[i, 'sym']} {df.at[i, 'side']}: {f}")

    out_path = path.replace(".csv", "_flow.csv")
    df.drop(columns=["utc"]).to_csv(out_path, index=False)
    print(f"\nSaqlandi: {out_path}\n")

    ok = df.dropna(subset=["entry_delta"])
    print(f"To'ldirilgan savdolar: {len(ok)} / {len(df)}\n")
    pd.set_option("display.width", 200)
    pd.set_option("display.max_colwidth", 60)
    print(summarize(ok).to_string())
    print("\nEslatma: har guruhda savdolar kam, natijani qat'iy xulosa emas, ishora deb qara.")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "backtest_signals.csv")
