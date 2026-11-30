import hashlib
import json
import time
import urllib.request
from typing import Any

LOT_SIZE = 0.01

PORTFOLIO: list[dict[str, Any]] = [
    {
        "name": "EURUSD",
        "symbol": "EURUSD=X",
        "strategy": "SMA_20_50_TREND_CROSS",
        "unit": 0.0001,
        "sl": 30,
        "tp": 60,
        "min_diff_pct": 0.04,
    },
    {
        "name": "GBPUSD",
        "symbol": "GBPUSD=X",
        "strategy": "SMA_20_50_TREND_CROSS",
        "unit": 0.0001,
        "sl": 35,
        "tp": 70,
        "min_diff_pct": 0.04,
    },
    {
        "name": "GBPJPY",
        "symbol": "GBPJPY=X",
        "strategy": "SMA_20_50_TREND_CROSS",
        "unit": 0.01,
        "sl": 40,
        "tp": 80,
        "min_diff_pct": 0.05,
    },
    {
        "name": "XAUUSD",
        "symbol": "GC=F",
        "strategy": "SMA_20_50_TREND_CROSS",
        "unit": 0.1,
        "sl": 200,
        "tp": 500,
        "min_diff_pct": 0.15,
    },
    {
        "name": "BTCUSD",
        "symbol": "BTC-USD",
        "strategy": "SMA_20_50_TREND_CROSS",
        "unit": 1.0,
        "sl": 300,
        "tp": 600,
        "min_diff_pct": 0.40,
    },
]


def fetch_live_candles(symbol: str) -> tuple[list[float], list[int]]:
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
        "?interval=1h&range=30d"
    )
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0",
            "Cache-Control": "no-cache",
        },
    )
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                result = data["chart"]["result"][0]
                timestamps = result.get("timestamp", []) or []
                quotes = result["indicators"]["quote"][0]
                closes = quotes.get("close", []) or []

                clean_closes: list[float] = []
                clean_ts: list[int] = []
                for idx, c in enumerate(closes):
                    if c is not None:
                        clean_closes.append(float(c))
                        ts_val = timestamps[idx] if idx < len(timestamps) and timestamps[idx] is not None else 0
                        clean_ts.append(int(ts_val))

                return clean_closes, clean_ts
        except Exception as e:
            if attempt == 1:
                print(f"خطأ في جلب بيانات {symbol}: {e}")
                return [], []
            time.sleep(1.5)
    return [], []


def compute_sma(values: list[float], period: int) -> float:
    return sum(values[-period:]) / float(period)


def build_deterministic_signal_id(
    asset: str, action: str, last_ts: int, sl_pips: float | int, tp_pips: float | int
) -> str:
    raw = f"{asset}|{action}|{last_ts}|{sl_pips}|{tp_pips}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def save_signal_to_cloud(
    asset: str,
    action: str,
    sl_pips: float | int,
    tp_pips: float | int,
    last_ts: int,
    score: float,
) -> None:
    signal_id = build_deterministic_signal_id(asset, action, last_ts, sl_pips, tp_pips)
    signal_data = {
        "status": "ACTIVE",
        "id": signal_id,
        "asset": asset,
        "symbol_name": asset,
        "action": action,
        "trade_side": action,
        "lots": LOT_SIZE,
        "sl_pips": sl_pips,
        "tp_pips": tp_pips,
        "candle_timestamp": last_ts,
        "score": round(score, 4),
    }
    with open("signal.json", "w", encoding="utf-8") as f:
        json.dump(signal_data, f, indent=4, ensure_ascii=False)
        f.write("\n")
    print(
        f"تم حفظ إشارة {action} للأصل {asset} (ID: {signal_id}, score={score:.3f}) "
        "في ملف signal.json بنجاح!"
    )


def save_wait_signal() -> None:
    signal_data = {
        "status": "WAIT",
        "id": f"wait-{int(time.time() // 3600)}",
        "asset": "",
        "action": "NONE",
    }
    with open("signal.json", "w", encoding="utf-8") as f:
        json.dump(signal_data, f, indent=4, ensure_ascii=False)
        f.write("\n")
    print("تم تحديث signal.json إلى الحالة WAIT (لا توجد إشارة تنفيذ الآن).")


def evaluate_asset(item: dict[str, Any]) -> dict[str, Any] | None:
    symbol = str(item["symbol"])
    name = str(item["name"])
    min_diff_pct = float(item.get("min_diff_pct", 0.05))

    closes, timestamps = fetch_live_candles(symbol)
    if len(closes) < 52:
        print(f"[{name}] بيانات غير كافية ({len(closes)} شمعة).")
        return None

    sma_20_now = compute_sma(closes, 20)
    sma_50_now = compute_sma(closes, 50)
    sma_20_prev = compute_sma(closes[:-1], 20)
    sma_50_prev = compute_sma(closes[:-1], 50)

    diff_pct = abs(sma_20_now - sma_50_now) / sma_50_now * 100.0
    crossed_up = (sma_20_prev <= sma_50_prev) and (sma_20_now > sma_50_now)
    crossed_down = (sma_20_prev >= sma_50_prev) and (sma_20_now < sma_50_now)

    # إشارة صالحة إذا حدث تقاطع حديث أو كانت الفجوة الاتجاهية واضحة وتجاوزت الحد الأدنى للأصل
    if crossed_up or (sma_20_now > sma_50_now and diff_pct >= min_diff_pct):
        action = "BUY"
    elif crossed_down or (sma_20_now < sma_50_now and diff_pct >= min_diff_pct):
        action = "SELL"
    else:
        print(
            f"[{name}] لا توجد إشارة مؤهلة | SMA20={sma_20_now:.5f} | "
            f"SMA50={sma_50_now:.5f} | diff={diff_pct:.3f}% (< {min_diff_pct:.3f}%)"
        )
        return None

    # موازنة الدرجة حتى لا يتفوق أصل متقلب دائماً لمجرد ارتفاع الفجوة النسبية
    normalized_diff = min(diff_pct / max(min_diff_pct, 0.01), 5.0)
    cross_bonus = 10.0 if (crossed_up or crossed_down) else 0.0
    score = normalized_diff + cross_bonus

    last_ts = timestamps[-1] if timestamps else int(time.time() // 3600) * 3600
    print(
        f"[{name}] action={action} | cross={'YES' if (crossed_up or crossed_down) else 'NO'} | "
        f"SMA20={sma_20_now:.5f} | SMA50={sma_50_now:.5f} | "
        f"diff={diff_pct:.3f}% | score={score:.3f}"
    )
    return {
        "name": name,
        "action": action,
        "sl": item["sl"],
        "tp": item["tp"],
        "last_ts": last_ts,
        "score": score,
    }


def analyze_market() -> None:
    print("بدء عملية فحص الأسواق السحابية...")
    candidates: list[dict[str, Any]] = []

    for item in PORTFOLIO:
        result = evaluate_asset(item)
        if result is not None:
            candidates.append(result)

    if not candidates:
        print("لم يتم العثور على أي فرصة مؤهلة في هذه الدورة.")
        save_wait_signal()
        return

    best = max(candidates, key=lambda c: float(c["score"]))
    print(f"أقوى فرصة بعد فحص جميع الأصول: {best['action']} على {best['name']}")
    save_signal_to_cloud(
        asset=str(best["name"]),
        action=str(best["action"]),
        sl_pips=best["sl"],
        tp_pips=best["tp"],
        last_ts=int(best["last_ts"]),
        score=float(best["score"]),
    )


if __name__ == "__main__":
    analyze_market()
