"""ICT daily templates: Telegram alert + backtest (soddalashtirilgan qoidalar)."""
import os, sys, json
from datetime import timedelta
import pandas as pd
import requests

# Juftliklar: nom -> Yahoo Finance belgisi (XAUUSD uchun oltin fyuchersi)
PAIRS = {"EURUSD": "EURUSD=X", "GBPUSD": "GBPUSD=X", "XAUUSD": "GC=F"}
NY, TK = "America/New_York", "Asia/Tashkent"
RR = 2.0      # take profit = 2 x risk
SWING = 3     # MSS: oxirgi 3 ta shamning high/low'i
STATE = "ict_state.json"
HTF_SWING = 2  # D1/H4 swing: chap va o'ngda 2 tadan sham
LIVE_FILTER = ("D1",)   # Telegram signallari filtri: ("D1",), ("H4",) yoki ("D1", "H4")
VARIANTS = {"filtrsiz": (), "D1": ("D1",), "H4": ("H4",), "D1+H4": ("D1", "H4")}

def load(symbol):
    import yfinance as yf
    df = yf.download(symbol, period="60d", interval="15m", progress=False, auto_adjust=False)
    if df.empty:
        raise RuntimeError(f"{symbol}: ma'lumot kelmadi")
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    df = df[["Open", "High", "Low", "Close"]].dropna()
    df.index = df.index.tz_convert(NY)
    # faqat yopilgan shamlar
    return df[df.index + timedelta(minutes=15) <= pd.Timestamp.now(tz=NY)]

def load_d1(symbol):
    import yfinance as yf
    df = yf.download(symbol, period="1y", interval="1d", progress=False, auto_adjust=False)
    if df.empty:
        raise RuntimeError(f"{symbol}: D1 ma'lumot kelmadi")
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    return df[["Open", "High", "Low", "Close"]].dropna()

def load_h4(symbol):
    """H1 dan H4 shamlar yasaydi; shamlar Nyu-York 17:00 dan boshlanadi (TradingView kabi)."""
    import yfinance as yf
    df = yf.download(symbol, period="200d", interval="1h", progress=False, auto_adjust=False)
    if df.empty:
        raise RuntimeError(f"{symbol}: H1 ma'lumot kelmadi")
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    df = df[["Open", "High", "Low", "Close"]].dropna()
    df.index = df.index.tz_convert(NY).tz_localize(None) + timedelta(hours=7)
    h4 = df.resample("4h").agg({"Open": "first", "High": "max", "Low": "min", "Close": "last"}).dropna()
    h4.index = h4.index - timedelta(hours=7)
    return h4

def context(d):
    """Berilgan (yopilgan) shamlar bo'yicha: (bias, 50% daraja)."""
    H, L, C, n = d.High.values, d.Low.values, d.Close.values, HTF_SWING
    bias, sh, sl = 0, None, None            # sh, sl: oxirgi tasdiqlangan swing indekslari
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
        return 0, None
    if bias == 1:      # swing low dan hozirgacha bo'lgan diapazon
        lo, hi = L[sl], H[sl:].max()
    else:              # swing high dan hozirgacha
        hi, lo = H[sh], L[sh:].min()
    return bias, (hi + lo) / 2

def make_filter(frames, d1, h4, day):
    """Faqat signal vaqtigacha yopilgan D1/H4 shamlar ishlatiladi."""
    if not frames:
        return None
    d1_ctx = context(d1[d1.index.date < day]) if "D1" in frames else None
    def ok(side, price, when):
        if d1_ctx is not None and not allowed(side, price, d1_ctx):
            return False
        if "H4" in frames:
            now = when.tz_convert(NY).tz_localize(None)
            closed = h4[h4.index + timedelta(hours=4) <= now]
            if not allowed(side, price, context(closed)):
                return False
        return True
    return ok

def allowed(side, price, ctx):
    bias, eq = ctx
    if side == "BUY":
        return bias == 1 and price < eq
    return bias == -1 and price > eq

def days(df):
    # savdo kuni 20:00 NY (Osiyo) dan boshlanadi
    key = (df.index.tz_localize(None) + timedelta(hours=4)).date
    for d, g in df.groupby(key):
        if d.weekday() < 5:
            yield d, g

def part(g, start, end):
    h = g.index.hour
    mask = (h >= start) & (h < end) if start < end else (h >= start) | (h < end)
    return g[mask]

def find_signals(g, ok=None):
    """Har killzone'da: Osiyo likvidligi olinadi -> MSS -> kirish. Kelajakka qaralmaydi."""
    asia = part(g, 20, 0)
    if len(asia) < 8:
        return []
    ah, al = asia.High.max(), asia.Low.min()
    out = []
    for zone, s, e in (("London", 2, 5), ("New York", 7, 10)):
        kz = part(g, s, e)
        if kz.empty:
            continue
        for t in kz.index:
            i = g.index.get_loc(t)
            seen = g.loc[kz.index[0]:t]
            prev = g.iloc[max(0, i - SWING):i]
            c = g.Close.iloc[i]
            low_swept, high_swept = seen.Low.min() < al, seen.High.max() > ah
            if low_swept == high_swept:      # hech biri yoki ikkalasi ham
                continue
            if low_swept and c > al and c > prev.High.max():
                side, sl = "BUY", seen.Low.min()
            elif high_swept and c < ah and c < prev.Low.min():
                side, sl = "SELL", seen.High.max()
            else:
                continue
            if ok is not None and not ok(side, c, t + timedelta(minutes=15)):
                continue
            tp = c + RR * (c - sl)
            out.append(dict(zone=zone, time=t + timedelta(minutes=15), side=side,
                            entry=c, sl=sl, tp=tp))
            break
    return out

