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
    "1m": 60,
    "5m": 300,
    "10m": 600,
    "15m": 900
}

STATE = {
    "api": None,
    "assets": {},
    "candles": {"1m": {}, "5m": {}, "10m": {}, "15m": {}},
    "ticks": {},
    "last_signals": {"1m": {}, "5m": {}, "10m": {}, "15m": {}},
    "connected": False
}

def calculate_ema(closes, period=14):
    if len(closes) < period + 2:
        return None, None
    k = 2 / (period + 1)
    ema_vals = [closes[0]]
    for p in closes[1:]:
        ema_vals.append(p * k + ema_vals[-1] * (1 - k))
    return ema_vals[-1], ema_vals[-3]

def calculate_adx(highs, lows, closes, period=10):
    """Розрахунок ADX(10), +DI та -DI для вимірювання сили тренду"""
    if len(closes) < period * 2 + 2:
        return None, None, None, None

    trs, plus_dm, minus_dm = [], [], []
    for i in range(1, len(closes)):
        tr = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1])
        )
        up_move = highs[i] - highs[i - 1]
        down_move = lows[i - 1] - lows[i]

        p_dm = up_move if (up_move > down_move and up_move > 0) else 0.0
        m_dm = down_move if (down_move > up_move and down_move > 0) else 0.0

        trs.append(tr)
        plus_dm.append(p_dm)
        minus_dm.append(m_dm)

    dx_list = []
    p_di_last, m_di_last = 0.0, 0.0

    for idx in range(period - 1, len(trs)):
        atr_sum = sum(trs[idx - period + 1:idx + 1])
        if atr_sum == 0:
            dx_list.append(0.0)
            continue
        p_di = 100.0 * (sum(plus_dm[idx - period + 1:idx + 1]) / atr_sum)
        m_di = 100.0 * (sum(minus_dm[idx - period + 1:idx + 1]) / atr_sum)
        di_sum = p_di + m_di
        dx = 0.0 if di_sum == 0 else (100.0 * abs(p_di - m_di) / di_sum)
        dx_list.append(dx)
        p_di_last, m_di_last = p_di, m_di

    if len(dx_list) < period + 1:
        return None, None, None, None

    adx_now = statistics.mean(dx_list[-period:])
    adx_prev = statistics.mean(dx_list[-period - 1:-1])
    return adx_now, adx_prev, p_di_last, m_di_last

