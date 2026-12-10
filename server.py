import asyncio
import logging
import math
import os
import statistics
import time
from datetime import datetime
from zoneinfo import ZoneInfo
from aiohttp import web
from pocketoptionapi import PocketOption

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

PO_SSID = os.getenv("PO_SSID", "").strip()
PORT = int(os.getenv("PORT", "8080"))
KYIV_TZ = ZoneInfo("Europe/Kyiv")

FIAT_AND_METALS = {
    "EUR", "USD", "GBP", "JPY", "AUD", "CAD", "CHF", "NZD",
    "BRL", "CLP", "CNH", "COP", "IDR", "INR", "MXN", "PHP",
    "THB", "VND", "SGD", "HKD", "ZAR", "TRY", "PLN", "SEK",
    "NOK", "DKK", "HUF", "CZK", "ILS", "KRW", "MYR", "TWD",
    "XAU", "XAG", "XPT", "XPD"
}

TF_SECONDS = {
    "15s": 15,
    "1m": 60
}

STATE = {
    "api": None,
    "assets": {},
    "candles": {"15s": {}, "1m": {}},
    "ticks": {},
    "tick_times": {},
    "last_signals": {"15s": {}, "1m": {}},
    "connected": False
}

def calculate_wma(values, period):
    if len(values) < period:
        return None
    weights = list(range(1, period + 1))
    w_sum = sum(weights)
    return sum(v * w for v, w in zip(values[-period:], weights)) / w_sum

def calculate_hma(closes, period=5):
    """Швидка ковзна середня Халла HMA(5) для миттєвого визначення зламу напрямку"""
    half_p = max(1, period // 2)
    sqrt_p = max(1, int(round(math.sqrt(period))))
    if len(closes) < period + sqrt_p + 1:
        return None, None

    raw_hma_series = []
    for idx in range(period, len(closes) + 1):
        sub = closes[:idx]
        wma_half = calculate_wma(sub, half_p)
        wma_full = calculate_wma(sub, period)
        if wma_half is not None and wma_full is not None:
            raw_hma_series.append(2.0 * wma_half - wma_full)

    if len(raw_hma_series) < sqrt_p + 1:
        return None, None

    hma_now = calculate_wma(raw_hma_series, sqrt_p)
    hma_prev = calculate_wma(raw_hma_series[:-1], sqrt_p)
    return hma_now, hma_prev

def calculate_rsi(closes, period=2):
    """Ультрашвидкий RSI(2) Ларрі Коннорса для лову миттєвого виснаження"""
    if len(closes) < period + 1:
        return None
    gains, losses = [], []
    for i in range(-period, 0):
        diff = closes[i] - closes[i - 1]
        gains.append(diff if diff > 0 else 0.0)
        losses.append(-diff if diff < 0 else 0.0)
    avg_gain = statistics.mean(gains)
    avg_loss = statistics.mean(losses)
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))

def calculate_atr(highs, lows, closes, period=8):
    if len(closes) < period + 1:
        return None
    trs = []
    for i in range(-period, 0):
        tr = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1])
        )
        trs.append(tr)
    return statistics.mean(trs)

def calculate_demarker(highs, lows, period=3):
    if len(highs) < period + 2:
        return None
    de_max, de_min = [], []
    for i in range(-period, 0):
        diff_h = highs[i] - highs[i - 1]
        diff_l = lows[i - 1] - lows[i]
        de_max.append(diff_h if diff_h > 0 else 0.0)
        de_min.append(diff_l if diff_l > 0 else 0.0)
    denom = sum(de_max) + sum(de_min)
    return 0.5 if denom == 0 else (sum(de_max) / denom)

def calculate_cci(highs, lows, closes, period=6):
    if len(closes) < period:
        return None
    tps = [(highs[i] + lows[i] + closes[i]) / 3.0 for i in range(-period, 0)]
    sma_tp = statistics.mean(tps)
    mean_dev = statistics.mean([abs(tp - sma_tp) for tp in tps])
    return 0.0 if mean_dev == 0 else ((tps[-1] - sma_tp) / (0.015 * mean_dev))

