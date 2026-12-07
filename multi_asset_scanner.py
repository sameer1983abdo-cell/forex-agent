from datetime import datetime, timezone
import json
import os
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
    # إعدادات مبتكرة للذهب والبيتكوين: تأمين عند 50% من الهدف + فلتر عدم الدخول بعد امتداد مفرط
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
    """يمنع الدخول المتأخر بعد موجة ممتدة أو كسر حديث معاكس على الذهب والبيتكوين."""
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
    if len(candles) < 105:
        return {
            "asset": asset,
            "status": "WAIT",
            "action": "NONE",
            "reason": "insufficient_candles",
            "candle_ts": candles[-1]["ts"] if candles else 0,
        }

    closes = [c["close"] for c in candles]
    sma30_prev = sma(closes[:-1], 30)
    sma100_prev = sma(closes[:-1], 100)
    sma30_curr = sma(closes, 30)
    sma100_curr = sma(closes, 100)
    sma200_curr = sma(closes, 200) if len(closes) >= 200 else sma100_curr
    rsi21 = rsi(closes, 21)

    action = "NONE"
    reason = "no_crossover"

    if None not in (sma30_prev, sma100_prev, sma30_curr, sma100_curr, rsi21):
        bullish_cross = sma30_prev <= sma100_prev and sma30_curr > sma100_curr
        bearish_cross = sma30_prev >= sma100_prev and sma30_curr < sma100_curr

        if bullish_cross and rsi21 >= 48 and closes[-1] >= (sma200_curr or sma100_curr) * 0.992:
            action = "BUY"
            reason = "ENSEMBLE_30_100_RSI21_BUY"
        elif bearish_cross and rsi21 <= 52 and closes[-1] <= (sma200_curr or sma100_curr) * 1.008:
            action = "SELL"
            reason = "ENSEMBLE_30_100_RSI21_SELL"

    if action != "NONE" and asset in ("XAUUSD", "BTCUSD"):
        blocked, filter_reason = is_late_or_counter_stretch(candles, action, cfg["max_ext_pct"])
        if blocked:
            return {
                "asset": asset,
                "status": "WAIT",
                "action": "NONE",
                "reason": filter_reason,
                "price": closes[-1],
                "candle_ts": candles[-1]["ts"],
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
    }


def append_log(entry: dict) -> None:
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    line = (
        f"[{now_str}] ASSET={entry.get('asset')} STATUS={entry.get('status')} "
        f"ACTION={entry.get('action')} REASON={entry.get('reason')} CANDLE_TS={entry.get('candle_ts')}\n"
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