def analyze_pair_tf(sym, tf_key, candles, recent_ticks, chosen_exp):
    """Точний вхід на відкритті свічки (00-15 сек) для TF 1m -> EXP 1m: EMA(14) + ADX(10) + Рівні"""
    needed_bars = 22
    if not candles or len(candles) < needed_bars:
        return {
            "status": "WARMING",
            "collected": len(candles),
            "needed": needed_bars,
            "price": round(recent_ticks[-1], 5) if recent_ticks else None
        }

    opens = [float(x["open"]) for x in candles]
    highs = [float(x["high"]) for x in candles]
    lows = [float(x["low"]) for x in candles]
    closes = [float(x["close"]) for x in candles]

    ema_now, ema_prev = calculate_ema(closes, period=14)
    adx_now, adx_prev, plus_di, minus_di = calculate_adx(highs, lows, closes, period=10)

    if ema_now is None or adx_now is None:
        return {"status": "SCAN", "price": closes[-1]}

    cur_bucket = candles[-1]["time"]
    tf_sec = TF_SECONDS.get(tf_key, 60)
    sec_in_bar = int(time.time()) % tf_sec

    # Для 1m -> 1m заходимо ТІЛЬКИ у перші 14 секунд свічки, щоб угода закрилася разом зі свічкою!
    if tf_key == "1m" and sec_in_bar > 14:
        return {
            "status": "READY",
            "price": closes[-1],
            "adx": round(adx_now, 1),
            "di_diff": round(plus_di - minus_di, 1),
            "cur_bucket": cur_bucket
        }

    # Рівні підтримки та опору по попередніх 10 закритих свічках
    res_line = max(highs[-12:-2])
    sup_line = min(lows[-12:-2])

    trend_up = (closes[-2] > ema_now) and (ema_now > ema_prev)
    trend_down = (closes[-2] < ema_now) and (ema_now < ema_prev)

    tick_up = len(recent_ticks) >= 2 and (recent_ticks[-1] > recent_ticks[-2])
    tick_down = len(recent_ticks) >= 2 and (recent_ticks[-1] < recent_ticks[-2])

    # Тінь відбою на щойно закритій свічці (candles[-2])
    prev_range = max(highs[-2] - lows[-2], 1e-9)
    prev_lower_wick = (min(opens[-2], closes[-2]) - lows[-2]) / prev_range
    prev_upper_wick = (highs[-2] - max(opens[-2], closes[-2])) / prev_range

    # 1. Пробій рівня за сильним трендом (ADX >= 24) на відкритті нової свічки
    strong_trend_buy = trend_up and (adx_now >= 24) and (adx_now >= adx_prev) and (plus_di > minus_di) and (closes[-2] > res_line) and (closes[-1] >= opens[-1]) and tick_up
    strong_trend_sell = trend_down and (adx_now >= 24) and (adx_now >= adx_prev) and (minus_di > plus_di) and (closes[-2] < sup_line) and (closes[-1] <= opens[-1]) and tick_down

    # 2. Відбій від рівня з тінню >= 30% на щойно закритій свічці (ADX < 24)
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
    result = {}
    if not isinstance(raw_assets, dict):
        return result
    for sym, item in raw_assets.items():
        s_str = str(sym)
        if not (isinstance(item, dict) and s_str.lower().endswith("_otc")):
            continue
        base_code = s_str[:-4].upper()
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
    tf_key = request.query.get("tf", "1m").strip()
    if tf_key not in TF_SECONDS:
        tf_key = "1m"
    chosen_exp = request.query.get("exp", "1m").strip() or "1m"

    rows = []
    tf_candles_map = STATE["candles"][tf_key]
    tf_signals_map = STATE["last_signals"][tf_key]

    for sym, info in STATE["assets"].items():
        if info.get("is_open") and info.get("payout", 0) >= 90:
            c_list = tf_candles_map.get(sym, [])
            t_list = STATE["ticks"].get(sym, [])
            res = analyze_pair_tf(sym, tf_key, c_list, t_list, chosen_exp)
            last_sig = tf_signals_map.get(sym)
            if last_sig:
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

