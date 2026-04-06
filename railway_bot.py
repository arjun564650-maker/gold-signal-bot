"""
GOLD SIGNAL BOT — Railway Deployment
=====================================
Runs 24/7 on Railway (Linux).
- Fetches live XAUUSD data from Twelve Data API
- Detects V12 Overnight Fade + V16 Wyckoff setups
- Posts signals to Telegram automatically
- No MT5 needed — you place trades manually on seeing the alert

Run locally : python railway_bot.py
Deploy      : push to GitHub → connect to Railway
"""

import requests
import pandas as pd
import numpy as np
import pytz
import time
import os
import csv
from datetime import datetime, timedelta, date
import warnings
warnings.filterwarnings('ignore')

# ── CONFIG ────────────────────────────────────────────────────────────────────

TD_API_KEY   = os.environ.get("TD_API_KEY", "43f94151e4544a88a5b807edf2d16aa1")
TG_TOKEN     = os.environ.get("TG_TOKEN",   "8435320735:AAFjTfo40orM5GsUAugN5-iMR1iM4QvvpnQ")
TG_CHANNEL   = os.environ.get("TG_CHANNEL", "-1003703465097")

SYMBOL       = "XAU/USD"
NY           = pytz.timezone("America/New_York")
LOG_FILE     = "logs/live_signals.csv"

RISK_PCT       = 0.0075
MAX_TRADES_DAY = 3

# V12 params
V12_HOLD_LOW     = 2
V12_HOLD_HIGH    = 4
V12_STOP_MULT    = 0.10
V12_TARGET_MULT  = 0.35
V12_MIN_RR       = 2.0
V12_TREND_SKIP   = 0.5
V12_RANGE_MIN    = 0.25
V12_ATR_HIGH     = 30
V12_ATR_LOW      = 15
V12_ENTRY_CUTOFF = 12

# V16 params
V16_LOOKBACK   = 16
V16_RANGE_MIN  = 0.50
V16_RANGE_MAX  = 1.80
V16_STOP_BUF   = 0.08
V16_TARGET_RR  = 2.5
V16_EMA_SHORT  = 0.5
V16_EMA_LONG   = 0.5
V16_DOWN_BLOCK = -1.5
V16_ENTRY_END  = 14

# ── TELEGRAM ──────────────────────────────────────────────────────────────────

def send_telegram(msg):
    url = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
    try:
        r = requests.post(url, json={
            "chat_id": TG_CHANNEL,
            "text": msg,
            "parse_mode": "HTML"
        }, timeout=10)
        if r.status_code == 200:
            print(f"[TG] Sent OK")
        else:
            print(f"[TG] Failed: {r.text}")
    except Exception as e:
        print(f"[TG] Error: {e}")

# ── TWELVE DATA ───────────────────────────────────────────────────────────────

def fetch_bars(interval="5min", bars=500):
    """Fetch OHLCV bars from Twelve Data"""
    url = "https://api.twelvedata.com/time_series"
    params = {
        "symbol":      SYMBOL,
        "interval":    interval,
        "outputsize":  bars,
        "apikey":      TD_API_KEY,
        "timezone":    "America/New_York",
        "format":      "JSON"
    }
    try:
        r = requests.get(url, params=params, timeout=15)
        data = r.json()
        if "values" not in data:
            print(f"[TD] Error: {data.get('message', 'unknown')}")
            return None
        df = pd.DataFrame(data["values"])
        df["datetime"] = pd.to_datetime(df["datetime"])
        df = df.set_index("datetime")
        df.index = df.index.tz_localize(NY)
        df = df.rename(columns={"open":"Open","high":"High","low":"Low","close":"Close"})
        df = df[["Open","High","Low","Close"]].astype(float)
        df = df.sort_index()
        print(f"[TD] Fetched {len(df)} {interval} bars | Last: {df.index[-1].strftime('%Y-%m-%d %H:%M')}")
        return df
    except Exception as e:
        print(f"[TD] Fetch error: {e}")
        return None

# ── INDICATORS ────────────────────────────────────────────────────────────────

def build_daily(df5):
    daily = df5.resample("1D").agg(
        High=("High","max"), Low=("Low","min"), Close=("Close","last")
    ).dropna()
    prev_c = daily["Close"].shift(1)
    tr = pd.concat([
        daily["High"] - daily["Low"],
        (daily["High"] - prev_c).abs(),
        (daily["Low"]  - prev_c).abs(),
    ], axis=1).max(axis=1)
    daily["atr"]     = tr.rolling(20).mean()
    daily["highn"]   = daily["High"].rolling(15).max()
    daily["ema20"]   = daily["Close"].ewm(span=20, adjust=False).mean()
    daily["ema50"]   = daily["Close"].ewm(span=50, adjust=False).mean()
    daily["ema_gap"] = (daily["ema20"] - daily["ema50"]) / daily["ema50"] * 100
    return daily

