"""
Swing alert v3: faqat H4 trend + H4 FVG/OB zonalari + M15 tasdiq.
- H4 trend: HH+HL = BUY, LH+LL = SELL (Protected High/Low mantiqi, yopilgan H4 shamlar bo'yicha)
- Faqat trend yo'nalishidagi H4 FVG/OB (BUY da bullish, SELL da bearish). Trendga qarshi zonalar yo'q.
- 1) Narx zonaga kirganda xabar
  2) Zona ichida M15 da: sweep -> MSS (tana bilan) -> FVG (displacement) bo'lsa "M15 TASDIQ" xabari
  3) Narx M15 FVG/OB ga qaytganda "ENTRY" xabari (stop va target bilan)
- Trend o'zgarsa, trendga qarshi kutilayotgan zonalar o'chadi
- 3 kuchli yangilik (NFP, CPI, FOMC) eslatmasi, kunlik heartbeat, ma'lumot nazorati
GitHub Actions uchun: har ishga tushganda bir marta tekshiradi va tugaydi.
"""
import io
import os
import sys
import json
from zoneinfo import ZoneInfo

import numpy as np
import requests
import pandas as pd
import yfinance as yf
import orderflow
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle

# ===================== SOZLAMALAR =====================
TOKEN = os.getenv("TG_TOKEN")
# TG_CHAT_ID: bitta yoki vergul bilan ajratilgan bir nechta ID, masalan "123456,789012"
CHAT_IDS = [x.strip() for x in (os.getenv("TG_CHAT_ID") or "").split(",") if x.strip()]

PAIRS = {
    "NAS100": "NQ=F",
    "XAUUSD": "GC=F",
    "EURUSD": "EURUSD=X",
    "GBPUSD": "GBPUSD=X",
    "USDCAD": "USDCAD=X",
    "USDJPY": "USDJPY=X",
}

TREND_STRENGTH = 3     # H4 trend (Protected High/Low) uchun swing kuchi: chap/o'ng 3 sham
TREND_BARS = 800       # trend uchun oxirgi nechta H4 sham olinadi
MIN_FVG_ATR = 0.3      # FVG o'lchami ATR(14) ning kamida shuncha qismi
ATR_LEN = 14
OB_SEARCH = 8          # OB ni impulsdan necha sham orqaga qidirish
TV_SESSION = True      # True: H4 shamlari TradingView kabi (Nyu-York 17:00 da boshlanadi), H1 dan quriladi
H1_PERIOD = "700d"     # H1 tarixi (Yahoo chegarasi 730 kun)
M15_PERIOD = "30d"     # M15 tarixi (Yahoo chegarasi 60 kun)
STATE_FILE = "state.json"
MAX_KEYS = 2000

# Zona eskirishi YO'Q: zona faqat tana bilan buzilganda (yoki PENDING_DAYS o'tganda) o'chadi

# --- M15 tasdig'i: sweep -> MSS -> FVG ---
MIN_DEPTH = 0.3        # H4 zonaning kamida shuncha qismi to'lgach M15 da sweep/MSS qidiriladi (0 = istalgan teginish)
STOP_BUFFER_ATR = 0.3  # stop buferi (H4 ATR ning ulushi)
PD_FILTER = True       # True: BUY faqat DISCOUNT (H4 diapazon 0.5 dan past), SELL faqat PREMIUM (0.5 dan yuqori) zonalarda
PD_MODE = "mid"        # 'mid' = zona o'rtasi to'g'ri tomonda | 'full' = butun zona to'g'ri tomonda | 'touch' = zonaning bir qismi yetarli
TARGET_MODE = "range"  # 'range' = target faqat H4 HH (buy) / LL (sell) | 'liquidity' = keyingi H4 swing (eski)
LTF_SWING_SIDE = 2     # M15 kichik fractal: bir tomondan 2 sham
LTF_LOOKBACK = 48      # sweep dan oldin necha M15 sham ichida swing qidiriladi (48 = 12 soat)
PENDING_DAYS = 3       # zonaga kirgandan keyin M15 tasdiq necha kun kutiladi
ENTRY_HOURS = 24       # M15 tasdiqdan keyin FVG ga qaytish necha soat kutiladi
CATCHUP_HOURS = 24     # bot o'tkazib yuborgan teginishni shuncha soat ichida kech bo'lsa ham xabar qiladi

# --- yangilik (faqat USD, High impact) ---
NEWS_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
NEWS_CCY = "USD"
NEWS_KEYS = {                               # nom -> sarlavhada qidiriladigan so'zlar
    "NFP": ["non-farm employment change"],
    "CPI": ["cpi"],
    "FOMC": ["fomc statement", "fomc press conference", "federal funds rate"],
}
NEWS_REFETCH_H = 6                          # yangilik jadvalini necha soatda bir yangilash
NEWS_NOTICE_HOURS = (24, 1)                 # yangilikdan necha soat oldin eslatma
NEWS_WARN_BEFORE_H = 2                      # alertga "yangilik" ogohlantirishi: oldin
NEWS_WARN_AFTER_H = 2                       # ... va keyin
NEWS_BLOCK = False                          # True: yangilik oynasida zona alertlari yuborilmaydi

# --- heartbeat / xato ---
HEARTBEAT_HOUR = 9                          # Toshkent vaqti bilan, kuniga bir marta
DATA_FAIL_LIMIT = 6                         # ketma-ket shuncha marta ma'lumot kelmasa ogohlantirish
TZ = ZoneInfo("Asia/Tashkent")
NY = ZoneInfo("America/New_York")
SESSION_SHIFT = pd.Timedelta(hours=7)       # NY 17:00 = kun boshi
# =======================================================


# ---------------------- Telegram ----------------------
def _send_one(cid, text):
    url = f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    try:
        r = requests.post(url, json={"chat_id": cid, "text": text}, timeout=20)
        if not r.ok:
            print(f"Telegram xato ({cid}):", r.status_code, r.text[:200])
        return r.ok
    except Exception as e:
        print(f"Telegram xato ({cid}):", e)
        return False