def calculate_macd(closes, fast=6, slow=13, signal=4):
    """Швидкий MACD(6,13,4) для відображення гістограми імпульсу в реальному часі"""
    if len(closes) < slow + signal:
        return None
    k_fast = 2.0 / (fast + 1)
    k_slow = 2.0 / (slow + 1)
    k_sig = 2.0 / (signal + 1)

    ema_f = closes[0]
    ema_s = closes[0]
    macd_series = []

    for p in closes[1:]:
        ema_f = p * k_fast + ema_f * (1.0 - k_fast)
        ema_s = p * k_slow + ema_s * (1.0 - k_slow)
        macd_series.append(ema_f - ema_s)

    if len(macd_series) < signal:
        return None

    sig_val = macd_series[0]
    for m in macd_series[1:]:
        sig_val = m * k_sig + sig_val * (1.0 - k_sig)

    hist = macd_series[-1] - sig_val
    return round(hist * 100000, 1)

def analyze_pair_tf(sym, tf_key, candles, recent_ticks, chosen_exp):
    """Збалансований ультрашвидкий радар: RSI(2) + HMA(5) + Pin Bar + DeM(3) + CCI(6)"""
    is_otc = sym.lower().endswith("_otc")

    if not is_otc and chosen_exp in ("3s", "15s", "30s"):
        return {"status": "SKIP"}

    needed_bars = 12
    if not candles or len(candles) < needed_bars:
        return {
            "status": "WARMING",
            "collected": len(candles),
            "needed": needed_bars,
            "price": round(recent_ticks[-1], 5) if recent_ticks else None,
            "ticks": recent_ticks[-15:] if recent_ticks else []
        }

    opens = [float(x["open"]) for x in candles]
    highs = [float(x["high"]) for x in candles]
    lows = [float(x["low"]) for x in candles]
    closes = [float(x["close"]) for x in candles]

    atr_val = calculate_atr(highs, lows, closes, period=8)
    hma_now, hma_prev = calculate_hma(closes, period=5)
    rsi2 = calculate_rsi(closes, period=2)
    dem3 = calculate_demarker(highs, lows, period=3)
    cci6 = calculate_cci(highs, lows, closes, period=6)
    macd_val = calculate_macd(closes, fast=6, slow=13, signal=4)

    if None in (atr_val, hma_now, hma_prev, rsi2, dem3, cci6) or atr_val <= 0:
        return {"status": "SCAN", "price": closes[-1], "ticks": recent_ticks[-15:]}

    cur_bucket = candles[-1]["time"]

    t_times = STATE["tick_times"].get(sym, [])
    now_ts = time.time()
    tick_vel = sum(1 for t in t_times if (now_ts - t) <= 4.0)

    three_red = (closes[-2] < opens[-2]) and (closes[-3] < opens[-3]) and (closes[-4] < opens[-4])
    three_green = (closes[-2] > opens[-2]) and (closes[-3] > opens[-3]) and (closes[-4] > opens[-4])

    cur_range = max(highs[-1] - lows[-1], 1e-9)
    prev_range = max(highs[-2] - lows[-2], 1e-9)
    max_push = max(cur_range, prev_range)

    lower_wick = (min(opens[-1], closes[-1]) - lows[-1]) / cur_range
    upper_wick = (highs[-1] - max(opens[-1], closes[-1])) / cur_range

    # 1. Свічковий Pin Bar (тінь відмови >= 38% на свічці від 0.75 ATR)
    is_pin_buy = (cur_range >= atr_val * 0.75) and (lower_wick >= 0.38) and (dem3 <= 0.35)
    is_pin_sell = (cur_range >= atr_val * 0.75) and (upper_wick >= 0.38) and (dem3 >= 0.65)

    # 2. Імпульсний поштовх (>= 0.95 ATR) + осцилятори (RSI 2 / DeM 3 + CCI 6)
    is_push = max_push >= (atr_val * 0.95)
    push_down = (closes[-1] < opens[-1] and cur_range >= atr_val * 0.90) or (closes[-2] < opens[-2] and prev_range >= atr_val * 0.95)
    push_up = (closes[-1] > opens[-1] and cur_range >= atr_val * 0.90) or (closes[-2] > opens[-2] and prev_range >= atr_val * 0.95)

    tick_rebound_up = len(recent_ticks) >= 2 and (recent_ticks[-1] > recent_ticks[-2])
    tick_rebound_down = len(recent_ticks) >= 2 and (recent_ticks[-1] < recent_ticks[-2])

    osc_buy = ((rsi2 <= 15.0) or (dem3 <= 0.26)) and (cci6 <= -70)
    osc_sell = ((rsi2 >= 85.0) or (dem3 >= 0.74)) and (cci6 >= 70)

    imp_buy = (not three_red) and is_push and push_down and osc_buy and tick_rebound_up
    imp_sell = (not three_green) and is_push and push_up and osc_sell and tick_rebound_down

    buy_cond = (imp_buy or (not three_red and is_pin_buy)) and tick_rebound_up
    sell_cond = (imp_sell or (not three_green and is_pin_sell)) and tick_rebound_down

    rsi_score = max(100.0 - rsi2, rsi2) / 100.0
    cci_score = min(abs(cci6) / 100.0, 1.0)
    vel_score = min(tick_vel / 4.0, 1.0)
    sync_pct = int(min(99, max(28, (rsi_score * 35 + cci_score * 35 + vel_score * 30))))

    def pick_auto_exp(is_buy, has_pin):
        if not is_otc:
            return "1m"
        if chosen_exp != "AUTO":
            return chosen_exp
        extreme_rsi = (rsi2 <= 6.0) if is_buy else (rsi2 >= 94.0)
        if (max_push >= atr_val * 1.55 or has_pin) and extreme_rsi and tick_vel >= 2:
            return "3s"
        if max_push >= atr_val * 1.25 and abs(cci6) >= 100:
            return "15s"
        return "30s"

    now_str = datetime.now(KYIV_TZ).strftime("%H:%M:%S")
    sig_store = STATE["last_signals"][tf_key]

    new_sig = None
    if buy_cond:
        kind_tag = "📌 PIN-BAR" if is_pin_buy else "⚡ RSI2+CCI"
        new_sig = {"direction": "BUY", "kind": kind_tag, "rec_exp": pick_auto_exp(True, is_pin_buy), "time": now_str, "bucket": cur_bucket, "ts": now_ts}
    elif sell_cond:
        kind_tag = "📌 PIN-BAR" if is_pin_sell else "⚡ RSI2+CCI"
        new_sig = {"direction": "SELL", "kind": kind_tag, "rec_exp": pick_auto_exp(False, is_pin_sell), "time": now_str, "bucket": cur_bucket, "ts": now_ts}

    if new_sig:
        prev_saved = sig_store.get(sym)
        if not prev_saved or (now_ts - prev_saved.get("ts", 0) >= 10 and prev_saved.get("bucket") != cur_bucket):
            sig_store[sym] = new_sig

    return {
        "status": "READY",
        "price": closes[-1],
        "dem3": round(dem3, 2),
        "cci": round(cci6, 1),
        "rsi2": round(rsi2, 1),
        "macd": macd_val,
        "vel": tick_vel,
        "sync": sync_pct,
        "ticks": recent_ticks[-15:],
        "cur_bucket": cur_bucket
    }