def get_stats(daily, today):
    prior = daily[daily.index.date < today]
    return prior.iloc[-1] if len(prior) > 0 else None

# ── V12 DETECTION ─────────────────────────────────────────────────────────────

def check_v12(df5, daily, today):
    stats = get_stats(daily, today)
    if stats is None: return None

    atr     = float(stats["atr"])
    highn   = float(stats["highn"])
    ema_gap = float(stats["ema_gap"])

    if pd.isna(atr) or atr < 0.5: return None
    if pd.isna(highn):             return None
    if pd.isna(ema_gap):           return None

    reg = "HIGH" if atr >= V12_ATR_HIGH else ("MED" if atr >= V12_ATR_LOW else "LOW")
    if reg == "MED":               return None
    if ema_gap > V12_TREND_SKIP:   return None

    prev = (pd.Timestamp(today) - pd.Timedelta(days=1)).date()
    try:
        asia = df5[
            (df5.index >= NY.localize(datetime.combine(prev, datetime.min.time().replace(hour=18)))) &
            (df5.index <  NY.localize(datetime.combine(today, datetime.min.time().replace(hour=3))))
        ]
        london = df5[
            (df5.index >= NY.localize(datetime.combine(today, datetime.min.time().replace(hour=3)))) &
            (df5.index <  NY.localize(datetime.combine(today, datetime.min.time().replace(hour=8))))
        ]
    except Exception:
        return None

    if len(asia) < 6 or len(london) < 4: return None

    asia_high   = float(asia["High"].max())
    london_high = float(london["High"].max())
    on_low      = float(min(asia["Low"].min(), london["Low"].min()))
    on_range    = max(asia_high, london_high) - on_low

    if on_range < V12_RANGE_MIN * atr:          return None
    if london_high <= asia_high:                 return None
    if (london_high - asia_high) > 0.40 * atr:  return None
    if london_high >= highn * 0.999:             return None

    on_high    = london_high
    stop_short = on_high + V12_STOP_MULT * atr
    hold_bars  = V12_HOLD_HIGH if reg == "HIGH" else V12_HOLD_LOW

    now_ny  = datetime.now(NY)
    ny_bars = df5[
        (df5.index >= NY.localize(datetime.combine(today, datetime.min.time().replace(hour=8)))) &
        (df5.index <= now_ny)
    ]
    if len(ny_bars) < 3: return None

    above    = 0
    low_ever = False

    for ts, bar in ny_bars.iterrows():
        if ts.hour >= V12_ENTRY_CUTOFF: break
        c = float(bar["Close"])
        if float(bar["Low"]) < on_low: low_ever = True
        if c > on_high:
            above += 1
        else:
            if above >= hold_bars and not low_ever:
                entry = c
                stop  = stop_short
                diff  = stop - entry
                if diff <= 0: above = 0; continue
                tgt   = entry - V12_TARGET_MULT * atr
                rr    = (entry - tgt) / diff
                if rr < V12_MIN_RR: above = 0; continue
                return {
                    "strategy": "V12", "dir": "SHORT",
                    "entry": round(entry,2), "stop": round(stop,2),
                    "target": round(tgt,2), "rr": round(rr,2),
                    "atr": round(atr,2), "regime": reg,
                    "on_high": round(on_high,2), "on_low": round(on_low,2),
                    "ema_gap": round(ema_gap,2),
                }
            else:
                above = 0
    return None

# ── V16 DETECTION ─────────────────────────────────────────────────────────────