def _photo_one(cid, png, caption):
    url = f"https://api.telegram.org/bot{TOKEN}/sendPhoto"
    try:
        r = requests.post(url, data={"chat_id": cid, "caption": caption[:1000]},
                          files={"photo": ("chart.png", png, "image/png")}, timeout=40)
        if not r.ok:
            print(f"Telegram foto xato ({cid}):", r.status_code, r.text[:200])
        return r.ok
    except Exception as e:
        print(f"Telegram foto xato ({cid}):", e)
        return False


def send(text):
    """Hamma chatlarga yuboradi. Kamida bittasiga ketsa True."""
    results = [_send_one(cid, text) for cid in CHAT_IDS]
    return any(results)


def send_photo(png, caption):
    results = [_photo_one(cid, png, caption) for cid in CHAT_IDS]
    return any(results)


def notify(text, png=None):
    """Har bir chatga rasm bilan yuboradi; rasm yuborilmasa oddiy matn.
    Kamida bitta chatga yetib borsa True."""
    ok_any = False
    for cid in CHAT_IDS:
        ok = png is not None and _photo_one(cid, png, text)
        if not ok:
            ok = _send_one(cid, text)
        ok_any = ok_any or ok
    return ok_any


# ---------------------- State ----------------------
def load_state():
    s = {}
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE) as f:
                s = json.load(f)
        except Exception:
            s = {}
    s.setdefault("alerted", [])
    s.setdefault("trend", {})
    s.setdefault("pending", [])
    s.setdefault("entries", [])
    s.setdefault("fails", {})
    s.setdefault("news", {})
    s.setdefault("news_sent", [])
    s.setdefault("hb", None)
    # v3: eski D1 trendlar H4 trend bilan aralashmasin -> bir marta tozalaymiz
    if s.get("ver") != 3:
        s["trend"] = {}
        s["ver"] = 3
    # eski (D1/W1/H1 versiya) kutilayotganlarni tashlab yuboramiz
    s["pending"] = [p for p in s["pending"] if p.get("tf") == "H4"]
    s["entries"] = [e for e in s["entries"] if "zlo" in e]
    return s


def save_state(state):
    state["alerted"] = state["alerted"][-MAX_KEYS:]
    state["pending"] = state["pending"][-100:]
    state["entries"] = state["entries"][-100:]
    state["news_sent"] = state["news_sent"][-200:]
    state["flow_log"] = state.get("flow_log", [])[-500:]
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=1)


def fmt(sym, x):
    if "JPY" in sym:
        d = 3
    elif sym in ("NAS100", "XAUUSD"):
        d = 2
    else:
        d = 5
    return f"{x:.{d}f}"


def local_str(ts, with_date=False):
    t = pd.Timestamp(ts)
    if t.tzinfo is None:
        t = t.tz_localize("UTC")
    t = t.tz_convert(TZ)
    return t.strftime("%d.%m %H:%M" if with_date else "%H:%M")


# ---------------------- Ma'lumot ----------------------
def dl(ticker, interval, period):
    raw = yf.download(ticker, period=period, interval=interval,
                      progress=False, auto_adjust=False)
    if raw is None or raw.empty:
        return None
    if isinstance(raw.columns, pd.MultiIndex):
        raw.columns = raw.columns.get_level_values(0)
    df = raw[["Open", "High", "Low", "Close"]].dropna()
    df.columns = ["o", "h", "l", "c"]
    if interval in ("1d", "1wk"):
        if df.index.tz is not None:
            df.index = df.index.tz_localize(None)
    else:
        if df.index.tz is None:
            df.index = df.index.tz_localize("UTC")
        else:
            df.index = df.index.tz_convert("UTC")
    return df


def split_intraday(df, delta, now):
    is_closed = (df.index + delta) <= now
    closed, forming = df[is_closed], df[~is_closed]
    return closed, (forming.iloc[-1] if len(forming) else None)


def resample_tv(h1, rule):
    """H1 (UTC) dan TradingView forex sessiyasi bo'yicha sham: NY 17:00 da boshlanadi
    (yozda 21:00 UTC, qishda 22:00 UTC; DST o'zi hisobga olinadi).
    rule="4h" -> NY 17,21,01,05,09,13; rule="1D" -> NY 17:00 dan 17:00 gacha."""
    x = h1.copy()
    x.index = h1.index.tz_convert(NY).tz_localize(None) + SESSION_SHIFT
    out = x.resample(rule).agg(
        {"o": "first", "h": "max", "l": "min", "c": "last"}).dropna()
    out.index = (out.index - SESSION_SHIFT).tz_localize(
        NY, ambiguous=True, nonexistent="shift_forward").tz_convert("UTC")
    return out


def to_h4(h1):
    if TV_SESSION:
        return resample_tv(h1, "4h")
    return h1.resample("4h").agg(
        {"o": "first", "h": "max", "l": "min", "c": "last"}).dropna()


def age_days(ts, now):
    t = pd.Timestamp(ts)
    if t.tzinfo is None:
        t = t.tz_localize("UTC")
    return (now - t).total_seconds() / 86400


# ---------------------- Zonalar ----------------------
def find_ob(df, imp, kind):
    """Impuls shamidan oldingi oxirgi qarama-qarshi sham."""
    for j in range(imp - 1, max(imp - 1 - OB_SEARCH, -1), -1):
        r = df.iloc[j]
        if kind == "bull" and r.c < r.o:
            return float(r.l), float(r.h)
        if kind == "bear" and r.c > r.o:
            return float(r.l), float(r.h)
    return None