def classify(g):
    """Kun yakunida (12:00 NY) qaysi shablon bo'lganini aniqlaydi."""
    asia, lon, ny = part(g, 20, 0), part(g, 2, 5), part(g, 7, 12)
    if min(len(asia), len(lon), len(ny)) < 4:
        return None
    ah, al = asia.High.max(), asia.Low.min()
    both = pd.concat([lon, ny])
    close = ny.Close.iloc[-1]
    if both.High.max() > ah and both.Low.min() < al and al <= close <= ah:
        return "Seek and Destroy"
    lh, ll = lon.High.max(), lon.Low.min()
    up, down = lon.Close.iloc[-1] > ah, lon.Close.iloc[-1] < al
    if up:
        return "Classic Buy Day" if close > lh else "London Swing to Z-Day"
    if down:
        return "Classic Sell Day" if close < ll else "London Swing to Z-Day"
    if close > max(ah, lh):
        return "Range to NY Open Rally (yuqoriga)"
    if close < min(al, ll):
        return "Range to NY Open Rally (pastga)"
    return "Aniq shablon yo'q"

def result(g, s):
    after = g[(g.index >= s["time"]) & (g.index.hour < 16)]
    risk = abs(s["entry"] - s["sl"])
    sign = 1 if s["side"] == "BUY" else -1
    for _, c in after.iterrows():
        # bitta shamda ikkalasi tegsa, SL deb olinadi
        if (c.Low <= s["sl"]) if sign == 1 else (c.High >= s["sl"]):
            return -1.0
        if (c.High >= s["tp"]) if sign == 1 else (c.Low <= s["tp"]):
            return RR
    return 0.0 if after.empty else sign * (after.Close.iloc[-1] - s["entry"]) / risk

def report(title, trades):
    print(f"\n=== {title} ===")
    print(f"{'filtr':9} {'juftlik':7} savdo winrate  natija   eng katta pasayish")
    for v in VARIANTS:
        rows = [t for t in trades if t["variant"] == v]
        if not rows:
            print(f"{v:9} signal yo'q"); continue
        t = pd.DataFrame(rows).sort_values("time")
        for name, x in [*t.groupby("pair"), ("JAMI", t)]:
            eq = x.R.cumsum()
            dd = (eq - eq.cummax().clip(lower=0)).min()
            print(f"{v:9} {name:7} {len(x):5} {100*(x.R>0).mean():6.1f}% {x.R.sum():+7.2f}R  {dd:7.2f}R")

def backtest():
    today = pd.Timestamp.now(tz=NY).date()
    first = today.replace(day=1)
    start = (first - timedelta(days=1)).replace(day=1)
    trades, templates = [], []
    for name, sym in PAIRS.items():
        d1, h4 = load_d1(sym), load_h4(sym)
        for d, g in days(load(sym)):
            if d >= today:   # tugamagan kun
                continue
            templates.append(dict(pair=name, date=d, template=classify(g)))
            for v, frames in VARIANTS.items():
                for s in find_signals(g, make_filter(frames, d1, h4, d)):
                    trades.append(dict(variant=v, pair=name, date=d, **s, R=round(result(g, s), 2)))
    pd.DataFrame(templates).to_csv("templates.csv", index=False)
    pd.DataFrame(trades).to_csv("trades.csv", index=False)
    report(f"O'tgan oy {start:%Y-%m}", [t for t in trades if start <= t["date"] < first])
    report("Mavjud barcha kunlar (~60 kun)", trades)

def send(text):
    r = requests.post(f"https://api.telegram.org/bot{os.environ['TG_TOKEN']}/sendMessage",
                      data={"chat_id": os.environ["TG_CHAT_ID"], "text": text}, timeout=20)
    if not r.ok:  # tokenni logga chiqarmaslik uchun
        raise RuntimeError(f"Telegram xatosi: {r.status_code} {r.text}")

def live():
    sent = json.load(open(STATE)) if os.path.exists(STATE) else []
    now = pd.Timestamp.now(tz=NY)
    for name, sym in PAIRS.items():
        all_days = list(days(load(sym)))
        if not all_days:
            continue
        d, g = all_days[-1]
        if d != (now.tz_localize(None) + timedelta(hours=4)).date():
            continue
        ok = make_filter(LIVE_FILTER, load_d1(sym), load_h4(sym), d)
        for s in find_signals(g, ok):
            key = f"{d}|{name}|{s['zone']}"
            if key in sent or now - s["time"] > timedelta(minutes=45):
                continue
            f = ".2f" if name == "XAUUSD" else ".5f"
            send(f"{name} {s['side']} ({s['zone']} killzone)\n"
                 f"Vaqt: {s['time'].tz_convert(TK):%H:%M} Toshkent\n"
                 f"Kirish: {s['entry']:{f}}\nSL: {s['sl']:{f}}\nTP: {s['tp']:{f}}\n"
                 f"Osiyo likvidligi olindi + MSS\n{'+'.join(LIVE_FILTER)} bias + premium/discount mos")
            sent.append(key)
        key = f"{d}|{name}|template"
        if now.hour in (12, 13) and key not in sent and classify(g):
            send(f"{name} {d}: kun shabloni - {classify(g)}")
            sent.append(key)
        json.dump(sent[-200:], open(STATE, "w"))

if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "live"
    if mode == "test":
        send("Test: ICT bot ishlayapti")
    elif mode == "backtest":
        backtest()
    else:
        live()
    else:
        live()