def check_v16(df5, daily, today):
    stats = get_stats(daily, today)
    if stats is None: return None

    atr     = float(stats["atr"])
    highn   = float(stats["highn"])
    ema_gap = float(stats["ema_gap"])

    if pd.isna(atr) or atr < 0.5: return None
    if pd.isna(highn):             return None
    if pd.isna(ema_gap):           return None
    if ema_gap < V16_DOWN_BLOCK:   return None

    now_ny = datetime.now(NY)
    if now_ny.hour < 8 or now_ny.hour >= V16_ENTRY_END: return None

    df30 = df5.resample("30min").agg(
        Open=("Open","first"), High=("High","max"),
        Low=("Low","min"),     Close=("Close","last")
    ).dropna()

    today_bars = df30[df30.index.date == today]
    if len(today_bars) < 2: return None

    all_bars = df30[df30.index <= today_bars.index[-1]]
    if len(all_bars) < V16_LOOKBACK + 2: return None

    r_bars      = all_bars.iloc[-(V16_LOOKBACK+1):-1]
    range_high  = float(r_bars["High"].max())
    range_low   = float(r_bars["Low"].min())
    range_width = range_high - range_low

    if range_width < V16_RANGE_MIN * atr: return None
    if range_width > V16_RANGE_MAX * atr: return None

    prev_bar  = all_bars.iloc[-2]
    curr_bar  = all_bars.iloc[-1]
    prev_c    = float(prev_bar["Close"])
    curr_c    = float(curr_bar["Close"])
    prev_high = float(prev_bar["High"])
    prev_low  = float(prev_bar["Low"])

    # Upthrust SHORT
    if prev_c > range_high and curr_c <= range_high:
        if ema_gap > V16_EMA_SHORT:         return None
        if range_high >= highn * 0.999:     return None
        entry  = curr_c
        stop   = prev_high + V16_STOP_BUF * atr
        risk   = stop - entry
        if risk <= 0: return None
        target = entry - V16_TARGET_RR * risk
        return {
            "strategy": "V16", "dir": "SHORT",
            "entry": round(entry,2), "stop": round(stop,2),
            "target": round(target,2), "rr": V16_TARGET_RR,
            "atr": round(atr,2), "ema_gap": round(ema_gap,2),
            "range_high": round(range_high,2), "range_low": round(range_low,2),
        }

    # Spring LONG
    if prev_c < range_low and curr_c >= range_low:
        if ema_gap < -V16_EMA_LONG:         return None
        entry  = curr_c
        stop   = prev_low - V16_STOP_BUF * atr
        risk   = entry - stop
        if risk <= 0: return None
        target = entry + V16_TARGET_RR * risk
        return {
            "strategy": "V16", "dir": "LONG",
            "entry": round(entry,2), "stop": round(stop,2),
            "target": round(target,2), "rr": V16_TARGET_RR,
            "atr": round(atr,2), "ema_gap": round(ema_gap,2),
            "range_high": round(range_high,2), "range_low": round(range_low,2),
        }

    return None

# ── SIGNAL MESSAGE ────────────────────────────────────────────────────────────

def format_signal(s, signal_num):
    strat = "Overnight Fade" if s["strategy"] == "V12" else (
            "Wyckoff Upthrust" if s["dir"] == "SHORT" else "Wyckoff Spring")

    if s["strategy"] == "V12":
        why = (f"London swept Asia high ({s['on_high']}) and held outside for multiple bars. "
               f"NY open reversal confirmed. EMA gap {s['ema_gap']:+.2f}% — not in uptrend. "
               f"ATR regime: {s['regime']}.")
    else:
        why = (f"Intraday range {s['range_low']} \u2013 {s['range_high']} established. "
               f"Price broke {'above' if s['dir'] == 'SHORT' else 'below'} range then closed back inside. "
               f"EMA gap {s['ema_gap']:+.2f}%.")

    action = "SELL" if s["dir"] == "SHORT" else "BUY"

    return (
        f"\u26a1 <b>XAUUSD \u2014 {s['dir']} SIGNAL #{signal_num}</b>  ({strat})\n"
        f"\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\n"
        f"\ud83d\udccd Entry    : <b>{s['entry']}</b>\n"
        f"\ud83d\uded1 Stop     : <b>{s['stop']}</b>\n"
        f"\ud83c\udfaf Target   : <b>{s['target']}</b>\n"
        f"\ud83d\udcca RR       : <b>{s['rr']}R</b>  |  Risk: 0.75%\n"
        f"\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\n"
        f"<b>WHY:</b> {why}\n"
        f"\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\n"
        f"\u26a0\ufe0f Place {action} manually on MT5.\n"
        f"\u26a0\ufe0f Invalidated if price closes {'above' if s['dir'] == 'SHORT' else 'below'} {s['stop']}\n"
        f"\ud83d\udccb Post-trade review will follow at NY close."
    )

# ── LOGGING ───────────────────────────────────────────────────────────────────

def log_signal(data):
    os.makedirs("logs", exist_ok=True)
    file_exists = os.path.exists(LOG_FILE)
    with open(LOG_FILE, "a", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=data.keys())
        if not file_exists:
            writer.writeheader()
        writer.writerow(data)

# ── MAIN LOOP ─────────────────────────────────────────────────────────────────