def find_zones(df, dur=None, now=None):
    """Yopilgan shamlardan FVG va OB.
    Qaytadi: hali tegilmagan zonalar + oxirgi CATCHUP_HOURS soatda yopilgan sham
    tegib o'tgan (lekin hali buzilmagan) zonalar (late=teginish vaqti)."""
    atr = (df.h - df.l).rolling(ATR_LEN).mean()
    n = len(df)
    zones = []
    for i in range(2, n):
        a, c = df.iloc[i - 2], df.iloc[i]
        if c.l > a.h:
            kind, lo, hi = "bull", float(a.h), float(c.l)
        elif c.h < a.l:
            kind, lo, hi = "bear", float(c.h), float(a.l)
        else:
            continue
        if pd.isna(atr.iloc[i]) or (hi - lo) < MIN_FVG_ATR * atr.iloc[i]:
            continue

        later = df.iloc[i + 1:]

        def check(zlo, zhi):
            """('fresh', None) | ('late', vaqt) | (None, None)"""
            if later.empty:
                return "fresh", None
            hit = ((later.l <= zhi) & (later.h >= zlo)).values
            if not hit.any():
                return "fresh", None
            if dur is None or now is None:
                return None, None
            k = int(hit.argmax())
            ft = later.index[k]
            ft = ft.tz_localize("UTC") if ft.tzinfo is None else ft.tz_convert("UTC")
            if ft + dur <= now - pd.Timedelta(hours=CATCHUP_HOURS):
                return None, None          # teginish anchadan beri, xabar kerak emas
            after = later.iloc[k:]
            if kind == "bull" and bool((after.c < zlo).any()):
                return None, None          # zona allaqachon buzilgan
            if kind == "bear" and bool((after.c > zhi).any()):
                return None, None
            return "late", ft

        t = str(df.index[i])
        st, ft = check(lo, hi)
        if st:
            zones.append(dict(what="FVG", kind=kind, lo=lo, hi=hi, t=t, late=ft))
        ob = find_ob(df, i - 1, kind)
        if ob:
            st, ft = check(*ob)
            if st:
                zones.append(dict(what="OB", kind=kind, lo=ob[0], hi=ob[1], t=t, late=ft))
    return zones


def structure_trend(df):
    """H4 trend: HH+HL (buy) / LH+LL (sell), Protected High / Low mantiqi bilan.
    - Sell trend: Protected High = sell impulsi boshlangan joydan eng baland nuqta.
    - Buy trend: Protected Low = buy impulsi boshlangan joydan eng past nuqta.
    - Trend faqat sham YOPILISHI protected darajani buzganda almashadi.
    Qaytadi: (trend, protected_daraja, impuls_oxiri_narxi, impuls_oxiri_indeksi);
    trend = "buy" | "sell" | None."""
    s = TREND_STRENGTH
    H = df.h.values.astype(float)
    L = df.l.values.astype(float)
    C = df.c.values.astype(float)
    n = len(df)

    trend = 0                      # 1 = buy, -1 = sell, 0 = noma'lum
    last_hi = last_lo = None       # (narx, indeks)
    prot_hi = prot_lo = None       # (narx, indeks)

    for t in range(n):
        k = t - s                  # pivot shu shamda, s sham keyin tasdiqlanadi
        if k >= s:
            hk, lk = H[k], L[k]
            if hk >= H[k - s:k].max() and hk > H[k + 1:t + 1].max():
                last_hi = (hk, k)
            if lk <= L[k - s:k].min() and lk < L[k + 1:t + 1].min():
                last_lo = (lk, k)

        c = C[t]
        do_sell = do_buy = False
        ref = None
        if trend == 1:
            if prot_lo is not None and c < prot_lo[0]:
                do_sell, ref = True, prot_lo[1]
        else:
            if last_lo is not None and c < last_lo[0]:
                do_sell, ref = True, last_lo[1]
        if not do_sell:
            if trend == -1:
                if prot_hi is not None and c > prot_hi[0]:
                    do_buy, ref = True, prot_hi[1]
            else:
                if last_hi is not None and c > last_hi[0]:
                    do_buy, ref = True, last_hi[1]

        if do_sell:
            seg = H[ref:t + 1]
            j = int(seg.argmax())
            prot_hi = (float(seg[j]), ref + j)
            prot_lo = None
            trend = -1
            last_lo = None
        elif do_buy:
            seg = L[ref:t + 1]
            j = int(seg.argmin())
            prot_lo = (float(seg[j]), ref + j)
            prot_hi = None
            trend = 1
            last_hi = None

    # Impuls oxiri: sell da Protected High dan beri eng past low, buy da Protected Low dan beri eng baland high
    if trend == -1 and prot_hi:
        i0 = prot_hi[1]
        j = int(L[i0:].argmin())
        return "sell", prot_hi[0], float(L[i0 + j]), i0 + j
    if trend == 1 and prot_lo:
        i0 = prot_lo[1]
        j = int(H[i0:].argmax())
        return "buy", prot_lo[0], float(H[i0 + j]), i0 + j
    return None, None, None, None


def pd_ok(z, want, eq):
    """Zona premium/discount talabiga mos keladimi. want='bull' -> discount (EQ dan past), 'bear' -> premium."""
    mid = (z["lo"] + z["hi"]) / 2
    if want == "bull":
        return {"mid": mid <= eq, "full": z["hi"] <= eq, "touch": z["lo"] <= eq}[PD_MODE]
    return {"mid": mid >= eq, "full": z["lo"] >= eq, "touch": z["hi"] >= eq}[PD_MODE]


def overlap(a, b):
    return a["lo"] <= b["hi"] and a["hi"] >= b["lo"]


