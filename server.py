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
    """Детектор відкату після сильного поштовху (Spike + Reversal Tick) для швидких 3s / 15s входів"""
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

    # 1. Вимірюємо силу поштовху (поточної або попередньої свічки) відносно середнього діапазону ATR
    cur_range = highs[-1] - lows[-1]
    prev_range = highs[-2] - lows[-2]
    max_impulse = max(cur_range, prev_range)
    is_strong_push = max_impulse >= (atr_val * 1.55)

    # 2. Визначаємо напрямок поштовху (різке падіння чи різкий зліт)
    push_down = (closes[-1] < opens[-1] and cur_range >= atr_val * 1.45) or (closes[-2] < opens[-2] and prev_range >= atr_val * 1.55)
    push_up = (closes[-1] > opens[-1] and cur_range >= atr_val * 1.45) or (closes[-2] > opens[-2] and prev_range >= atr_val * 1.55)

    # 3. Фіксуємо початок відкату по живих тіках (2 кроки розвороту від піку!)
    tick_rebound_up = len(recent_ticks) >= 3 and (recent_ticks[-1] > recent_ticks[-2] >= recent_ticks[-3]) and (recent_ticks[-1] > lows[-1])
    tick_rebound_down = len(recent_ticks) >= 3 and (recent_ticks[-1] < recent_ticks[-2] <= recent_ticks[-3]) and (recent_ticks[-1] < highs[-1])

    # BUY на відкаті вгору після сильного поштовху вниз
    buy_cond = is_strong_push and push_down and (dem3 <= 0.16) and tick_rebound_up

    # SELL на відкаті вниз після сильного поштовху вгору
    sell_cond = is_strong_push and push_up and (dem3 >= 0.84) and tick_rebound_down

    now_str = datetime.now(KYIV_TZ).strftime("%H:%M:%S")
    sig_store = STATE["last_signals"][tf_key]

    if buy_cond:
        sig_data = {
            "direction": "BUY",
            "rec_exp": chosen_exp,
            "time": now_str,
            "bucket": cur_bucket,
            "ts": time.time()
        }
        prev_saved = sig_store.get(sym)
        # Захист від повторного дзвінка на тій самій свічці (мінімум 12 сек паузи на одну пару)
        if not prev_saved or (time.time() - prev_saved.get("ts", 0) >= 12 and prev_saved.get("bucket") != cur_bucket):
            sig_store[sym] = sig_data

    elif sell_cond:
        sig_data = {
            "direction": "SELL",
            "rec_exp": chosen_exp,
            "time": now_str,
            "bucket": cur_bucket,
            "ts": time.time()
        }
        prev_saved = sig_store.get(sym)
        if not prev_saved or (time.time() - prev_saved.get("ts", 0) >= 12 and prev_saved.get("bucket") != cur_bucket):
            sig_store[sym] = sig_data

    return {
        "status": "READY",
        "price": closes[-1],
        "dem5": round(dem5, 2),
        "dem3": round(dem3, 2),
        "cur_bucket": cur_bucket
    }

    prev_range = max(highs[-2] - lows[-2], 1e-9)
    prev_lower_wick = (min(opens[-2], closes[-2]) - lows[-2]) / prev_range
    prev_upper_wick = (highs[-2] - max(opens[-2], closes[-2])) / prev_range

    strong_move = prev_range >= (atr_val * 0.30)

    tick_up = len(recent_ticks) >= 2 and recent_ticks[-1] >= recent_ticks[-2]
    tick_down = len(recent_ticks) >= 2 and recent_ticks[-1] <= recent_ticks[-2]

    buy_cond = strong_move and (dem5 <= 0.20) and (prev_lower_wick >= 0.28) and (closes[-1] >= opens[-1]) and tick_up
    sell_cond = strong_move and (dem5 >= 0.80) and (prev_upper_wick >= 0.28) and (closes[-1] <= opens[-1]) and tick_down

    now_str = datetime.now(KYIV_TZ).strftime("%H:%M:%S" if tf_key == "15s" else "%H:%M")
    sig_store = STATE["last_signals"][tf_key]

    if buy_cond:
        sig_data = {
            "direction": "BUY",
            "rec_exp": chosen_exp,
            "time": now_str,
            "bucket": cur_bucket,
            "ts": time.time()
        }
        prev_saved = sig_store.get(sym)
        if not prev_saved or prev_saved.get("bucket") != cur_bucket or prev_saved.get("direction") != "BUY":
            sig_store[sym] = sig_data

    elif sell_cond:
        sig_data = {
            "direction": "SELL",
            "rec_exp": chosen_exp,
            "time": now_str,
            "bucket": cur_bucket,
            "ts": time.time()
        }
        prev_saved = sig_store.get(sym)
        if not prev_saved or prev_saved.get("bucket") != cur_bucket or prev_saved.get("direction") != "SELL":
            sig_store[sym] = sig_data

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
    rot_idx = 0
    last_tick_ts = time.time()

    while True:
        api = STATE["api"]
        if api is None or not STATE["connected"]:
            if not PO_SSID:
                await asyncio.sleep(5)
                continue
            try:
                if api is not None:
                    try:
                        await asyncio.to_thread(api.disconnect_websocket)
                    except Exception:
                        pass
                new_api = PocketOption(PO_SSID)
                ok, err = await asyncio.to_thread(new_api.connect)
                if ok:
                    STATE["api"] = new_api
                    STATE["connected"] = True
                    last_tick_ts = time.time()
                    logging.info("CONNECTED TO POCKET OPTION (SMART HEARTBEAT RADAR)")
                else:
                    STATE["connected"] = False
                    logging.error("PO AUTH ERROR: %s", err)
                    await asyncio.sleep(10)
                    continue
            except Exception as e:
                STATE["connected"] = False
                logging.error("CONNECT ERROR: %s", e)
                await asyncio.sleep(10)
                continue

        try:
            raw = await asyncio.to_thread(api.get_assets)
            parsed = parse_assets(raw)
            if parsed:
                STATE["assets"] = parsed
        except Exception:
            pass

        top_syms = sorted([
            s for s, info in STATE["assets"].items()
            if info.get("is_open") and info.get("payout", 0) >= 90
        ])

        if not top_syms:
            await asyncio.sleep(2)
            continue

        pair_batch = top_syms[rot_idx:rot_idx + 2]
        rot_idx = 0 if (rot_idx + 2) >= len(top_syms) else (rot_idx + 2)

        for sym in pair_batch:
            try:
                await asyncio.to_thread(api.subscribe, sym, 60)
                await asyncio.sleep(0.1)
            except Exception:
                pass

        got_tick = await asyncio.to_thread(update_all_symbols_sync, api, top_syms)
        if got_tick:
            last_tick_ts = time.time()
        elif time.time() - last_tick_ts > 20:
            # Якщо 20 секунд немає жодного нового тіка — сокет завис, перезапускаємо
            logging.warning("NO TICKS FOR 20s — RECONNECTING SOCKET")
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
    logging.info("MULTI-TF RADAR RUNNING ON PORT %s", PORT)
    while True:
        await asyncio.sleep(3600)


if __name__ == "__main__":
    asyncio.run(main())