def parse_assets(raw_assets):
    """Відбирає як звичайні біржові валютні пари/метали, так і OTC-пари"""
    result = {}
    if not isinstance(raw_assets, dict):
        return result
    for sym, item in raw_assets.items():
        if not isinstance(item, dict):
            continue
        s_str = str(sym)
        base_code = s_str[:-4].upper() if s_str.lower().endswith("_otc") else s_str.upper()
        if len(base_code) == 6 and base_code[:3] in FIAT_AND_METALS and base_code[3:] in FIAT_AND_METALS:
            payout = item.get("payout")
            is_avail = item.get("is_available", True)
            try:
                p_val = float(payout) if payout is not None else 0
            except Exception:
                p_val = 0
            result[s_str] = {"payout": p_val, "is_open": bool(is_avail)}
    return result
@web.middleware
async def cors_middleware(request, handler):
    if request.method == "OPTIONS":
        resp = web.Response()
    else:
        resp = await handler(request)
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "GET, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "*"
    return resp

async def handle_status(request):
    tf_key = request.query.get("tf", "15s").strip()
    if tf_key not in TF_SECONDS:
        tf_key = "15s"
    chosen_exp = request.query.get("exp", "AUTO").strip() or "AUTO"

    rows = []
    tf_candles_map = STATE["candles"][tf_key]
    tf_signals_map = STATE["last_signals"][tf_key]

    for sym, info in STATE["assets"].items():
        is_otc = sym.lower().endswith("_otc")
        # Якщо обрано 3s / 15s / 30s — показуємо і скануємо ТІЛЬКИ OTC-пари
        if not is_otc and chosen_exp in ("3s", "15s", "30s"):
            continue
        min_pay = 90 if is_otc else 75
        if info.get("is_open") and info.get("payout", 0) >= min_pay:
            c_list = tf_candles_map.get(sym, [])
            t_list = STATE["ticks"].get(sym, [])
            res = analyze_pair_tf(sym, tf_key, c_list, t_list, chosen_exp)
            if res.get("status") == "SKIP":
                continue
            last_sig = tf_signals_map.get(sym)
            if last_sig:
                if not is_otc:
                    last_sig = {**last_sig, "rec_exp": "1m"}
                elif chosen_exp != "AUTO":
                    last_sig = {**last_sig, "rec_exp": chosen_exp}
            is_fresh = bool(last_sig and res.get("cur_bucket") == last_sig.get("bucket"))
            rows.append({
                "symbol": sym,
                "payout": int(info["payout"]),
                "last_signal": last_sig,
                "is_fresh": is_fresh,
                **res
            })

    def sort_key(r):
        ls = r.get("last_signal")
        if r.get("is_fresh"):
            return (0, -(ls.get("ts", 0)))
        if ls:
            return (1, -(ls.get("ts", 0)))
        if r.get("status") == "READY":
            return (2, r["symbol"])
        return (3, r["symbol"])

    rows.sort(key=sort_key)

    return web.json_response({
        "connected": STATE["connected"],
        "tf": tf_key,
        "exp": chosen_exp,
        "time": datetime.now(KYIV_TZ).strftime("%H:%M:%S"),
        "rows": rows
    })

