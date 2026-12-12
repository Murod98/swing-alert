"""
Backtest: swing_alert.py qoidalarini o'zgartirmasdan tarixda "jonli" ishlatadi.
Har 15 daqiqada bot ishga tushgandek, faqat o'sha paytgacha bo'lgan ma'lumot beriladi.
Ma'lumot: Databento CME fyuchers (1 daqiqalik). Natija: Telegram + backtest_signals.csv
"""
import os
import re

import numpy as np
import pandas as pd
import requests

import swing_alert as bot
import orderflow

# ===================== SOZLAMALAR =====================
TEST_START = pd.Timestamp("2026-10-01", tz="Asia/Tashkent")
TEST_END = pd.Timestamp("2026-12-01", tz="Asia/Tashkent")
WARMUP_START = pd.Timestamp("2026-09-15", tz="UTC")     # bot holati "qizib olishi" uchun
HIST_START = "2026-03-01"                               # H4 trend/zona tarixi
DATA_END = "2026-12-09"                                 # noyabr oxiridagi savdolar yopilishi uchun
MAX_HOLD_DAYS = 5                                       # stop/target bo'lmasa shu muddatda yopiladi
DATA_CAP = float(os.getenv("DATA_CAP", "30"))           # narx tarixi uchun eng ko'p $
FLOW_BUDGET = float(os.getenv("FLOW_BUDGET", "20"))     # order flow uchun jami eng ko'p $
# =======================================================

INVERT = {"USDJPY", "USDCAD"}
FILTERS = {"cvd_div": "CVD divergensiya", "absorb": "Absorbsiya", "footprint": "Footprint",
           "entry_delta": "Entry deltasi", "sust_qaytish": "Sust qaytish"}
AGG = {"o": "first", "h": "max", "l": "min", "c": "last"}


def load_data():
    """{sym: 1 daqiqalik DataFrame (o,h,l,c), UTC}"""
    import databento as db
    client = db.Historical(os.environ["DATABENTO_API_KEY"])
    kws = {s: dict(dataset=orderflow.DATASET, symbols=f, stype_in="continuous",
                   schema="ohlcv-1m", start=HIST_START, end=DATA_END)
           for s, (f, _) in orderflow.FUT.items()}
    total = sum(client.metadata.get_cost(**kw) for kw in kws.values())
    print(f"Narx tarixi: ${total:.2f}")
    if total > DATA_CAP:
        raise SystemExit(f"Narx tarixi ${total:.2f} > DATA_CAP ${DATA_CAP}. Rozi bo'lsangiz DATA_CAP ni oshiring.")
    out = {}
    for sym, kw in kws.items():
        d = client.timeseries.get_range(**kw).to_df()
        d = d[["open", "high", "low", "close"]].astype(float)
        d.columns = ["o", "h", "l", "c"]
        out[sym] = prepare(sym, d)
    return out


def prepare(sym, d):
    d = d.sort_index()
    if sym in INVERT:   # 6J / 6C teskari kotirovka
        d = pd.DataFrame({"o": 1 / d.o, "h": 1 / d.l, "l": 1 / d.h, "c": 1 / d.c}, index=d.index)
    return d


