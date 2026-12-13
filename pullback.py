"""D1 bias asosida 2 bosqich (faqat backtest):
1) 50% gacha: H4 MSS bilan D1 ga qarshi (pullback) savdo, target = D1 50%
2) 50% ga yetgach: H4 sham yopiladi -> H1/M30 MSS -> D1 yo'nalishida savdo, target = D1 low/high
1-bosqich targeti: eng yaqin H4 swing high/low (D1 50% dan nariga o'tmaydi)"""
from datetime import timedelta
import pandas as pd
import bot

SWING = 2          # MSS uchun swing: chap va o'ngda 2 tadan sham
MAX_DAYS = 20      # SL/TP tegmasa, shuncha kundan keyin yopiladi
MIN_RR = 1.0       # targetgacha masofa kamida 1R bo'lsin, aks holda savdo olinmaydi
SPREAD = {"EURUSD": 0.0001, "GBPUSD": 0.00013, "XAUUSD": 0.4}  # taxminiy

def fetch(symbol, period, interval):
    import yfinance as yf
    df = yf.download(symbol, period=period, interval=interval, progress=False, auto_adjust=False)
    if df.empty:
        raise RuntimeError(f"{symbol} {interval}: ma'lumot kelmadi")
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    return df[["Open", "High", "Low", "Close"]].dropna()

def intraday(symbol, tf):
    """Indeks: Nyu-York vaqti (tz'siz), faqat yopilgan shamlar."""
    if tf == "H1":
        df = fetch(symbol, "720d", "1h")
        df.index = df.index.tz_convert(bot.NY)
    else:  # M30: 15 daqiqalikdan yasaladi (~60 kun)
        df = bot.load(symbol)
    df.index = df.index.tz_localize(None)
    if tf == "M30":
        df = df.resample("30min").agg({"Open": "first", "High": "max", "Low": "min", "Close": "last"}).dropna()
    now = pd.Timestamp.now(tz=bot.NY).tz_localize(None)
    step = timedelta(hours=1) if tf == "H1" else timedelta(minutes=30)
    return df[df.index + step <= now]

def h4_end(t):
    """t turgan H4 shamning yopilish vaqti (H4 NY 17:00 dan boshlanadi)."""
    s = t + timedelta(hours=7)
    return s.floor("4h") + timedelta(hours=4) - timedelta(hours=7)

def d1_levels(d):
    """bias, 50% daraja va D1 diapazonining trend tomondagi cheti (target)."""
    bias, eq = bot.context(d)
    if bias == 0:
        return 0, None, None
    H, L, n = d.High.values, d.Low.values, bot.HTF_SWING
    price = L if bias == -1 else H
    for j in range(len(d) - n - 1, n - 1, -1):     # oxirgi tasdiqlangan swing
        if bias == -1 and H[j] == H[j - n:j + n + 1].max():
            return bias, eq, price[j:].min()
        if bias == 1 and L[j] == L[j - n:j + n + 1].min():
            return bias, eq, price[j:].max()
    return 0, None, None

def signals(df, d1, step):
    H, L, C, T = df.High.values, df.Low.values, df.Close.values, df.index
    cache, out = {}, []
    sh = sl = None          # oxirgi tasdiqlangan swing narxlari
    setup = None            # premium/discount ga yetgan pullback
    busy_until = T[0]
    for i in range(2 * SWING, len(df)):
        j = i - SWING
        if H[j] == H[j - SWING:i + 1].max():
            sh = H[j]
        if L[j] == L[j - SWING:i + 1].min():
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
            # yangi tegish: oldingi sham 50% ning narigi tomonida yopilgan bo'lishi shart
            touched = (C[i-1] < eq <= H[i]) if bias == -1 else (C[i-1] > eq >= L[i])
            if touched:
                setup = dict(bias=bias, ready=h4_end(T[i]), extreme=H[i] if bias == -1 else L[i])
            continue
        setup["extreme"] = max(setup["extreme"], H[i]) if bias == -1 else min(setup["extreme"], L[i])
        close_time = T[i] + step
        if close_time <= setup["ready"] or close_time <= busy_until:
            continue
        mss = (sl is not None and C[i] < sl) if bias == -1 else (sh is not None and C[i] > sh)
        if not mss:
            continue
        side = "SELL" if bias == -1 else "BUY"
        entry, stop = C[i], setup["extreme"]
        setup = None
        if (stop - entry) * bias >= 0:
            continue
        tp = target
        if (tp - entry) * bias < MIN_RR * abs(entry - stop):
            continue
        R, end = outcome(df.iloc[i + 1:], side, entry, stop, tp, close_time)
        if R is None:       # savdo hali ochiq
            continue
        busy_until = end    # bir juftlikda bir vaqtda bitta savdo
        out.append(dict(time=close_time, side=side, entry=entry, sl=stop, tp=tp, R=round(R, 2)))
    return out

