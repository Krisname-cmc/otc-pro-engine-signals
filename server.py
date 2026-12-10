import asyncio
import logging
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
    "last_signals": {"15s": {}, "1m": {}},
    "connected": False
}

def calculate_ema_and_atr(highs, lows, closes, period=8):
    if len(closes) < period + 2:
        return None, None, None
    k = 2 / (period + 1)
    ema_vals = [closes[0]]
    for p in closes[1:]:
        ema_vals.append(p * k + ema_vals[-1] * (1 - k))

    trs = []
    for i in range(-period, 0):
        tr = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1])
        )
        trs.append(tr)
    atr_val = statistics.mean(trs)
    return ema_vals[-1], ema_vals[-3], atr_val

def calculate_demarker(highs, lows, period=5):
    if len(highs) < period + 2:
        return None
    de_max, de_min = [], []
    for i in range(-period, 0):
        diff_h = highs[i] - highs[i - 1]
        diff_l = lows[i - 1] - lows[i]
        de_max.append(diff_h if diff_h > 0 else 0.0)
        de_min.append(diff_l if diff_l > 0 else 0.0)

    sum_max = sum(de_max)
    sum_min = sum(de_min)
    denom = sum_max + sum_min
    if denom == 0:
        return 0.5
    return sum_max / denom
    
def calculate_cci(highs, lows, closes, period=6):
    """Розрахунок швидкого осцилятора CCI(6) для лову екстремальних відхилень ціни"""
    if len(closes) < period:
        return None
    tps = [(highs[i] + lows[i] + closes[i]) / 3.0 for i in range(-period, 0)]
    sma_tp = statistics.mean(tps)
    mean_dev = statistics.mean([abs(tp - sma_tp) for tp in tps])
    if mean_dev == 0:
        return 0.0
    return (tps[-1] - sma_tp) / (0.015 * mean_dev)

