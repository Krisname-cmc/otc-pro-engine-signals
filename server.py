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
    "1m": 60,
    "5m": 300
}

STATE = {
    "api": None,
    "assets": {},
    "candles": {"15s": {}, "1m": {}, "5m": {}},
    "ticks": {},
    "last_signals": {"15s": {}, "1m": {}, "5m": {}},
    "connected": False
}


def calculate_ema_and_atr(highs, lows, closes, period=10):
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


def analyze_pair_tf(sym, tf_key, candles, recent_ticks, chosen_exp):
    """Подвійний радар: 1) ⚡ Швидкий ІМПУЛЬС (CALL/PUT за рухом) + 2) ↩️ ВІДКАТ після поштовху"""
    needed_bars = 10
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

    ema_now, ema_prev, atr_val = calculate_ema_and_atr(highs, lows, closes, period=8)
    dem5 = calculate_demarker(highs, lows, period=5)
    dem3 = calculate_demarker(highs, lows, period=3)

    if ema_now is None or dem5 is None or dem3 is None or atr_val <= 0:
        return {"status": "SCAN", "price": closes[-1]}

    cur_bucket = candles[-1]["time"]
    cur_range = highs[-1] - lows[-1]
    prev_range = highs[-2] - lows[-2]

    # --- РЕЖИМ 1: ⚡ ШВИДКИЙ ІМПУЛЬС (CALL / PUT за ходом пробою) ---
    # 3 тіки поспіль летять в один бік + ціна пробиває максимум/мінімум попередніх 4 свічок + тренд EMA(8)
    ticks_3_up = len(recent_ticks) >= 3 and (recent_ticks[-1] > recent_ticks[-2] > recent_ticks[-3])
    ticks_3_down = len(recent_ticks) >= 3 and (recent_ticks[-1] < recent_ticks[-2] < recent_ticks[-3])

    breakout_up = closes[-1] > max(highs[-5:-1]) and (closes[-1] > ema_now) and (ema_now > ema_prev)
    breakout_down = closes[-1] < min(lows[-5:-1]) and (closes[-1] < ema_now) and (ema_now < ema_prev)

    impulse_call = ticks_3_up and breakout_up and (cur_range >= atr_val * 0.75) and (0.55 <= dem5 <= 0.88)
    impulse_put = ticks_3_down and breakout_down and (cur_range >= atr_val * 0.75) and (0.12 <= dem5 <= 0.45)

    # --- РЕЖИМ 2: ↩️ ВІДКАТ ПІСЛЯ СИЛЬНОГО ПОШТОВХУ (еталонна формула) ---
    is_strong_push = max(cur_range, prev_range) >= (atr_val * 1.15)
    push_down = (closes[-1] < opens[-1] and cur_range >= atr_val * 1.10) or (closes[-2] < opens[-2] and prev_range >= atr_val * 1.15)
    push_up = (closes[-1] > opens[-1] and cur_range >= atr_val * 1.10) or (closes[-2] > opens[-2] and prev_range >= atr_val * 1.15)

    tick_rebound_up = len(recent_ticks) >= 2 and (recent_ticks[-1] > recent_ticks[-2])
    tick_rebound_down = len(recent_ticks) >= 2 and (recent_ticks[-1] < recent_ticks[-2])

    # Трендовий запобіжник: не ловимо відкат проти сильного руху EMA(8)
    not_strong_downtrend = not (closes[-1] < ema_now and ema_now < ema_prev)
    not_strong_uptrend = not (closes[-1] > ema_now and ema_now > ema_prev)

    rebound_buy = not_strong_downtrend and (not impulse_put) and is_strong_push and push_down and (dem3 <= 0.26) and tick_rebound_up
    rebound_sell = not_strong_uptrend and (not impulse_call) and is_strong_push and push_up and (dem3 >= 0.74) and tick_rebound_down

    now_str = datetime.now(KYIV_TZ).strftime("%H:%M:%S")
    sig_store = STATE["last_signals"][tf_key]

    new_sig = None
    if impulse_call:
        new_sig = {"direction": "BUY", "kind": "⚡ CALL", "rec_exp": chosen_exp, "time": now_str, "bucket": cur_bucket, "ts": time.time()}
    elif impulse_put:
        new_sig = {"direction": "SELL", "kind": "⚡ PUT", "rec_exp": chosen_exp, "time": now_str, "bucket": cur_bucket, "ts": time.time()}
    elif rebound_buy:
        new_sig = {"direction": "BUY", "kind": "↩️ ВІДКАТ", "rec_exp": chosen_exp, "time": now_str, "bucket": cur_bucket, "ts": time.time()}
    elif rebound_sell:
        new_sig = {"direction": "SELL", "kind": "↩️ ВІДКАТ", "rec_exp": chosen_exp, "time": now_str, "bucket": cur_bucket, "ts": time.time()}

    if new_sig:
        prev_saved = sig_store.get(sym)
        if not prev_saved or (time.time() - prev_saved.get("ts", 0) >= 10 and prev_saved.get("bucket") != cur_bucket):
            sig_store[sym] = new_sig

    return {
        "status": "READY",
        "price": closes[-1],
        "dem5": round(dem5, 2),
        "dem3": round(dem3, 2),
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
    tf_key = request.query.get("tf", "15s").strip()
    if tf_key not in TF_SECONDS:
        tf_key = "15s"
    chosen_exp = request.query.get("exp", "3s").strip() or "3s"

    rows = []
    tf_candles_map = STATE["candles"][tf_key]
    tf_signals_map = STATE["last_signals"][tf_key]

    for sym, info in STATE["assets"].items():
        if info.get("is_open") and info.get("payout", 0) >= 92:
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


def update_all_symbols_sync(api, symbols):
    """Оновлює свічки 15s, 1m, 5m і повертає True, якщо надійшов хоча б один живий тік"""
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
                    if len(hist) > 45:
                        STATE["candles"][tf_key][sym] = hist[-45:]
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
        # 1. Сторожовий таймер: якщо 70 сек немає жодного тіка — Railway сам чисто перезапустить контейнер за 5 сек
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
                    last_tick_ts = time.time()
                    logging.info("CONNECTED TO POCKET OPTION (AUTO-HEALING RADAR)")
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

        # 2. Оновлення каталогу активів із жорстким таймаутом 6 сек (захист від зависання)
        try:
            if hasattr(api, "update_assets"):
                await asyncio.wait_for(asyncio.to_thread(api.update_assets), timeout=6.0)
            raw = await asyncio.wait_for(asyncio.to_thread(api.get_assets), timeout=5.0)
            parsed = parse_assets(raw)
            if parsed:
                STATE["assets"] = parsed
                for tf_k in TF_SECONDS:
                    for s_sym in list(STATE["last_signals"][tf_k].keys()):
                        if parsed.get(s_sym, {}).get("payout", 0) < 92:
                            STATE["last_signals"][tf_k].pop(s_sym, None)
        except asyncio.TimeoutError:
            logging.warning("ASSETS TIMEOUT — RESETTING SOCKET")
            STATE["connected"] = False
            continue
        except Exception:
            pass

        high_92_syms = sorted([
            s for s, info in STATE["assets"].items()
            if info.get("is_open") and info.get("payout", 0) >= 92
        ])

        if not high_92_syms:
            await asyncio.sleep(2)
            continue

        # 3. Одноразова підписка з таймаутом на кожну нову 92% пару
        for sym in high_92_syms:
            if sym not in subscribed_set:
                try:
                    await asyncio.wait_for(asyncio.to_thread(api.subscribe, sym, 60), timeout=4.0)
                    subscribed_set.add(sym)
                    await asyncio.sleep(0.2)
                except Exception:
                    pass

        # 4. Зчитування свічок із захистом від зависання потоку (таймаут 8 сек)
        try:
            got_tick = await asyncio.wait_for(
                asyncio.to_thread(update_all_symbols_sync, api, high_92_syms),
                timeout=8.0
            )
            if got_tick:
                last_tick_ts = time.time()
            elif time.time() - last_tick_ts > 22:
                logging.warning("NO TICKS FOR 22s — RECONNECTING SOCKET")
                STATE["connected"] = False
                continue
        except asyncio.TimeoutError:
            logging.warning("TICKS READ TIMEOUT — RECONNECTING SOCKET")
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
    logging.info("MULTI-TF RADAR RUNNING ON PORT %s", PORT)
    while True:
        await asyncio.sleep(3600)


if __name__ == "__main__":
    asyncio.run(main())
