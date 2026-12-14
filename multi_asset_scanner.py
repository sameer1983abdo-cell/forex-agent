from datetime import datetime, timezone
import json
import time
import urllib.request

ASSETS = {
    "EURUSD": "EURUSD=X",
    "GBPUSD": "GBPUSD=X",
    "GBPJPY": "GBPJPY=X",
    "XAUUSD": "GC=F",
    "BTCUSD": "BTC-USD",
}

RISK_CONFIG = {
    "EURUSD": {"sl_pips": 30, "tp_pips": 60, "half_tp_be": True, "be_buffer_pips": 3, "max_ext_pct": 1.2},
    "GBPUSD": {"sl_pips": 35, "tp_pips": 70, "half_tp_be": True, "be_buffer_pips": 4, "max_ext_pct": 1.4},
    "GBPJPY": {"sl_pips": 50, "tp_pips": 100, "half_tp_be": True, "be_buffer_pips": 6, "max_ext_pct": 1.8},
    "XAUUSD": {"sl_pips": 80, "tp_pips": 160, "half_tp_be": True, "be_buffer_pips": 8, "max_ext_pct": 1.5},
    "BTCUSD": {"sl_pips": 250, "tp_pips": 500, "half_tp_be": True, "be_buffer_pips": 25, "max_ext_pct": 2.5},
}

SIGNAL_FILE = "signal.json"
LOG_FILE = "trade_signals_log.txt"


def fetch_yahoo_candles(ticker: str, range_str: str = "10d", interval: str = "1h") -> list[dict]:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?range={range_str}&interval={interval}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    result = data["chart"]["result"][0]
    timestamps = result.get("timestamp") or []
    quote = result["indicators"]["quote"][0]
    opens = quote.get("open") or []
    highs = quote.get("high") or []
    lows = quote.get("low") or []
    closes = quote.get("close") or []

    candles = []
    for ts, o, h, l, c in zip(timestamps, opens, highs, lows, closes):
        if None in (ts, o, h, l, c):
            continue
        candles.append({
            "ts": int(ts),
            "open": float(o),
            "high": float(h),
            "low": float(l),
            "close": float(c),
        })
    return candles


def sma(values: list[float], period: int) -> float | None:
    if len(values) < period:
        return None
    return sum(values[-period:]) / period


def rsi(values: list[float], period: int = 21) -> float | None:
    if len(values) <= period:
        return None
    gains, losses = [], []
    for i in range(-period, 0):
        diff = values[i] - values[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))
    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def is_late_or_counter_stretch(candles: list[dict], action: str, max_ext_pct: float) -> tuple[bool, str]:
    if len(candles) < 6:
        return False, "ok"

    closes = [c["close"] for c in candles]
    last_close = closes[-1]
    prev_close = closes[-2]
    lookback_min = min(c["low"] for c in candles[-5:])
    lookback_max = max(c["high"] for c in candles[-5:])

    move_from_base_pct = abs(last_close - closes[-4]) / max(closes[-4], 1e-9) * 100.0
    if move_from_base_pct > max_ext_pct:
        return True, f"extended_move_{move_from_base_pct:.2f}pct"

    if action == "BUY" and last_close < prev_close and last_close <= lookback_min:
        return True, "buying_into_fresh_breakdown"

    if action == "SELL" and last_close > prev_close and last_close >= lookback_max:
        return True, "selling_into_fresh_breakout"

    return False, "ok"


