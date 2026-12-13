"""D1 bias + D1 50% -> H4 sham yopiladi -> H1 MSS -> kirish, target D1 high/low.
Rejimlar: live (Telegram signal), backtest, test."""
import os, sys, json
from datetime import timedelta
import pandas as pd
import requests

PAIRS = {"EURUSD": "EURUSD=X", "GBPUSD": "GBPUSD=X", "USDJPY": "USDJPY=X",
         "USDCAD": "USDCAD=X", "USDCHF": "USDCHF=X", "NAS100": "NQ=F", "XAUUSD": "GC=F"}
SPREAD = {"EURUSD": 0.0001, "GBPUSD": 0.00013, "USDJPY": 0.012, "USDCAD": 0.00015,
          "USDCHF": 0.00015, "NAS100": 2.0, "XAUUSD": 0.4}  # taxminiy
NY, TK = "America/New_York", "Asia/Tashkent"
D1_SWING = 2       # D1 swing: chap va o'ngda 2 tadan sham
H1_SWING = 2       # MSS uchun H1 swing
MIN_RR = 1.0       # targetgacha kamida 1R bo'lsin
MAX_DAYS = 20      # SL/TP tegmasa, shuncha kundan keyin yopiladi
STATE = "ict_state.json"
H1 = timedelta(hours=1)

def fetch(symbol, period, interval):
    import yfinance as yf
    df = yf.download(symbol, period=period, interval=interval, progress=False, auto_adjust=False)
    if df.empty:
        raise RuntimeError(f"{symbol} {interval}: ma'lumot kelmadi")
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    return df[["Open", "High", "Low", "Close"]].dropna()

def load_h1(symbol):
    """Indeks: Nyu-York vaqti (tz'siz), faqat yopilgan shamlar."""
    df = fetch(symbol, "720d", "1h")
    df.index = df.index.tz_convert(NY).tz_localize(None)
    now = pd.Timestamp.now(tz=NY).tz_localize(None)
    return df[df.index + H1 <= now]

def d1_levels(d):
    """Yopilgan D1 shamlar bo'yicha: (bias, 50% daraja, target = D1 low yoki high)."""
    H, L, C, n = d.High.values, d.Low.values, d.Close.values, D1_SWING
    bias, sh, sl = 0, None, None
    for i in range(2 * n, len(d)):
        j = i - n
        if H[j] == H[j - n:i + 1].max():
            sh = j
        if L[j] == L[j - n:i + 1].min():
            sl = j
        if sh is not None and C[i] > H[sh]:
            bias = 1
        elif sl is not None and C[i] < L[sl]:
            bias = -1
    if bias == 0 or sh is None or sl is None:
        return 0, None, None
    if bias == 1:
        lo, hi = L[sl], H[sl:].max()
        return bias, (hi + lo) / 2, hi
    hi, lo = H[sh], L[sh:].min()
    return bias, (hi + lo) / 2, lo

def h4_end(t):
    """t turgan H4 shamning yopilish vaqti (H4 NY 17:00 dan boshlanadi)."""
    s = t + timedelta(hours=7)
    return s.floor("4h") + timedelta(hours=4) - timedelta(hours=7)

def outcome(after, side, entry, stop, tp, start):
    sign = 1 if side == "BUY" else -1
    limit = start + timedelta(days=MAX_DAYS)
    for t, c in after.iterrows():
        if t >= limit:
            return sign * (c.Open - entry) / abs(entry - stop), t
        # bitta shamda ikkalasi tegsa, SL deb olinadi
        if (c.Low <= stop) if sign == 1 else (c.High >= stop):
            return -1.0, t
        if (c.High >= tp) if sign == 1 else (c.Low <= tp):
            return abs(tp - entry) / abs(entry - stop), t
    return None, None      # hali ochiq

