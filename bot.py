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
D1_SWING = 2  # D1 swing: chap va o'ngda 2 tadan kunlik sham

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

def d1_context(d1, day):
    """Faqat 'day' dan oldingi (yopilgan) kunlik shamlar. Qaytadi: (bias, 50% daraja)."""
    d = d1[d1.index.date < day]
    H, L, C, n = d.High.values, d.Low.values, d.Close.values, D1_SWING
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

def find_signals(g, ctx=None):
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
            if ctx is not None and not allowed(side, c, ctx):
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
    if not trades:
        print("Signal topilmadi"); return
    t = pd.DataFrame(trades).sort_values("time")
    for name, x in [*t.groupby("pair"), ("JAMI", t)]:
        eq = x.R.cumsum()
        dd = (eq - eq.cummax().clip(lower=0)).min()
        print(f"{name:7} savdo: {len(x):3}  winrate: {100*(x.R>0).mean():5.1f}%  "
              f"natija: {x.R.sum():+.2f}R  eng katta pasayish: {dd:.2f}R")

def backtest():
    first = pd.Timestamp.now(tz=NY).date().replace(day=1)
    start = (first - timedelta(days=1)).replace(day=1)
    plain, filtered, templates = [], [], []
    for name, sym in PAIRS.items():
        d1 = load_d1(sym)
        for d, g in days(load(sym)):
            if d >= pd.Timestamp.now(tz=NY).date():   # tugamagan kun
                continue
            templates.append(dict(pair=name, date=d, template=classify(g)))
            ctx = d1_context(d1, d)
            for out, c in ((plain, None), (filtered, ctx)):
                for s in find_signals(g, c):
                    out.append(dict(pair=name, date=d, bias=ctx[0], **s, R=round(result(g, s), 2)))
    pd.DataFrame(templates).to_csv("templates.csv", index=False)
    pd.DataFrame(plain).to_csv("trades.csv", index=False)
    pd.DataFrame(filtered).to_csv("trades_filtered.csv", index=False)
    month = lambda x: [t for t in x if start <= t["date"] < first]
    report(f"O'tgan oy {start:%Y-%m}: filtrsiz", month(plain))
    report(f"O'tgan oy {start:%Y-%m}: D1 bias + 50%", month(filtered))
    report("Mavjud barcha kunlar (~60 kun): filtrsiz", plain)
    report("Mavjud barcha kunlar (~60 kun): D1 bias + 50%", filtered)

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
        for s in find_signals(g, d1_context(load_d1(sym), d)):
            key = f"{d}|{name}|{s['zone']}"
            if key in sent or now - s["time"] > timedelta(minutes=45):
                continue
            f = ".2f" if name == "XAUUSD" else ".5f"
            send(f"{name} {s['side']} ({s['zone']} killzone)\n"
                 f"Vaqt: {s['time'].tz_convert(TK):%H:%M} Toshkent\n"
                 f"Kirish: {s['entry']:{f}}\nSL: {s['sl']:{f}}\nTP: {s['tp']:{f}}\n"
                 f"Osiyo likvidligi olindi + MSS\nD1 bias + premium/discount mos")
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