def evaluate_asset(asset: str, ticker: str) -> dict:
    candles = fetch_yahoo_candles(ticker)
    cfg = RISK_CONFIG[asset]
    candle_count = len(candles)

    if candle_count < 105:
        return {
            "asset": asset,
            "status": "WAIT",
            "action": "NONE",
            "reason": "insufficient_candles",
            "candle_ts": candles[-1]["ts"] if candles else 0,
            "diagnostics": {
                "candle_count": candle_count,
                "minimum_required_candles": 105,
                "indicator_status": "not_calculated",
                "blocking_reasons": ["insufficient_candles"],
            },
        }

    closes = [c["close"] for c in candles]
    sma30_prev = sma(closes[:-1], 30)
    sma100_prev = sma(closes[:-1], 100)
    sma30_curr = sma(closes, 30)
    sma100_curr = sma(closes, 100)
    sma200_curr = sma(closes, 200) if candle_count >= 200 else sma100_curr
    rsi21 = rsi(closes, 21)

    # Diagnostics only: retain the exact original entry conditions below.
    sma200_source = "SMA200" if candle_count >= 200 else "SMA100_fallback"
    trend_reference = sma200_curr or sma100_curr
    indicators_ready = None not in (sma30_prev, sma100_prev, sma30_curr, sma100_curr, rsi21)

    bullish_cross = False
    bearish_cross = False
    if indicators_ready:
        bullish_cross = sma30_prev <= sma100_prev and sma30_curr > sma100_curr
        bearish_cross = sma30_prev >= sma100_prev and sma30_curr < sma100_curr

    buy_rsi_pass = rsi21 is not None and rsi21 >= 48
    sell_rsi_pass = rsi21 is not None and rsi21 <= 52
    buy_trend_pass = trend_reference is not None and closes[-1] >= trend_reference * 0.992
    sell_trend_pass = trend_reference is not None and closes[-1] <= trend_reference * 1.008

    action = "NONE"
    reason = "no_crossover"

    if indicators_ready:
        if bullish_cross and rsi21 >= 48 and closes[-1] >= (sma200_curr or sma100_curr) * 0.992:
            action = "BUY"
            reason = "ENSEMBLE_30_100_RSI21_BUY"
        elif bearish_cross and rsi21 <= 52 and closes[-1] <= (sma200_curr or sma100_curr) * 1.008:
            action = "SELL"
            reason = "ENSEMBLE_30_100_RSI21_SELL"

    blocking_reasons = []
    if not indicators_ready:
        blocking_reasons.append("indicator_data_unavailable")
    elif bullish_cross:
        if not buy_rsi_pass:
            blocking_reasons.append("rsi_below_buy_threshold_48")
        if not buy_trend_pass:
            blocking_reasons.append("price_below_buy_trend_threshold")
    elif bearish_cross:
        if not sell_rsi_pass:
            blocking_reasons.append("rsi_above_sell_threshold_52")
        if not sell_trend_pass:
            blocking_reasons.append("price_above_sell_trend_threshold")
    else:
        blocking_reasons.append("no_sma30_sma100_crossover")

    diagnostics = {
        "candle_count": candle_count,
        "indicator_status": "ready" if indicators_ready else "incomplete",
        "sma30_previous": round(sma30_prev, 8) if sma30_prev is not None else None,
        "sma100_previous": round(sma100_prev, 8) if sma100_prev is not None else None,
        "sma30_current": round(sma30_curr, 8) if sma30_curr is not None else None,
        "sma100_current": round(sma100_curr, 8) if sma100_curr is not None else None,
        "sma200_current": round(sma200_curr, 8) if sma200_curr is not None else None,
        "trend_reference_used": sma200_source,
        "trend_reference_value": round(trend_reference, 8) if trend_reference is not None else None,
        "rsi21": round(rsi21, 4) if rsi21 is not None else None,
        "bullish_crossover": bullish_cross,
        "bearish_crossover": bearish_cross,
        "buy_rsi_pass": buy_rsi_pass,
        "sell_rsi_pass": sell_rsi_pass,
        "buy_trend_pass": buy_trend_pass,
        "sell_trend_pass": sell_trend_pass,
        "blocking_reasons": blocking_reasons,
    }

    if action != "NONE" and asset in ("XAUUSD", "BTCUSD"):
        blocked, filter_reason = is_late_or_counter_stretch(candles, action, cfg["max_ext_pct"])
        diagnostics["extension_filter"] = {
            "applied": True,
            "passed": not blocked,
            "max_ext_pct": cfg["max_ext_pct"],
            "result": filter_reason,
        }
        if blocked:
            diagnostics["blocking_reasons"].append(filter_reason)
            return {
                "asset": asset,
                "status": "WAIT",
                "action": "NONE",
                "reason": filter_reason,
                "price": closes[-1],
                "candle_ts": candles[-1]["ts"],
                "diagnostics": diagnostics,
            }
    else:
        diagnostics["extension_filter"] = {
            "applied": asset in ("XAUUSD", "BTCUSD"),
            "passed": None,
            "max_ext_pct": cfg["max_ext_pct"],
            "result": "not_evaluated_no_candidate_signal",
        }

    return {
        "asset": asset,
        "status": "ACTIVE" if action != "NONE" else "WAIT",
        "action": action,
        "reason": reason,
        "price": closes[-1],
        "sl_pips": cfg["sl_pips"],
        "tp_pips": cfg["tp_pips"],
        "half_tp_be": cfg["half_tp_be"],
        "be_buffer_pips": cfg["be_buffer_pips"],
        "candle_ts": candles[-1]["ts"],
        "diagnostics": diagnostics,
    }


def append_log(entry: dict) -> None:
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    diagnostics = entry.get("diagnostics", {})
    line = (
        f"[{now_str}] ASSET={entry.get('asset')} STATUS={entry.get('status')} "
        f"ACTION={entry.get('action')} REASON={entry.get('reason')} CANDLE_TS={entry.get('candle_ts')} "
        f"DIAGNOSTICS={json.dumps(diagnostics, sort_keys=True)}\n"
    )
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(line)


def main() -> None:
    active_signals = []
    scan_results = []

    for asset, ticker in ASSETS.items():
        try:
            res = evaluate_asset(asset, ticker)
        except Exception as exc:
            res = {
                "asset": asset,
                "status": "WAIT",
                "action": "NONE",
                "reason": f"error_{type(exc).__name__}",
                "candle_ts": int(time.time()),
                "diagnostics": {
                    "indicator_status": "evaluation_error",
                    "error_type": type(exc).__name__,
                },
            }
        scan_results.append(res)
        append_log(res)
        if res.get("status") == "ACTIVE" and res.get("action") in ("BUY", "SELL"):
            active_signals.append(res)

    payload = {
        "updated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "status": "ACTIVE" if active_signals else "WAIT",
        "signals": active_signals,
        "all_assets": scan_results,
    }

    with open(SIGNAL_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)


if __name__ == "__main__":
    main()