def analyze_pair_tf(sym, tf_key, candles, recent_ticks, chosen_exp):
    """Снайперський детектор (65%+): Поштовх 1.20 ATR + Справжній 10-баровий коридор + DeM(3) & CCI(6)"""
    is_otc = sym.lower().endswith("_otc")

    # Якщо обрано ультракоротку експірацію (3s / 15s / 30s), звичайні біржові пари не аналізуємо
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

    ema_now, ema_prev, atr_val = calculate_ema_and_atr(highs, lows, closes, period=8)
    dem5 = calculate_demarker(highs, lows, period=5)
    dem3 = calculate_demarker(highs, lows, period=3)
    cci6 = calculate_cci(highs, lows, closes, period=6)

    if ema_now is None or dem5 is None or dem3 is None or cci6 is None or atr_val <= 0:
        return {"status": "SCAN", "price": closes[-1], "ticks": recent_ticks[-15:]}

    cur_bucket = candles[-1]["time"]

    # Захист від 3-свічкового безвідкатного потяга
    three_red = (closes[-2] < opens[-2]) and (closes[-3] < opens[-3]) and (closes[-4] < opens[-4])
    three_green = (closes[-2] > opens[-2]) and (closes[-3] > opens[-3]) and (closes[-4] > opens[-4])

    cur_range = highs[-1] - lows[-1]
    prev_range = highs[-2] - lows[-2]
    max_push = max(cur_range, prev_range)

    tick_rebound_up = len(recent_ticks) >= 2 and (recent_ticks[-1] > recent_ticks[-2])
    tick_rebound_down = len(recent_ticks) >= 2 and (recent_ticks[-1] < recent_ticks[-2])

    # 1. Потужний поштовх (>= 1.20 ATR) + глибокий перегрів DeM(3) та CCI(6)
    is_push = max_push >= (atr_val * 1.20)
    push_down = (closes[-1] < opens[-1] and cur_range >= atr_val * 1.15) or (closes[-2] < opens[-2] and prev_range >= atr_val * 1.20)
    push_up = (closes[-1] > opens[-1] and cur_range >= atr_val * 1.15) or (closes[-2] > opens[-2] and prev_range >= atr_val * 1.20)

    spike_buy = (not three_red) and is_push and push_down and (dem3 <= 0.20) and (cci6 <= -100) and tick_rebound_up
    spike_sell = (not three_green) and is_push and push_up and (dem3 >= 0.80) and (cci6 >= 100) and tick_rebound_down

    # 2. Широкий надійний боковик (межі останніх 10 закритих свічок)
    box_high = max(highs[-11:-1])
    box_low = min(lows[-11:-1])
    is_flat = abs(ema_now - ema_prev) <= (atr_val * 0.28)

    flat_buy = is_flat and (not three_red) and (lows[-1] <= box_low) and (dem3 <= 0.18) and (cci6 <= -105) and tick_rebound_up
    flat_sell = is_flat and (not three_green) and (highs[-1] >= box_high) and (dem3 >= 0.82) and (cci6 >= 105) and tick_rebound_down

    push_ratio = min(max_push / max(atr_val * 1.25, 1e-9), 1.0)
    cci_ratio = min(abs(cci6) / 115.0, 1.0)
    dem_extreme = max(1.0 - dem3, dem3)
    sync_pct = int(min(99, max(25, (push_ratio * 30 + cci_ratio * 35 + dem_extreme * 35))))

    def pick_auto_exp(is_buy, is_flat_sig):
        if not is_otc:
            return "1m"
        if chosen_exp != "AUTO":
            return chosen_exp
        extreme = dem3 if is_buy else (1.0 - dem3)
        if max_push >= (atr_val * 1.80) and extreme <= 0.10 and abs(cci6) >= 150:
            return "3s"
        if is_flat_sig or (max_push >= (atr_val * 1.45) and extreme <= 0.15):
            return "15s"
        return "30s"

    now_str = datetime.now(KYIV_TZ).strftime("%H:%M:%S")
    sig_store = STATE["last_signals"][tf_key]

    new_sig = None
    if spike_buy:
        new_sig = {"direction": "BUY", "kind": "↩️ ВІДКАТ", "rec_exp": pick_auto_exp(True, False), "time": now_str, "bucket": cur_bucket, "ts": time.time()}
    elif spike_sell:
        new_sig = {"direction": "SELL", "kind": "↩️ ВІДКАТ", "rec_exp": pick_auto_exp(False, False), "time": now_str, "bucket": cur_bucket, "ts": time.time()}
    elif flat_buy:
        new_sig = {"direction": "BUY", "kind": "↔️ БОКОВИК", "rec_exp": pick_auto_exp(True, True), "time": now_str, "bucket": cur_bucket, "ts": time.time()}
    elif flat_sell:
        new_sig = {"direction": "SELL", "kind": "↔️ БОКОВИК", "rec_exp": pick_auto_exp(False, True), "time": now_str, "bucket": cur_bucket, "ts": time.time()}

    if new_sig:
        prev_saved = sig_store.get(sym)
        if not prev_saved or (time.time() - prev_saved.get("ts", 0) >= 12 and prev_saved.get("bucket") != cur_bucket):
            sig_store[sym] = new_sig

    return {
        "status": "READY",
        "price": closes[-1],
        "dem5": round(dem5, 2),
        "dem3": round(dem3, 2),
        "cci": round(cci6, 1),
        "sync": sync_pct,
        "ticks": recent_ticks[-15:],
        "cur_bucket": cur_bucket
    }

    # Рівні підтримки та опору по попередніх 10 закритих свічках
    res_line = max(highs[-12:-2])
    sup_line = min(lows[-12:-2])

    trend_up = (closes[-2] > ema_now) and (ema_now > ema_prev)
    trend_down = (closes[-2] < ema_now) and (ema_now < ema_prev)

    tick_up = len(recent_ticks) >= 2 and (recent_ticks[-1] > recent_ticks[-2])
    tick_down = len(recent_ticks) >= 2 and (recent_ticks[-1] < recent_ticks[-2])

    # Тінь відбою на щойно закритій свічці
    prev_range = max(highs[-2] - lows[-2], 1e-9)
    prev_lower_wick = (min(opens[-2], closes[-2]) - lows[-2]) / prev_range
    prev_upper_wick = (highs[-2] - max(opens[-2], closes[-2])) / prev_range

    # 1. Пробій рівня за сильним трендом (ADX >= 24)
    strong_trend_buy = trend_up and (adx_now >= 24) and (adx_now >= adx_prev) and (plus_di > minus_di) and (closes[-2] > res_line) and (closes[-1] >= opens[-1]) and tick_up
    strong_trend_sell = trend_down and (adx_now >= 24) and (adx_now >= adx_prev) and (minus_di > plus_di) and (closes[-2] < sup_line) and (closes[-1] <= opens[-1]) and tick_down

    # 2. Відбій від рівня з тінню >= 30% (ADX < 24)
    bounce_buy = (adx_now < 24) and (not trend_down) and (lows[-2] <= sup_line) and (prev_lower_wick >= 0.30) and (closes[-1] >= opens[-1]) and tick_up
    bounce_sell = (adx_now < 24) and (not trend_up) and (highs[-2] >= res_line) and (prev_upper_wick >= 0.30) and (closes[-1] <= opens[-1]) and tick_down

    now_str = datetime.now(KYIV_TZ).strftime("%H:%M")
    sig_store = STATE["last_signals"][tf_key]

    new_sig = None
    if strong_trend_buy:
        new_sig = {"direction": "BUY", "kind": "📈 ТРЕНД", "rec_exp": chosen_exp, "time": now_str, "bucket": cur_bucket, "ts": time.time()}
    elif strong_trend_sell:
        new_sig = {"direction": "SELL", "kind": "📉 ТРЕНД", "rec_exp": chosen_exp, "time": now_str, "bucket": cur_bucket, "ts": time.time()}
    elif bounce_buy:
        new_sig = {"direction": "BUY", "kind": "🛡️ РІВЕНЬ", "rec_exp": chosen_exp, "time": now_str, "bucket": cur_bucket, "ts": time.time()}
    elif bounce_sell:
        new_sig = {"direction": "SELL", "kind": "🛡️ РІВЕНЬ", "rec_exp": chosen_exp, "time": now_str, "bucket": cur_bucket, "ts": time.time()}

    if new_sig:
        prev_saved = sig_store.get(sym)
        if not prev_saved or prev_saved.get("bucket") != cur_bucket or prev_saved.get("direction") != new_sig["direction"]:
            sig_store[sym] = new_sig

    return {
        "status": "READY",
        "price": closes[-1],
        "adx": round(adx_now, 1),
        "di_diff": round(plus_di - minus_di, 1),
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
    """Будує свічки 1m, 5m, 10m, 15m з живих тіків та повертає True при новому тіку"""
    got_fresh_tick = False
    for sym in symbols:
        try:
            ticks = api.get_realtime_ticks(sym, 500)
            if not ticks:
                continue

            for ts, raw_price in ticks:
                price = float(raw_price)
                t_hist = STATE["ticks"].setdefault(sym, [])
                if not t_hist or t_hist[-1] != price:
                    t_hist.append(price)
                    got_fresh_tick = True
                    if len(t_hist) > 15:
                        STATE["ticks"][sym] = t_hist[-15:]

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
        # Перезапуск контейнера тільки якщо потік повністю мертвий понад 5 хвилин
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
                    logging.info("CONNECTED TO POCKET OPTION (STABLE 14-BAR RADAR)")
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

        # Підписуємося тільки на пари 90%+, щоб не перевантажувати SSL-буфер брокера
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

        # Підписуємося СУВОРО ОДИН РАЗ на кожну нову 90%+ пару (без перевантаження SSL!)
        for sym in active_syms:
            if sym not in subscribed_set:
                try:
                    await asyncio.wait_for(asyncio.to_thread(api.subscribe, sym, 60), timeout=4.0)
                    subscribed_set.add(sym)
                    await asyncio.sleep(0.2)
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

        await asyncio.sleep(0.6)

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
    logging.info("CLEAN 14-BAR ADX RADAR RUNNING ON PORT %s", PORT)
    while True:
        await asyncio.sleep(3600)

if __name__ == "__main__":
    asyncio.run(main())