def pullback_signals(df, d1):
    """1-bosqich. df: H1 shamlar; signal H4 sham yopilganda olinadi."""
    h4 = df.set_axis(df.index + timedelta(hours=7)).resample("4h").agg(
        {"Open": "first", "High": "max", "Low": "min", "Close": "last"}).dropna()
    h4.index = h4.index - timedelta(hours=7)
    H, L, C, T = h4.High.values, h4.Low.values, h4.Close.values, h4.index
    cache, out = {}, []
    sh = sl = None          # oxirgi tasdiqlangan swing indekslari
    highs, lows = [], []    # tasdiqlangan H4 swing narxlari
    busy_until = T[0]
    for i in range(2 * SWING, len(h4)):
        j = i - SWING
        if H[j] == H[j - SWING:i + 1].max():
            sh = j
            highs.append(H[j])
        if L[j] == L[j - SWING:i + 1].min():
            sl = j
            lows.append(L[j])
        close_time = T[i] + timedelta(hours=4)
        if close_time > df.index[-1] + timedelta(hours=1):   # tugamagan H4
            break
        day = (T[i] + timedelta(hours=7)).date()
        if day not in cache:
            cache[day] = bot.context(d1[d1.index.date < day])
        bias, eq = cache[day]
        if bias == 0 or sh is None or sl is None or close_time <= busy_until:
            continue
        if bias == -1:      # D1 pastga: 50% gacha BUY
            mss = C[i] > H[sh] >= C[i-1] and C[i] < eq
            side, stop = "BUY", L[sl:i + 1].min()
        else:               # D1 yuqoriga: 50% gacha SELL
            mss = C[i] < L[sl] <= C[i-1] and C[i] > eq
            side, stop = "SELL", H[sh:i + 1].max()
        entry = C[i]
        if not mss or entry == stop:
            continue
        # eng yaqin H4 swing, lekin D1 50% dan nariga emas
        if side == "BUY":
            tp = min([x for x in highs[-20:] if x > entry] + [eq])
        else:
            tp = max([x for x in lows[-20:] if x < entry] + [eq])
        if abs(tp - entry) / abs(entry - stop) < MIN_RR:
            continue
        R, end = outcome(df[df.index >= close_time], side, entry, stop, tp, close_time)
        if R is None:
            continue
        busy_until = end
        out.append(dict(time=close_time, side=side, entry=entry, sl=stop, tp=tp, R=round(R, 2)))
    return out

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
    return None, None

def line(name, x):
    x = x.sort_values("time")
    eq = x.R.cumsum()
    dd = (eq - eq.cummax().clip(lower=0)).min()
    net = x.R.sum() - (x.pair.map(SPREAD) / (x.entry - x.sl).abs()).sum()
    rr = ((x.tp - x.entry).abs() / (x.entry - x.sl).abs()).mean()
    print(f"{name:14} {len(x):5} {100*(x.R>0).mean():6.1f}% {x.R.sum():+7.2f}R {net:+7.2f}R {dd:7.2f}R  1:{rr:.1f}")

def main():
    trades = []
    for name, sym in bot.PAIRS.items():
        d1 = fetch(sym, "5y", "1d")
        for tf, step in (("H1", timedelta(hours=1)), ("M30", timedelta(minutes=30))):
            for s in signals(intraday(sym, tf), d1, step):
                trades.append(dict(tf=tf, pair=name, **s))
        for s in pullback_signals(intraday(sym, "H1"), d1):
            trades.append(dict(tf="H4 pullback", pair=name, **s))
    if not trades:
        print("Signal topilmadi"); return
    t = pd.DataFrame(trades)
    t.to_csv("pullback_trades.csv", index=False)
    head = f"{'':14} savdo winrate  natija  spread bilan  pasayish  o'rtacha RR"
    for tf, x in t.groupby("tf", sort=False):
        title = tf if tf == "H4 pullback" else f"{tf} MSS (trend)"
        print(f"\n=== {title} ({x.time.min():%Y-%m-%d} - {x.time.max():%Y-%m-%d}) ===\n{head}")
        for pair, g in x.groupby("pair"):
            line(pair, g)
        line("JAMI", x)
        for q, g in x.groupby(x.time.dt.to_period("Q")):
            line(str(q), g)
    h = t[t.tf.isin(["H1", "H4 pullback"])]
    if len(h):
        print(f"\n=== Ikkala bosqich birga (H4 pullback + H1 trend) ===\n{head}")
        line("JAMI", h)
    recent = t[(t.tf != "H4 pullback") & (t.time >= t[t.tf == "M30"].time.min())] if (t.tf == "M30").any() else t.iloc[0:0]
    if len(recent):
        print(f"\n=== H1 va M30 bir xil davrda ===\n{head}")
        for tf, g in recent.groupby("tf"):
            line(tf, g)

if __name__ == "__main__":
    main()