def signals(df, d1):
    H, L, C, T = df.High.values, df.Low.values, df.Close.values, df.index
    n = H1_SWING
    cache, out = {}, []
    sh = sl = None
    setup = None            # D1 50% ga yetgan pullback
    busy_until = T[0]
    for i in range(2 * n, len(df)):
        j = i - n
        if H[j] == H[j - n:i + 1].max():
            sh = H[j]
        if L[j] == L[j - n:i + 1].min():
            sl = L[j]
        day = (T[i] + timedelta(hours=7)).date()     # savdo kuni 17:00 NY da almashadi
        if day not in cache:
            cache[day] = d1_levels(d1[d1.index.date < day])
        bias, eq, target = cache[day]
        if bias == 0:
            setup = None
            continue
        if setup and setup["bias"] != bias:
            setup = None
        if setup is None:
            touched = (C[i-1] < eq <= H[i]) if bias == -1 else (C[i-1] > eq >= L[i])
            if touched:
                setup = dict(bias=bias, ready=h4_end(T[i]), extreme=H[i] if bias == -1 else L[i])
            continue
        setup["extreme"] = max(setup["extreme"], H[i]) if bias == -1 else min(setup["extreme"], L[i])
        close_time = T[i] + H1
        if close_time <= setup["ready"] or close_time <= busy_until:
            continue
        mss = (sl is not None and C[i] < sl) if bias == -1 else (sh is not None and C[i] > sh)
        if not mss:
            continue
        side = "SELL" if bias == -1 else "BUY"
        entry, stop = C[i], setup["extreme"]
        setup = None
        if (stop - entry) * bias >= 0 or (target - entry) * bias < MIN_RR * abs(entry - stop):
            continue
        R, end = outcome(df.iloc[i + 1:], side, entry, stop, target, close_time)
        busy_until = pd.Timestamp.max if R is None else end   # bir juftlikda bitta savdo
        out.append(dict(time=close_time, side=side, entry=entry, sl=stop, tp=target,
                        R=None if R is None else round(R, 2)))
    return out

def send(text):
    r = requests.post(f"https://api.telegram.org/bot{os.environ['TG_TOKEN']}/sendMessage",
                      data={"chat_id": os.environ["TG_CHAT_ID"], "text": text}, timeout=20)
    if not r.ok:  # tokenni logga chiqarmaslik uchun
        raise RuntimeError(f"Telegram xatosi: {r.status_code} {r.text}")

def live():
    sent = json.load(open(STATE)) if os.path.exists(STATE) else []
    now = pd.Timestamp.now(tz=NY).tz_localize(None)
    for name, sym in PAIRS.items():
        for s in signals(load_h1(sym), fetch(sym, "5y", "1d")):
            key = f"{name}|{s['time']}"
            if key in sent or s["R"] is not None or now - s["time"] > timedelta(hours=3):
                continue
            f = ".2f" if name in ("XAUUSD", "NAS100") else ".3f" if name == "USDJPY" else ".5f"
            when = s["time"].tz_localize(NY).tz_convert(TK)
            rr = abs(s["tp"] - s["entry"]) / abs(s["entry"] - s["sl"])
            send(f"{name} {s['side']}\n"
                 f"Signal vaqti: {when:%d.%m %H:%M} Toshkent\n"
                 f"Kirish: {s['entry']:{f}}\nSL: {s['sl']:{f}}\nTP (D1): {s['tp']:{f}}\nRR 1:{rr:.1f}\n"
                 f"D1 bias + D1 50% + H1 MSS")
            sent.append(key)
            json.dump(sent[-200:], open(STATE, "w"))
    json.dump(sent[-200:], open(STATE, "w"))

def line(name, x):
    x = x.sort_values("time")
    eq = x.R.cumsum()
    dd = (eq - eq.cummax().clip(lower=0)).min()
    net = x.R.sum() - (x.pair.map(SPREAD) / (x.entry - x.sl).abs()).sum()
    print(f"{name:8} {len(x):5} {100*(x.R>0).mean():6.1f}% {x.R.sum():+8.2f}R {net:+8.2f}R {dd:8.2f}R")

def backtest():
    trades = []
    for name, sym in PAIRS.items():
        found = [dict(pair=name, **s) for s in signals(load_h1(sym), fetch(sym, "5y", "1d"))
                 if s["R"] is not None]
        print(f"{name}: {len(found)} ta savdo")
        trades += found
    if not trades:
        print("Signal topilmadi"); return
    t = pd.DataFrame(trades)
    t.to_csv("trades.csv", index=False)
    print(f"{t.time.min():%Y-%m-%d} - {t.time.max():%Y-%m-%d}")
    print(f"{'':8} savdo winrate   natija  spread bilan  pasayish")
    for pair, g in t.groupby("pair"):
        line(pair, g)
    line("JAMI", t)
    for y, g in t.groupby(t.time.dt.year):
        line(str(y), g)
    for side, g in t.groupby("side"):
        line(side, g)

if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "live"
    if mode == "test":
        send("Test: ICT bot ishlayapti")
    elif mode == "backtest":
        backtest()
    else:
        live()