def update_all_symbols_sync(api, symbols):
    """Будує свічки 15s і 1m, записує ціну та точний час тіків (для Tick Velocity)"""
    got_fresh_tick = False
    now_local = time.time()
    for sym in symbols:
        try:
            ticks = api.get_realtime_ticks(sym, 5)
            if not ticks:
                continue
            ts, price = ticks[-1]
            price = float(price)

            t_hist = STATE["ticks"].setdefault(sym, [])
            if not t_hist or t_hist[-1] != price:
                t_hist.append(price)
                got_fresh_tick = True
                if len(t_hist) > 15:
                    STATE["ticks"][sym] = t_hist[-15:]

                tt_hist = STATE["tick_times"].setdefault(sym, [])
                tt_hist.append(now_local)
                if len(tt_hist) > 20:
                    STATE["tick_times"][sym] = tt_hist[-20:]

            for tf_key, sec in TF_SECONDS.items():
                bucket = int(ts // sec) * sec
                hist = STATE["candles"][tf_key].setdefault(sym, [])
                if not hist or hist[-1]["time"] < bucket:
                    hist.append({"time": bucket, "open": price, "high": price, "low": price, "close": price})
                    got_fresh_tick = True
                    if len(hist) > 40:
                        STATE["candles"][tf_key][sym] = hist[-40:]
                else:
                    cur = hist[-1]
                    cur["high"] = max(cur["high"], price)
                    cur["low"] = min(cur["low"], price)
                    cur["close"] = price
        except Exception:
            continue
    return got_fresh_tick

async def market_worker():
    last_tick_ts = time.time()
    subscribed_set = set()

    while True:
        if time.time() - last_tick_ts > 300:
            logging.error("WATCHDOG: NO TICKS FOR 300s — AUTO-RESTARTING CONTAINER")
            os._exit(1)

        api = STATE["api"]
        if api is None or not STATE["connected"]:
            if not PO_SSID:
                await asyncio.sleep(5)
                continue
            try:
                if api is not None:
                    try:
                        await asyncio.wait_for(asyncio.to_thread(api.disconnect_websocket), timeout=4.0)
                    except Exception:
                        pass
                new_api = PocketOption(PO_SSID)
                ok, err = await asyncio.wait_for(asyncio.to_thread(new_api.connect), timeout=12.0)
                if ok:
                    STATE["api"] = new_api
                    STATE["connected"] = True
                    subscribed_set = set()
                    last_tick_ts = time.time()
                    logging.info("CONNECTED TO POCKET OPTION (ULTRA-FAST RSI2 + HMA5 + PINBAR + CCI6 RADAR)")
                else:
                    STATE["connected"] = False
                    logging.error("PO AUTH ERROR: %s", err)
                    await asyncio.sleep(8)
                    continue
            except Exception as e:
                STATE["connected"] = False
                logging.error("CONNECT TIMEOUT/ERROR: %s", e)
                await asyncio.sleep(8)
                continue

        try:
            raw = await asyncio.wait_for(asyncio.to_thread(api.get_assets), timeout=5.0)
            parsed = parse_assets(raw)
            if parsed:
                STATE["assets"] = parsed
        except Exception:
            pass

        active_syms = sorted([
            s for s, info in STATE["assets"].items()
            if info.get("is_open") and info.get("payout", 0) >= (90 if s.lower().endswith("_otc") else 75)
        ])

        if not active_syms:
            await asyncio.sleep(2)
            continue

        for sym in active_syms:
            if sym not in subscribed_set:
                try:
                    await asyncio.wait_for(asyncio.to_thread(api.subscribe, sym, 60), timeout=4.0)
                    subscribed_set.add(sym)
                    await asyncio.sleep(0.35)
                except Exception:
                    pass

        try:
            got_tick = await asyncio.wait_for(
                asyncio.to_thread(update_all_symbols_sync, api, active_syms),
                timeout=8.0
            )
            if got_tick:
                last_tick_ts = time.time()
            elif time.time() - last_tick_ts > 25:
                logging.warning("NO TICKS FOR 25s — SOFT RECONNECT")
                STATE["connected"] = False
                continue
        except asyncio.TimeoutError:
            STATE["connected"] = False
            continue

        await asyncio.sleep(0.5)

async def on_startup(app):
    app["worker"] = asyncio.create_task(market_worker())

async def main():
    app = web.Application(middlewares=[cors_middleware])
    app.router.add_get("/api/status", handle_status)
    app.on_startup.append(on_startup)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logging.info("ULTRA-FAST RADAR RUNNING ON PORT %s", PORT)
    while True:
        await asyncio.sleep(3600)

if __name__ == "__main__":
    asyncio.run(main())