def simulate(data):
    """Botni vaqt bo'ylab yurgizadi, ENTRY signallari ro'yxatini qaytaradi."""
    tickers = {t: s for s, t in bot.PAIRS.items()}
    closed = {s: {"1h": d.resample("1h").agg(AGG).dropna(),
                  "15m": d.resample("15min").agg(AGG).dropna()} for s, d in data.items()}
    ctx = {"now": None, "sym": None, "chart": None, "spent": 0.0}
    signals, flows, cache = [], {}, {}

    def dl(ticker, interval, period):
        sym = ctx["sym"] = tickers[ticker]
        now = ctx["now"]
        delta = pd.Timedelta(hours=1) if interval == "1h" else pd.Timedelta(minutes=15)
        start = now.floor(delta)            # shakllanayotgan sham boshi
        full = closed[sym][interval]
        part = full.iloc[full.index.searchsorted(now - pd.Timedelta(days=int(period[:-1]))):
                         full.index.searchsorted(start)]
        m1 = data[sym]
        live = m1.iloc[m1.index.searchsorted(start):m1.index.searchsorted(now)]
        if len(live):
            row = pd.DataFrame([[live.o.iloc[0], live.h.max(), live.l.min(), live.c.iloc[-1]]],
                               columns=list("ohlc"), index=[start])
            part = pd.concat([part, row])
        return part if len(part) else None

    # og'ir hisoblar faqat yangi H4 sham yopilganda qayta qilinadi
    orig_zones, orig_trend = bot.find_zones, bot.structure_trend

    def cached(name, df, fn):
        key = (name, ctx["sym"])
        stamp = (df.index[-1], len(df))
        if key not in cache or cache[key][0] != stamp:
            cache[key] = (stamp, fn())
        return cache[key][1]

    def make_chart(df, title, zone=None, hlines=(), mark=None, n=70):
        ctx["chart"] = tuple(h[0] for h in hlines)     # (MSS, sweep) - signalni bog'lash uchun
        return None

    def analyze(sym, m15c, res, kind, now):
        flow = None
        in_test = now >= TEST_START - pd.Timedelta(days=4)
        if in_test and ctx["spent"] < FLOW_BUDGET:
            flow = real_analyze(sym, m15c, res, kind, now)
            if flow:
                ctx["spent"] += flow.get("cost", 0.0)
        flows[(sym, res["ref"], res["sweep"])] = flow
        return flow

    def analyze_entry(sym, kind, mss_ts, mss_vol, now):
        flow = None
        if now >= TEST_START and ctx["spent"] < FLOW_BUDGET:
            flow = real_entry(sym, kind, mss_ts, mss_vol, now)
            if flow:
                ctx["spent"] += flow.get("cost", 0.0)
        ctx["entry_flow"] = flow
        return flow

    def num(msg, label):
        m = re.search(label + r": (-?\d+(?:\.\d+)?)", msg)
        return float(m.group(1)) if m else None

    def notify(msg, png=None):
        if msg.startswith("🎯 ENTRY"):
            sym = ctx["sym"]
            flow = flows.get((sym,) + ctx["chart"])
            f, e = flow or {}, ctx.get("entry_flow") or {}
            signals.append(dict(
                time=ctx["now"], sym=sym, side="BUY" if " BUY " in msg else "SELL",
                entry=num(msg, "Narx"),
                stop_m15=num(msg, r"Stop \(sweep ortida, M15\)"),
                stop_h4=num(msg, r"Stop \(H4 zona ortida\)"),
                target=num(msg, r"Target \(keyingi H4 likvidlik\)"),
                flow=f.get("score"),
                cvd_div=f.get("cvd_div"), absorb=f.get("absorb"), footprint=f.get("footprint"),
                entry_delta=e.get("entry_ok"), sust_qaytish=e.get("quiet")))
        return True

    real_analyze, real_entry = orderflow.analyze, orderflow.analyze_entry
    bot.dl, bot.notify, bot.make_chart = dl, notify, make_chart
    bot.send = lambda text: True
    bot.get_news = lambda state, now: []          # o'tgan yangiliklar jadvali yo'q
    bot.heartbeat = lambda *a: None
    bot.find_zones = lambda df, dur=None, now=None: cached("z", df, lambda: orig_zones(df, dur, now))
    bot.structure_trend = lambda df: cached("t", df, lambda: orig_trend(df))
    bot.print = lambda *a, **k: None
    orderflow.analyze, orderflow.analyze_entry = analyze, analyze_entry

    state = dict(alerted=[], trend={}, pending=[], entries=[], fails={}, news={}, news_sent=[])
    offset = pd.Timedelta(minutes=5)
    end = TEST_END.tz_convert("UTC")
    day = None
    for t in pd.date_range(WARMUP_START, end, freq="15min"):
        ctx["now"] = now = t + offset
        if now >= end:
            break
        if now.date() != day:
            day = now.date()
            print(f"{day} signal={len(signals)} flow=${ctx['spent']:.2f}", flush=True)
        # bozor yopiq bo'lsa (dam olish kunlari) o'tkazib yuboramiz
        if not any(len(d.iloc[d.index.searchsorted(now - pd.Timedelta(minutes=30)):
                              d.index.searchsorted(now)]) for d in data.values()):
            continue
        bot.run(state, now)
    orderflow.analyze, orderflow.analyze_entry = real_analyze, real_entry
    if ctx["spent"] >= FLOW_BUDGET:
        print("DIQQAT: FLOW_BUDGET tugadi, keyingi signallarda order flow yo'q")
    return [s for s in signals if TEST_START <= s["time"] < TEST_END]