def fetch_initial_history_sync(api, sym):
    """Миттєво завантажує 20 попередніх свічок з історії брокера (підтримує всі формати ключів)"""
    try:
        time.sleep(0.8)  # Даємо брокеру 0.8с, щоб віддати пакет історичних свічок після subscribe
        raw_m1 = None
        if hasattr(api, "get_candles"):
            raw_m1 = api.get_candles(sym, 60, 350)

        # Якщо get_candles повернув пусто, перевіряємо внутрішній словник свічок клієнта
        if not raw_m1 and hasattr(api, "candles") and isinstance(api.candles, dict):
            raw_m1 = api.candles.get(sym) or api.candles.get(f"{sym}_60")

        if isinstance(raw_m1, dict):
            raw_m1 = list(raw_m1.values())

        if not raw_m1 or not isinstance(raw_m1, list):
            logging.info("History empty for %s (type=%s)", sym, type(raw_m1).__name__)
            return False

        parsed_m1 = []
        for item in raw_m1:
            if isinstance(item, dict):
                t_val = int(item.get("time") or item.get("timestamp") or item.get("ts") or item.get("at") or 0)
                if t_val > 10**11:  # Якщо час у мілісекундах — переводимо в секунди
                    t_val = t_val // 1000
                o_val = float(item.get("open") or item.get("o") or 0)
                h_val = float(item.get("high") or item.get("h") or 0)
                l_val = float(item.get("low") or item.get("l") or 0)
                c_val = float(item.get("close") or item.get("c") or 0)
            elif isinstance(item, (list, tuple)) and len(item) >= 5:
                t_val = int(item[0])
                if t_val > 10**11:
                    t_val = t_val // 1000
                o_val, c_val, h_val, l_val = float(item[1]), float(item[2]), float(item[3]), float(item[4])
            else:
                continue

            if t_val > 0 and c_val > 0:
                if h_val <= 0:
                    h_val = max(o_val, c_val)
                if l_val <= 0:
                    l_val = min(o_val, c_val)
                parsed_m1.append({"time": t_val, "open": o_val, "high": h_val, "low": l_val, "close": c_val})

        if len(parsed_m1) < 20:
            logging.info("History too short for %s: %s bars", sym, len(parsed_m1))
            return False

        parsed_m1.sort(key=lambda x: x["time"])

        for tf_key, sec in TF_SECONDS.items():
            buckets = {}
            for bar in parsed_m1:
                b_ts = (bar["time"] // sec) * sec
                if b_ts not in buckets:
                    buckets[b_ts] = {
                        "time": b_ts,
                        "open": bar["open"],
                        "high": bar["high"],
                        "low": bar["low"],
                        "close": bar["close"]
                    }
                else:
                    cur = buckets[b_ts]
                    cur["high"] = max(cur["high"], bar["high"])
                    cur["low"] = min(cur["low"], bar["low"])
                    cur["close"] = bar["close"]

            sorted_bars = [buckets[k] for k in sorted(buckets.keys())]
            if len(sorted_bars) >= 20:
                STATE["candles"][tf_key][sym] = sorted_bars[-20:]
        return True
    except Exception as e:
        logging.warning("History preload error for %s: %s", sym, e)
        return False

def update_all_symbols_sync(api, symbols):
    """Будує свічки 1m, 5m, 10m, 15m поверх завантаженої історії та повертає True при новому тіку"""
    got_fresh_tick = False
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

            for tf_key, sec in TF_SECONDS.items():
                bucket = int(ts // sec) * sec
                hist = STATE["candles"][tf_key].setdefault(sym, [])
                if not hist or hist[-1]["time"] < bucket:
                    hist.append({"time": bucket, "open": price, "high": price, "low": price, "close": price})
                    got_fresh_tick = True
                    if len(hist) > 50:
                        STATE["candles"][tf_key][sym] = hist[-50:]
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
    history_loaded_set = set()

    while True:
        if time.time() - last_tick_ts > 70:
            logging.error("WATCHDOG: NO TICKS FOR 70s — AUTO-RESTARTING CONTAINER")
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
                    history_loaded_set = set()
                    last_tick_ts = time.time()
                    logging.info("CONNECTED TO POCKET OPTION (INSTANT 20-BAR HISTORY + 2 LIVE)")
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
            if hasattr(api, "update_assets"):
                await asyncio.wait_for(asyncio.to_thread(api.update_assets), timeout=6.0)
            raw = await asyncio.wait_for(asyncio.to_thread(api.get_assets), timeout=5.0)
            parsed = parse_assets(raw)
            if parsed:
                STATE["assets"] = parsed
                for tf_k in TF_SECONDS:
                    for s_sym in list(STATE["last_signals"][tf_k].keys()):
                        if parsed.get(s_sym, {}).get("payout", 0) < 90:
                            STATE["last_signals"][tf_k].pop(s_sym, None)
        except asyncio.TimeoutError:
            STATE["connected"] = False
            continue
        except Exception:
            pass

        high_92_syms = sorted([
            s for s, info in STATE["assets"].items()
            if info.get("is_open") and info.get("payout", 0) >= 90
        ])

        if not high_92_syms:
            await asyncio.sleep(2)
            continue

        for sym in high_92_syms:
            if sym not in subscribed_set:
                try:
                    await asyncio.wait_for(asyncio.to_thread(api.subscribe, sym, 60), timeout=4.0)
                    subscribed_set.add(sym)
                    await asyncio.sleep(0.2)
                except Exception:
                    pass

            # Миттєве завантаження 20 попередніх свічок для кожної 92% пари
            if sym not in history_loaded_set:
                try:
                    loaded = await asyncio.wait_for(asyncio.to_thread(fetch_initial_history_sync, api, sym), timeout=6.0)
                    history_loaded_set.add(sym)
                    if loaded:
                        logging.info("Preloaded 20 historical bars for %s", sym)
                    await asyncio.sleep(0.15)
                except Exception:
                    history_loaded_set.add(sym)

        try:
            got_tick = await asyncio.wait_for(
                asyncio.to_thread(update_all_symbols_sync, api, high_92_syms),
                timeout=8.0
            )
            if got_tick:
                last_tick_ts = time.time()
            elif time.time() - last_tick_ts > 22:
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
    logging.info("MULTI-TF ADX RADAR RUNNING ON PORT %s", PORT)
    while True:
        await asyncio.sleep(3600)

if __name__ == "__main__":
    asyncio.run(main())