def main():
    print("\n" + "="*55)
    print("  GOLD SIGNAL BOT — Railway Edition")
    print("  V12 Overnight Fade + V16 Wyckoff")
    print("  Twelve Data | Telegram | No MT5 needed")
    print("="*55)

    send_telegram(
        "\ud83e\udd16 <b>Gold Signal Bot started.</b>\n"
        "Monitoring XAUUSD for V12 + V16 setups.\n"
        "Signals will be posted here automatically.\n"
        "Place trades manually on MT5 when alert fires."
    )

    today_trades  = {}
    last_v12_date = None
    last_v16_bar  = None
    signal_count  = 0
    df5_cache     = None
    last_fetch    = None

    print("\n[BOT] Running. Checking every 60 seconds...\n")

    while True:
        try:
            now_ny  = datetime.now(NY)
            today   = now_ny.date()
            hour    = now_ny.hour
            day_str = str(today)

            # Fetch fresh data every 5 minutes
            if last_fetch is None or (now_ny - last_fetch).seconds >= 300:
                df5 = fetch_bars(interval="5min", bars=500)
                if df5 is not None:
                    df5_cache  = df5
                    last_fetch = now_ny
                elif df5_cache is not None:
                    df5 = df5_cache
                else:
                    print("[BOT] No data yet. Waiting...")
                    time.sleep(60)
                    continue
            else:
                df5 = df5_cache

            daily     = build_daily(df5)
            day_count = today_trades.get(day_str, 0)

            # Outside trading hours
            if hour < 8 or hour >= 16:
                print(f"[BOT] {now_ny.strftime('%H:%M')} NY — outside hours. Sleeping 5 min...")
                time.sleep(300)
                continue

            # Max trades reached
            if day_count >= MAX_TRADES_DAY:
                print(f"[BOT] Max {MAX_TRADES_DAY} trades done today. Sleeping...")
                time.sleep(300)
                continue

            # ── V12 CHECK ────────────────────────────────────────
            if hour < 12 and last_v12_date != today:
                v12 = check_v12(df5, daily, today)
                if v12:
                    signal_count += 1
                    print(f"[V12] SETUP! {v12['dir']} | Entry: {v12['entry']} | Stop: {v12['stop']} | Target: {v12['target']}")
                    send_telegram(format_signal(v12, signal_count))
                    today_trades[day_str] = day_count + 1
                    day_count += 1
                    log_signal({
                        "signal_num": signal_count,
                        "date": str(today),
                        "time": now_ny.strftime("%H:%M"),
                        "strategy": "V12", "dir": v12["dir"],
                        "entry": v12["entry"], "stop": v12["stop"],
                        "target": v12["target"], "rr": v12["rr"],
                        "atr": v12["atr"], "ema_gap": v12["ema_gap"],
                        "outcome": "OPEN", "pnl": ""
                    })
                last_v12_date = today

            # ── V16 CHECK ────────────────────────────────────────
            if hour < 14 and day_count < MAX_TRADES_DAY:
                current_30 = now_ny.replace(
                    minute=(now_ny.minute // 30)*30, second=0, microsecond=0
                )
                if last_v16_bar != current_30:
                    v16 = check_v16(df5, daily, today)
                    if v16:
                        signal_count += 1
                        print(f"[V16] SETUP! {v16['dir']} | Entry: {v16['entry']} | Stop: {v16['stop']} | Target: {v16['target']}")
                        send_telegram(format_signal(v16, signal_count))
                        today_trades[day_str] = day_count + 1
                        day_count += 1
                        log_signal({
                            "signal_num": signal_count,
                            "date": str(today),
                            "time": now_ny.strftime("%H:%M"),
                            "strategy": "V16", "dir": v16["dir"],
                            "entry": v16["entry"], "stop": v16["stop"],
                            "target": v16["target"], "rr": v16["rr"],
                            "atr": v16["atr"], "ema_gap": v16["ema_gap"],
                            "outcome": "OPEN", "pnl": ""
                        })
                    last_v16_bar = current_30

            print(f"[BOT] {now_ny.strftime('%H:%M')} NY | Trades today: {day_count}/{MAX_TRADES_DAY} | Total signals: {signal_count}")
            time.sleep(60)

        except KeyboardInterrupt:
            print("\n[BOT] Stopped.")
            send_telegram("\ud83d\udd34 Gold Signal Bot stopped.")
            break
        except Exception as e:
            print(f"[BOT] Error: {e}")
            time.sleep(60)

if __name__ == "__main__":
    main()