def outcome(m1, s, stop):
    """(natija, R). Bitta 1m shamda stop ham target ham bo'lsa stop hisoblanadi."""
    buy = s["side"] == "BUY"
    entry, tgt = s["entry"], s["target"]
    d = 1 if buy else -1
    risk = (entry - stop) * d
    if pd.isna(tgt) or (tgt - entry) * d <= 0 or not risk > 0:
        return "target yo'q", np.nan
    seg = m1[(m1.index >= s["time"]) & (m1.index < s["time"] + pd.Timedelta(days=MAX_HOLD_DAYS))]
    if seg.empty:
        return "ma'lumot yo'q", np.nan
    hit_s = (seg.l <= stop).values if buy else (seg.h >= stop).values
    hit_t = (seg.h >= tgt).values if buy else (seg.l <= tgt).values
    i_s = hit_s.argmax() if hit_s.any() else len(seg)
    i_t = hit_t.argmax() if hit_t.any() else len(seg)
    if i_s == i_t == len(seg):
        return "muddat", float((seg.c.iloc[-1] - entry) * d / risk)
    if i_s <= i_t:
        return "stop", -1.0
    return "target", float((tgt - entry) * d / risk)


def stats(df, col):
    r = df[col].dropna()
    if r.empty:
        return "savdo yo'q"
    eq = np.concatenate([[0], r.cumsum().values])
    dd = float((np.maximum.accumulate(eq) - eq).max())
    return (f"{len(r)} ta | yutuq {100 * (r > 0).mean():.0f}% | jami {r.sum():+.1f}R | "
            f"o'rtacha {r.mean():+.2f}R | max DD {dd:.1f}R")


def report(data, signals):
    if not signals:
        return pd.DataFrame(), "Backtest: oktyabr-noyabrda ENTRY signali chiqmadi."
    df = pd.DataFrame(signals).sort_values("time").reset_index(drop=True)
    for k in ("m15", "h4"):
        res = [outcome(data[s["sym"]], s, s["stop_" + k]) for s in df.to_dict("records")]
        df["natija_" + k] = [a for a, _ in res]
        df["R_" + k] = [b for _, b in res]
    local = df.time.dt.tz_convert("Asia/Tashkent")
    df.insert(0, "toshkent_vaqti", local.dt.strftime("%d.%m.%Y %H:%M"))
    month = local.dt.month
    lines = [f"📈 BACKTEST oktyabr-noyabr 2026 | ENTRY signallar: {len(df)}",
             "(spred/komissiya hisobga olinmagan)"]
    for k, title in (("m15", "Stop M15 sweep ortida"), ("h4", "Stop H4 zona ortida")):
        col = "R_" + k
        lines += ["", f"== {title} ==", "Jami: " + stats(df, col),
                  "Oktyabr: " + stats(df[month == 10], col),
                  "Noyabr: " + stats(df[month == 11], col)]
        for sym, g in df.groupby("sym"):
            lines.append(f"  {sym}: " + stats(g, col))
        for score, g in df.groupby(df.flow.fillna(-1)):
            name = "tekshirilmagan" if score < 0 else f"{int(score)}/3"
            lines.append(f"  Order flow {name}: " + stats(g, col))
        for key, title in FILTERS.items():
            for val, word in ((True, "bor"), (False, "yo'q")):
                g = df[df[key] == val]
                if len(g):
                    lines.append(f"  {title} {word}: " + stats(g, col))
    return df.drop(columns="time"), "\n".join(lines)


def deliver(text, path):
    """Faqat birinchi chat ID ga (boshqa obunachilarga bormaydi)."""
    if not bot.TOKEN or not bot.CHAT_IDS:
        return
    api = f"https://api.telegram.org/bot{bot.TOKEN}/"
    cid = bot.CHAT_IDS[0]
    try:
        part = ""
        for line in text.split("\n") + [None]:
            if line is None or len(part) + len(line) > 3900:
                requests.post(api + "sendMessage", json={"chat_id": cid, "text": part}, timeout=30)
                part = ""
            if line is not None:
                part += line + "\n"
        if path:
            with open(path, "rb") as f:
                requests.post(api + "sendDocument", data={"chat_id": cid},
                              files={"document": f}, timeout=60)
    except Exception as e:
        print("Telegram xato:", type(e).__name__)


def main():
    data = load_data()
    df, text = report(data, simulate(data))
    path = None
    if len(df):
        path = "backtest_signals.csv"
        df.to_csv(path, index=False)
    print(text)
    deliver(text, path)


if __name__ == "__main__":
    main()