def cluster(zones):
    """Bir yo'nalishdagi ustma-ust zonalarni bitta zonaga birlashtiradi."""
    out = []
    for kind in ("bull", "bear"):
        zs = sorted([z for z in zones if z["kind"] == kind], key=lambda z: z["lo"])
        cur = None
        for z in zs:
            if cur is not None and z["lo"] <= cur["hi"]:
                cur["hi"] = max(cur["hi"], z["hi"])
                cur["whats"].add(z["what"])
                cur["parts"].append((z["what"], z["t"]))
                if z.get("late") is not None and (cur["late"] is None or z["late"] < cur["late"]):
                    cur["late"] = z["late"]
            else:
                if cur is not None:
                    out.append(cur)
                cur = dict(kind=kind, lo=z["lo"], hi=z["hi"], late=z.get("late"),
                           whats={z["what"]}, parts=[(z["what"], z["t"])])
        if cur is not None:
            out.append(cur)
    for c in out:
        c["what"] = "+".join(w for w in ("FVG", "OB") if w in c["whats"])
    return out


# ---------------------- MSS (tasdiq) ----------------------
def swing_idx(df, side, kind):
    """Kichik fractal pozitsiyalari ('high' yoki 'low')."""
    v = (df.h if kind == "high" else df.l).values
    out = []
    for k in range(side, len(v) - side):
        w = v[k - side:k + side + 1]
        ext = w.max() if kind == "high" else w.min()
        if v[k] == ext and int((w == v[k]).sum()) == 1:
            out.append(k)
    return out


def check_mss(df, p):
    """
    df: M15 yopilgan shamlari. p: kutilayotgan H4 zona.
    Bull zona: zonaga kirgach (MIN_DEPTH) narx oldingi M15 swing low ni SWEEP qiladi,
    keyin sweepdan oldingi oxirgi swing high sham TANASI (close) bilan tepaga yopiladi -> MSS.
    Bear zona: aksincha. Sweep zonaga kirgandan KEYIN bo'lishi shart.
    """
    t0 = pd.Timestamp(p["t0"])
    pos = np.where(df.index >= t0)[0]
    if len(pos) == 0:
        return None
    s = int(pos[0])
    bull = p["kind"] == "bull"
    seg = df.iloc[s:]
    width = p["hi"] - p["lo"]
    if bull:   # narx tepadan tushadi: zonaning MIN_DEPTH qismigacha kirishi kerak
        touch = (seg.l <= p["hi"] - MIN_DEPTH * width).values
    else:
        touch = (seg.h >= p["lo"] + MIN_DEPTH * width).values
    if not touch.any():
        return None
    first = s + int(np.argmax(touch))
    seg2 = df.iloc[first:]
    L = first + int(np.argmin(seg2.l.values) if bull else np.argmax(seg2.h.values))

    # 1) SWEEP: L shami oldingi M15 swing low (bull) / swing high (bear) ni olib o'tgan bo'lishi kerak
    ext = [k for k in swing_idx(df, LTF_SWING_SIDE, "low" if bull else "high")
           if L - LTF_LOOKBACK <= k < L]
    if not ext:
        return None
    sk = ext[-1]
    swept = (df.l.iloc[L] < df.l.iloc[sk]) if bull else (df.h.iloc[L] > df.h.iloc[sk])
    if not swept:
        return None

    # 2) MSS: sweepdan oldingi oxirgi swing high (bull) / low (bear) ni TANA bilan yopib o'tish
    sw = [k for k in swing_idx(df, LTF_SWING_SIDE, "high" if bull else "low")
          if L - LTF_LOOKBACK <= k < L]
    if not sw:
        return None
    rk = sw[-1]
    ref = float(df.h.iloc[rk] if bull else df.l.iloc[rk])
    after = df.iloc[L + 1:]
    if after.empty:
        return None
    hit = (after.c > ref).values if bull else (after.c < ref).values
    if not hit.any():
        return None
    m = L + 1 + int(np.argmax(hit))
    atr = float((df.h - df.l).rolling(ATR_LEN).mean().iloc[m])
    return dict(ref=ref, ref_k=rk, L=L, m=m, atr=atr,
                sweep=float(df.l.iloc[L] if bull else df.h.iloc[L]),
                swept_level=float(df.l.iloc[sk] if bull else df.h.iloc[sk]),
                close=float(df.c.iloc[m]), ts=df.index[m])


# ---------------------- Grafik ----------------------
def make_chart(df, title, zone=None, hlines=(), mark=None, n=70):
    """df: o,h,l,c. mark: (timestamp, matn). hlines: [(narx, matn, rang)]."""
    try:
        d = df.iloc[-n:]
        if len(d) < 5:
            return None
        bg, fg = "#0f1419", "#c9d1d9"
        up, dn = "#2ebd85", "#f6465d"
        fig, ax = plt.subplots(figsize=(9, 5), dpi=110)
        fig.patch.set_facecolor(bg)
        ax.set_facecolor(bg)
        O, H, L, C = (d[k].values.astype(float) for k in ("o", "h", "l", "c"))
        rng = float(H.max() - L.min()) or 1.0
        for i in range(len(d)):
            col = up if C[i] >= O[i] else dn
            ax.vlines(i, L[i], H[i], color=col, lw=1, zorder=3)
            body = max(abs(C[i] - O[i]), rng * 0.003)
            ax.add_patch(Rectangle((i - 0.33, min(O[i], C[i])), 0.66, body,
                                   color=col, zorder=4))
        lo_y, hi_y = float(L.min()), float(H.max())
        if zone:
            zc = up if zone["kind"] == "bull" else dn
            ax.axhspan(zone["lo"], zone["hi"], color=zc, alpha=0.25, zorder=1)
            lo_y, hi_y = min(lo_y, zone["lo"]), max(hi_y, zone["hi"])
        for price, label, color in hlines:
            ax.axhline(price, color=color, ls="--", lw=1, zorder=2)
            ax.text(len(d) + 1.5, price, label, color=color, va="bottom",
                    ha="right", fontsize=8)
            lo_y, hi_y = min(lo_y, price), max(hi_y, price)
        if mark is not None and mark[0] in d.index:
            i = d.index.get_loc(mark[0])
            ax.annotate(mark[1], (i, H[i]), xytext=(i, H[i] + rng * 0.06),
                        color="#f0b90b", fontsize=9, ha="center",
                        arrowprops=dict(arrowstyle="->", color="#f0b90b"))
            hi_y = max(hi_y, H[i] + rng * 0.08)
        pad = (hi_y - lo_y) * 0.06
        ax.set_ylim(lo_y - pad, hi_y + pad)
        ax.set_xlim(-1, len(d) + 2)
        step = max(1, len(d) // 7)
        ticks = list(range(0, len(d), step))
        if d.index.tz is None:
            labels = [d.index[i].strftime("%d.%m") for i in ticks]
        else:
            labels = [d.index[i].tz_convert(TZ).strftime("%d.%m %H:%M") for i in ticks]
        ax.set_xticks(ticks)
        ax.set_xticklabels(labels, color=fg, fontsize=8)
        ax.tick_params(axis="y", colors=fg, labelsize=8)
        ax.yaxis.tick_right()
        ax.grid(color="#222a33", lw=0.5, zorder=0)
        for sp in ax.spines.values():
            sp.set_color("#222a33")
        ax.set_title(title, color=fg, fontsize=11, loc="left")
        fig.tight_layout()
        buf = io.BytesIO()
        fig.savefig(buf, format="png", facecolor=bg)
        plt.close(fig)
        return buf.getvalue()
    except Exception as e:
        print("Grafik xato:", repr(e))
        plt.close("all")
        return None


def with_forming(closed, forming):
    if forming is None:
        return closed
    row = forming.to_frame().T.astype(float)
    return pd.concat([closed, row])


# ---------------------- Yangilik ----------------------
def fetch_news():
    """3 kuchli yangilik (USD, High). Xato bo'lsa None."""
    try:
        r = requests.get(NEWS_URL, timeout=20, headers={"User-Agent": "Mozilla/5.0"})
        r.raise_for_status()
        data = r.json()
    except Exception as e:
        print("Yangilik xato:", repr(e))
        return None
    out, seen = [], set()
    for e in data:
        if e.get("country") != NEWS_CCY or e.get("impact") != "High":
            continue
        title = (e.get("title") or "").lower()
        kind = next((k for k, ws in NEWS_KEYS.items() if any(w in title for w in ws)), None)
        if not kind:
            continue
        try:
            t = pd.Timestamp(e["date"]).tz_convert("UTC")
        except Exception:
            continue
        if (kind, t) in seen:
            continue
        seen.add((kind, t))
        out.append(dict(kind=kind, title=e.get("title", kind), t=t.isoformat()))
    return out


def get_news(state, now):
    c = state["news"]
    fetched = pd.Timestamp(c["fetched"]) if c.get("fetched") else None
    if fetched is None or (now - fetched) > pd.Timedelta(hours=NEWS_REFETCH_H):
        ev = fetch_news()
        if ev is None:
            # xato: 1 soatdan keyin qayta urinadi, eski keshdan foydalanadi
            c["fetched"] = (now - pd.Timedelta(hours=NEWS_REFETCH_H - 1)).isoformat()
        else:
            c["fetched"] = now.isoformat()
            c["events"] = ev
    return c.get("events", [])


def news_near(events, now):
    """Hozir yangilik oynasida bo'lsa (oldin/keyin) o'sha yangilik."""
    for e in events:
        t = pd.Timestamp(e["t"])
        if t - pd.Timedelta(hours=NEWS_WARN_BEFORE_H) <= now <= t + pd.Timedelta(hours=NEWS_WARN_AFTER_H):
            return e
    return None


def news_warn_line(e, now):
    if e is None:
        return ""
    t = pd.Timestamp(e["t"])
    mins = int((t - now).total_seconds() / 60)
    when = f"{mins} daqiqadan keyin" if mins > 0 else f"{-mins} daqiqa oldin chiqqan"
    return f"\n⚠️ YANGILIK: {e['kind']} {local_str(t)} (Toshkent) - {when}"


def news_notices(state, events, now):
    for e in events:
        t = pd.Timestamp(e["t"])
        hours = (t - now).total_seconds() / 3600
        if hours <= 0:
            continue
        th = next((x for x in sorted(NEWS_NOTICE_HOURS) if hours <= x), None)
        if th is None:
            continue
        key = f"{e['kind']}|{e['t']}|{th}"
        if key in state["news_sent"]:
            continue
        if th >= 24:
            head = "📅 Ertaga kuchli yangilik"
        else:
            head = f"⏰ {th} soatdan kam qoldi"
        msg = (f"{head}: {e['kind']} ({e['title']})\n"
               f"Vaqt: {local_str(t, True)} (Toshkent)\n"
               f"Yangilik atrofida zona alertlariga ishonmang, narx sakraydi.")
        if send(msg):
            state["news_sent"].append(key)


# ---------------------- Heartbeat / ma'lumot nazorati ----------------------
def heartbeat(state, events, now):
    local = now.tz_convert(TZ)
    day = local.strftime("%Y-%m-%d")
    if local.hour < HEARTBEAT_HOUR or state.get("hb") == day:
        return
    tr = ", ".join(f"{s} {t.upper()}" for s, t in state["trend"].items()) or "-"
    nxt = [e for e in events if pd.Timestamp(e["t"]) > now]
    nxt.sort(key=lambda e: e["t"])
    msg = (f"✅ Bot ishlayapti ({local.strftime('%d.%m')})\n"
           f"H4 trend: {tr}\n"
           f"M15 tasdiq kutilayotgan zonalar: {len(state['pending'])}\n"
           f"Entry kutilayotgan: {len(state['entries'])}")
    if nxt:
        msg += f"\nKeyingi yangilik: {nxt[0]['kind']} {local_str(nxt[0]['t'], True)}"
    if send(msg):
        state["hb"] = day


def mark_data(state, sym, ok):
    f = state["fails"]
    if ok:
        if f.get(sym, 0) >= DATA_FAIL_LIMIT:
            send(f"✅ {sym}: ma'lumot qayta tiklandi")
        f[sym] = 0
    else:
        f[sym] = f.get(sym, 0) + 1
        if f[sym] == DATA_FAIL_LIMIT:
            send(f"⚠️ {sym}: ma'lumot {DATA_FAIL_LIMIT} marta ketma-ket kelmadi "
                 f"(Yahoo muammosi bo'lishi mumkin)")


# ---------------------- Tasdiq jarayoni ----------------------
def since(df, t0):
    if df.index.tz is None:
        t = t0.tz_convert("UTC").tz_localize(None).normalize()
    else:
        t = t0
    return df[df.index >= t]


def process_pending(state, sym, now, h4c, m15c, events):
    mine = [p for p in state["pending"] if p["sym"] == sym]
    for p in mine:
        t0 = pd.Timestamp(p["t0"])
        if now > pd.Timestamp(p["exp"]):
            state["pending"].remove(p)
            continue
        # H4 zona tana bilan to'liq buzildimi (narigi chegaradan H4 close)
        s = since(h4c, t0)
        broken = (s.c < p["lo"]).any() if p["kind"] == "bull" else (s.c > p["hi"]).any()
        if broken:
            state["pending"].remove(p)
            send(f"❌ {sym} H4 {p['what']} zonasi tana bilan buzildi, tasdiq bekor qilindi\n"
                 f"Zona: {fmt(sym, p['lo'])} - {fmt(sym, p['hi'])}")
            continue

        if len(m15c) < 60:
            continue
        res = check_mss(m15c, p)
        if not res:
            continue
        zs = find_entry_zones(m15c, res["L"], res["m"], p["kind"])
        if not zs:
            print(f"  MSS {sym} {p['kind']}: displacement (FVG) yo'q, entry yaratilmadi")
            continue
        bull = p["kind"] == "bull"
        icon = "🟢" if bull else "🔴"
        atr = res["atr"] if res["atr"] == res["atr"] else 0.0   # nan -> 0
        ztxt = "\n".join(f"  • {z['what']}: {fmt(sym, z['lo'])} - {fmt(sym, z['hi'])}" for z in zs)
        msg = (f"✅ M15 TASDIQ | {icon} {sym} {'BUY' if bull else 'SELL'}\n"
               f"Setup: H4 {p['what']} zonasi {fmt(sym, p['lo'])} - {fmt(sym, p['hi'])}\n"
               f"1) Sweep {'low' if bull else 'high'}: {fmt(sym, res['sweep'])}\n"
               f"2) MSS (tana bilan yopildi): {fmt(sym, res['ref'])} - {local_str(res['ts'], True)}\n"
               f"3) M15 FVG/OB (entry zonalar):\n{ztxt}\n"
               f"⏳ Narx shu zonaga qaytganda ENTRY alerti keladi")
        flow = orderflow.analyze(sym, m15c, res, p["kind"], now)
        msg += orderflow.format_line(flow)
        msg += news_warn_line(news_near(events, now), now)
        chart = make_chart(
            m15c, f"{sym} M15 | MSS tasdiq | {'Bullish' if bull else 'Bearish'}",
            zone=dict(zs[0], kind=p["kind"]),
            hlines=[(res["ref"], "MSS", "#f0b90b"), (res["sweep"], "Sweep", "#8b949e")],
            mark=(res["ts"], "MSS"))
        if notify(msg, chart):
            state["pending"].remove(p)
            state.setdefault("flow_log", []).append(
                orderflow.log_row(sym, p["kind"], res["ts"], flow))
            state["entries"].append(dict(
                sym=sym, tf="H4", what=p["what"], kind=p["kind"],
                zlo=p["lo"], zhi=p["hi"], h4atr=p.get("h4atr") or 0.0, ext=p.get("ext"),
                ts=pd.Timestamp(res["ts"]).isoformat(),
                ref=res["ref"], sweep=res["sweep"], atr=atr,
                zones=[dict(lo=float(z["lo"]), hi=float(z["hi"]), what=z["what"]) for z in zs],
                exp=(now + pd.Timedelta(hours=ENTRY_HOURS)).isoformat()))
            print(f"  MSS {sym} {p['kind']}: entry zonalar={len(zs)}")


# ---------------------- Entry (MSS dan keyin M15 FVG/OB ga teginish) ----------------------
def find_entry_zones(df, L, m, kind):
    """MSS impulsi (sweep L dan MSS shami m gacha) ichidagi M15 FVG lar va OB lar.
    FVG bo'lmasa displacement yo'q deb hisoblanadi -> bo'sh ro'yxat.
    Ustma-ust FVG/OB lar bitta zonaga birlashtiriladi."""
    bull = kind == "bull"
    fvgs, obs, seen = [], [], set()
    for i in range(L + 2, m + 1):
        a, c = df.iloc[i - 2], df.iloc[i]
        if bull and c.l > a.h:
            lo, hi = float(a.h), float(c.l)
        elif (not bull) and c.h < a.l:
            lo, hi = float(c.h), float(a.l)
        else:
            continue
        fvgs.append(dict(what="FVG", kind=kind, lo=lo, hi=hi, t=str(df.index[i])))
        for j in range(i - 2, max(L, i - 1 - OB_SEARCH) - 1, -1):
            r = df.iloc[j]
            if (bull and r.c < r.o) or ((not bull) and r.c > r.o):
                key = (float(r.l), float(r.h))
                if key not in seen:
                    seen.add(key)
                    obs.append(dict(what="OB", kind=kind, lo=key[0], hi=key[1],
                                    t=str(df.index[j])))
                break
    if not fvgs:
        return []
    return cluster(fvgs + obs)


def next_liquidity(h4c, price, bull):
    """Narxdan keyingi H4 likvidlik: buy uchun yuqoridagi eng yaqin swing high,
    sell uchun pastdagi eng yaqin swing low."""
    d = h4c.tail(300)
    if bull:
        lv = [float(d.h.iloc[k]) for k in swing_idx(d, 3, "high") if float(d.h.iloc[k]) > price]
        return min(lv) if lv else None
    lv = [float(d.l.iloc[k]) for k in swing_idx(d, 3, "low") if float(d.l.iloc[k]) < price]
    return max(lv) if lv else None


def process_entries(state, sym, now, h4c, m15c, m15f, events):
    mine = [e for e in state["entries"] if e["sym"] == sym]
    if not mine:
        return
    all_ = with_forming(m15c, m15f)
    forming_ts = m15f.name if m15f is not None else None
    for e in mine:
        if now > pd.Timestamp(e["exp"]):
            state["entries"].remove(e)
            continue
        ts = pd.Timestamp(e["ts"])
        seg = all_[all_.index > ts]
        if seg.empty:
            continue
        bull = e["kind"] == "bull"
        alive = list(range(len(e["zones"])))
        fired, dead = None, False
        for ri in range(len(seg)):
            row = seg.iloc[ri]
            t_row = seg.index[ri]
            is_closed = forming_ts is None or t_row != forming_ts
            c = float(row.c)
            if is_closed and ((bull and c < e["sweep"]) or ((not bull) and c > e["sweep"])):
                dead = True          # sweep tana bilan buzildi: setup bekor
                break
            for zi in list(alive):
                z = e["zones"][zi]
                touch = float(row.l) <= z["hi"] and float(row.h) >= z["lo"]
                broke = is_closed and ((bull and c < z["lo"]) or ((not bull) and c > z["hi"]))
                if broke:
                    alive.remove(zi)
                elif touch:
                    fired = (z, t_row)
                    break
            if fired or not alive:
                break
        if not fired:
            if dead or not alive:
                state["entries"].remove(e)
            continue

        z, t_touch = fired
        icon = "🟢" if bull else "🔴"
        price = float(all_.c.iloc[-1])
        m15_atr = e.get("atr") or 0.0
        h4_atr = e.get("h4atr") or 0.0
        if bull:
            st_sweep = e["sweep"] - STOP_BUFFER_ATR * m15_atr
            st_h4 = e["zlo"] - STOP_BUFFER_ATR * h4_atr
        else:
            st_sweep = e["sweep"] + STOP_BUFFER_ATR * m15_atr
            st_h4 = e["zhi"] + STOP_BUFFER_ATR * h4_atr
        tgt = None
        if TARGET_MODE == "range":
            tr_now, _, ext_now, _ = structure_trend(h4c.tail(TREND_BARS))
            if tr_now == ("buy" if bull else "sell") and ext_now is not None:
                tgt = ext_now
            elif e.get("ext") is not None:
                tgt = e["ext"]
        if tgt is None:
            tgt = next_liquidity(h4c, price, bull)   # zaxira (range target hisoblanmasa)

        def rr(stop):
            if tgt is None or abs(price - stop) == 0:
                return "-"
            r = abs(tgt - price) / abs(price - stop)
            return f"1:{r:.1f}" if ((tgt > price) == bull) else "-"

        msg = (f"🎯 ENTRY | {icon} {sym} {'BUY' if bull else 'SELL'} | M15 {z['what']} ga qaytdi\n"
               f"Setup: H4 {e['what']} zonasi + M15 sweep/MSS\n"
               f"Entry zona: {fmt(sym, z['lo'])} - {fmt(sym, z['hi'])}\n"
               f"Narx: {fmt(sym, price)}\n"
               f"Stop (sweep ortida, M15): {fmt(sym, st_sweep)}  RR {rr(st_sweep)}\n"
               f"Stop (H4 zona ortida): {fmt(sym, st_h4)}  RR {rr(st_h4)}\n"
               f"Target ({('H4 ' + ('HH' if bull else 'LL')) if TARGET_MODE == 'range' else 'keyingi H4 likvidlik'}): "
               f"{fmt(sym, tgt) if tgt is not None else 'topilmadi'}\n"
               f"Teginish: {local_str(t_touch, True)} (Toshkent)")
        msg += news_warn_line(news_near(events, now), now)
        chart = make_chart(
            all_, f"{sym} M15 | ENTRY | {'Bullish' if bull else 'Bearish'} {z['what']}",
            zone=dict(z, kind=e["kind"]),
            hlines=[(e["ref"], "MSS", "#f0b90b"), (e["sweep"], "Sweep", "#8b949e")],
            mark=(t_touch, "ENTRY"))
        if notify(msg, chart):
            state["entries"].remove(e)


# ---------------------- Asosiy ----------------------
def run(state, now):
    events = get_news(state, now)
    news_notices(state, events, now)
    heartbeat(state, events, now)

    for sym, ticker in PAIRS.items():
        try:
            h1 = dl(ticker, "1h", H1_PERIOD if TV_SESSION else "60d")
            m15 = dl(ticker, "15m", M15_PERIOD)
            if h1 is None or m15 is None:
                print("Ma'lumot yo'q:", sym)
                mark_data(state, sym, False)
                continue
            h4c, h4f = split_intraday(to_h4(h1), pd.Timedelta(hours=4), now)
            m15c, m15f = split_intraday(m15, pd.Timedelta(minutes=15), now)
            if len(h4c) < 30 or len(m15c) < 60:
                print("Ma'lumot yetarli emas:", sym)
                mark_data(state, sym, False)
                continue
            mark_data(state, sym, True)

            # ---- H4 trend: HH+HL = BUY, LH+LL = SELL (faqat yopilgan H4 shamlar) ----
            trend, plevel, ext, ext_idx = structure_trend(h4c.tail(TREND_BARS))
            plabel = "Protected Low" if trend == "buy" else "Protected High"
            pline = f"\n{plabel}: {fmt(sym, plevel)}" if plevel is not None else ""
            struct = "HH+HL" if trend == "buy" else "LH+LL"
            prev = state["trend"].get(sym)
            if trend is not None and trend != prev:
                if prev is None:
                    ok = send(f"📊 {sym} H4 trend: {trend.upper()} ({struct}){pline}")
                else:
                    ok = send(f"🔄 {sym} H4 trend o'zgardi: {prev.upper()} → {trend.upper()} ({struct}){pline}")
                if ok:
                    state["trend"][sym] = trend

            if trend is None:
                print(f"[{sym}] H4 trend aniqlanmadi")
                continue

            # trendga qarshi kutilayotgan zona/entrylar o'chiriladi
            want = "bull" if trend == "buy" else "bear"
            # H4 diapazon: Protected daraja <-> impuls oxiri (HH yoki LL); EQ = 0.5
            eq = (plevel + ext) / 2 if (plevel is not None and ext is not None) else None
            state["pending"] = [p for p in state["pending"]
                                if not (p["sym"] == sym and p["kind"] != want)]
            state["entries"] = [e for e in state["entries"]
                                if not (e["sym"] == sym and e["kind"] != want)]

            # ---- H4 zonalar (FVG/OB), ustma-ust zonalar birlashtiriladi ----
            zones = cluster(find_zones(h4c, pd.Timedelta(hours=4), now))
            nw = news_near(events, now)
            h4atr = float((h4c.h - h4c.l).rolling(ATR_LEN).mean().iloc[-1])

            if h4f is None:
                print(f"[{sym} H4] shakllanayotgan sham yo'q (bozor yopiq yoki ma'lumot kechikkan); "
                      f"zonalar={len(zones)}")
            else:
                price = float(h4f.c)
                print(f"[{sym} H4] trend={trend} sham={h4f.name} narx={fmt(sym, price)} zonalar={len(zones)}")
                for z in zones:
                    if not (h4f.l <= z["hi"] and h4f.h >= z["lo"]) and z.get("late") is None:
                        continue
                    if z["kind"] != want:
                        print(f"  O'TKAZILDI {sym} H4 {z['kind']} {z['what']} "
                              f"{fmt(sym, z['lo'])}-{fmt(sym, z['hi'])}: trendga qarshi (H4 trend={trend})")
                        continue
                    if PD_FILTER and eq is not None and not pd_ok(z, want, eq):
                        print(f"  O'TKAZILDI {sym} H4 {z['kind']} {z['what']} "
                              f"{fmt(sym, z['lo'])}-{fmt(sym, z['hi'])}: "
                              f"{'discount' if want == 'bull' else 'premium'} emas (EQ={fmt(sym, eq)})")
                        continue
                    keys = [f"{sym}|H4|{w}|{z['kind']}|{t}" for w, t in z["parts"]]
                    if all(k in state["alerted"] for k in keys):
                        continue
                    if NEWS_BLOCK and nw is not None:
                        print(f"  O'TKAZILDI {sym} H4: yangilik oynasi")
                        continue

                    icon = "🟢" if z["kind"] == "bull" else "🔴"
                    side = "Bullish" if z["kind"] == "bull" else "Bearish"
                    msg = (f"{icon} {sym} H4 | {side} {z['what']} ga kirdi\n"
                           f"Zona: {fmt(sym, z['lo'])} - {fmt(sym, z['hi'])}\n"
                           f"Narx: {fmt(sym, price)}\n"
                           f"H4 trend: {trend.upper()} ({struct}) | {plabel}: {fmt(sym, plevel)}")
                    if PD_FILTER and eq is not None:
                        msg += (f"\n{'Discount' if want == 'bull' else 'Premium'} zona ✅ | EQ (0.5): {fmt(sym, eq)} | "
                                f"H4 {'HH' if want == 'bull' else 'LL'}: {fmt(sym, ext)}")
                    if len(z["parts"]) > 1:
                        msg += f"\n({len(z['parts'])} ustma-ust zona birlashtirildi)"
                    if z.get("late") is not None:
                        hrs = max((now - z["late"]).total_seconds() / 3600, 0)
                        msg += f"\n🕒 Kech aniqlandi: zonaga ~{hrs:.0f} soat oldin kirilgan"
                    if MIN_DEPTH > 0:
                        msg += (f"\n⏳ Tasdiq: zona kamida {MIN_DEPTH * 100:.0f}% to'lgach "
                                f"M15 da sweep → MSS → FVG kutilmoqda")
                    else:
                        msg += "\n⏳ Tasdiq: M15 da sweep → MSS → FVG kutilmoqda"
                    msg += news_warn_line(nw, now)

                    chart = make_chart(with_forming(h4c, h4f), f"{sym} H4 | {side} {z['what']}", zone=z)
                    if notify(msg, chart):
                        state["alerted"].extend(k for k in keys if k not in state["alerted"])
                        t0 = z["late"] if z.get("late") is not None else h4f.name
                        state["pending"].append(dict(
                            key=keys[0], sym=sym, tf="H4", what=z["what"], kind=z["kind"],
                            lo=z["lo"], hi=z["hi"], h4atr=h4atr, ext=ext, eq=eq,
                            t0=pd.Timestamp(t0).isoformat(),
                            exp=(now + pd.Timedelta(days=PENDING_DAYS)).isoformat()))

            # ---- M15 tasdiq (sweep -> MSS -> FVG) va ENTRY ----
            process_pending(state, sym, now, h4c, m15c, events)
            process_entries(state, sym, now, h4c, m15c, m15f, events)
        except Exception as e:
            print(f"Xato {sym}:", repr(e))
            mark_data(state, sym, False)


def main():
    if not TOKEN or not CHAT_IDS:
        sys.exit("TG_TOKEN va TG_CHAT_ID o'rnatilmagan (GitHub Secrets)")
    state = load_state()
    if not state["alerted"] and not state["trend"]:
        send("✅ Swing alert bot ishga tushdi")
    now = pd.Timestamp.now(tz="UTC")
    try:
        run(state, now)
    finally:
        save_state(state)   # xato bo'lsa ham state yo'qolmasin (takroriy alert bo'lmasin)


if __name__ == "__main__":
    main()

