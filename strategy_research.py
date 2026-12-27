"""Research-only event study for the Forex Agent.

This module never imports or calls the trade executor. It downloads hourly OHLC
history, excludes unfinished candles, and compares signal filters using
forward returns. Results are research observations, not broker-realistic P/L:
spread, commission, slippage, position sizing, and stop/target execution are
not modeled.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import time
import urllib.parse
import urllib.request

ASSETS = {
    "EURUSD": "EURUSD=X",
    "GBPUSD": "GBPUSD=X",
    "GBPJPY": "GBPJPY=X",
    "XAUUSD": "GC=F",
    "BTCUSD": "BTC-USD",
}
HORIZONS = (6, 12, 24, 48)
INTERVAL_SECONDS = 3600
PERIOD = "730d"


def fetch_hourly_candles(ticker: str, now_ts: int | None = None) -> list[dict]:
    """Fetch up to Yahoo's available 1h history and retain closed OHLC bars."""
    params = urllib.parse.urlencode({"range": PERIOD, "interval": "1h"})
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(ticker)}?{params}"
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(request, timeout=30) as response:
        payload = json.loads(response.read().decode("utf-8"))

    chart = payload.get("chart", {})
    if chart.get("error"):
        raise RuntimeError("Yahoo Finance returned a chart error")
    results = chart.get("result") or []
    if not results:
        raise RuntimeError("Yahoo Finance returned no candle data")

    result = results[0]
    timestamps = result.get("timestamp") or []
    quote = (result.get("indicators", {}).get("quote") or [{}])[0]
    now_ts = int(time.time()) if now_ts is None else int(now_ts)
    candles = []
    for ts, opn, high, low, close in zip(
        timestamps,
        quote.get("open") or [],
        quote.get("high") or [],
        quote.get("low") or [],
        quote.get("close") or [],
    ):
        if None in (ts, opn, high, low, close):
            continue
        ts = int(ts)
        # Yahoo timestamps mark the start of the hourly bar.
        if ts + INTERVAL_SECONDS > now_ts:
            continue
        candles.append({
            "ts": ts,
            "open": float(opn),
            "high": float(high),
            "low": float(low),
            "close": float(close),
        })
    candles.sort(key=lambda candle: candle["ts"])
    # Avoid duplicate timestamps from malformed provider responses.
    unique = {}
    for candle in candles:
        unique[candle["ts"]] = candle
    return list(unique.values())


def sma_series(values: list[float], period: int) -> list[float | None]:
    output = [None] * len(values)
    running = 0.0
    for index, value in enumerate(values):
        running += value
        if index >= period:
            running -= values[index - period]
        if index >= period - 1:
            output[index] = running / period
    return output


def rsi_series(values: list[float], period: int = 21) -> list[float | None]:
    """Match the scanner's simple-average RSI calculation."""
    output = [None] * len(values)
    for index in range(period, len(values)):
        gains = []
        losses = []
        for cursor in range(index - period + 1, index + 1):
            change = values[cursor] - values[cursor - 1]
            gains.append(max(change, 0.0))
            losses.append(max(-change, 0.0))
        average_gain = sum(gains) / period
        average_loss = sum(losses) / period
        if average_loss == 0:
            output[index] = 100.0
        else:
            relative_strength = average_gain / average_loss
            output[index] = 100.0 - (100.0 / (1.0 + relative_strength))
    return output


def build_events(candles: list[dict]) -> list[dict]:
    """Create aligned crossover events; SMA200 is mandatory, never substituted."""
    closes = [candle["close"] for candle in candles]
    fast = sma_series(closes, 30)
    slow = sma_series(closes, 100)
    trend = sma_series(closes, 200)
    momentum = rsi_series(closes, 21)
    events = []

    for index in range(1, len(candles)):
        if None in (fast[index - 1], slow[index - 1], fast[index],
                    slow[index], trend[index], momentum[index]):
            continue
        bullish = fast[index - 1] <= slow[index - 1] and fast[index] > slow[index]
        bearish = fast[index - 1] >= slow[index - 1] and fast[index] < slow[index]
        if not bullish and not bearish:
            continue

        side = "BUY" if bullish else "SELL"
        rsi_pass = momentum[index] >= 48 if bullish else momentum[index] <= 52
        trend_pass = (
            closes[index] >= trend[index] * 0.992
            if bullish else closes[index] <= trend[index] * 1.008
        )
        events.append({
            "index": index,
            "timestamp": candles[index]["ts"],
            "side": side,
            "price": closes[index],
            "rsi21": round(momentum[index], 4),
            "sma200": trend[index],
            "rsi_pass": rsi_pass,
            "trend_pass": trend_pass,
        })
    return events


def audit_candles(candles: list[dict]) -> dict:
    """Describe timestamp quality without treating normal market closures as bad bars."""
    timestamps = [int(candle["ts"]) for candle in candles]
    deltas = [right - left for left, right in zip(timestamps, timestamps[1:])]
    return {
        "timestamp_count": len(timestamps),
        "off_hour_boundary_timestamps": sum(ts % INTERVAL_SECONDS != 0 for ts in timestamps),
        "non_positive_intervals": sum(delta <= 0 for delta in deltas),
        "intervals_under_one_hour": sum(0 < delta < INTERVAL_SECONDS for delta in deltas),
        "intervals_exactly_one_hour": sum(delta == INTERVAL_SECONDS for delta in deltas),
        "intervals_over_one_hour": sum(delta > INTERVAL_SECONDS for delta in deltas),
        "largest_interval_hours": round(max(deltas) / INTERVAL_SECONDS, 3) if deltas else None,
        "interval_seconds_sample": deltas[:20],
        "note": "Intervals over one hour can reflect market closures or provider gaps; inspect before treating bars as consecutive trading hours.",
    }


def _summarize_return(values: list[float]) -> dict:
    return {
        "observations": len(values),
        "mean_forward_return_pct": round(sum(values) / len(values), 5) if values else None,
        "positive_return_fraction": round(sum(value > 0 for value in values) / len(values), 5) if values else None,
    }


def _non_overlapping_next_open(candles: list[dict], selected: list[dict], horizon: int) -> list[dict]:
    """Enter next bar open, keep trades non-overlapping, and expose elapsed-time gaps."""
    trades = []
    last_exit_index = -1
    for event in selected:
        entry_index = event["index"] + 1
        exit_index = entry_index + horizon
        if entry_index <= last_exit_index or exit_index >= len(candles):
            continue
        entry_price = candles[entry_index]["open"]
        exit_price = candles[exit_index]["close"]
        if entry_price <= 0:
            continue
        value = (exit_price - entry_price) / entry_price * 100.0
        if event["side"] == "SELL":
            value *= -1
        segment = candles[event["index"]:exit_index + 1]
        gaps = [
            (int(right["ts"]) - int(left["ts"])) / INTERVAL_SECONDS
            for left, right in zip(segment, segment[1:])
        ]
        elapsed_hours = (candles[exit_index]["ts"] - candles[entry_index]["ts"]) / INTERVAL_SECONDS
        trades.append({
            "return_pct": value,
            "elapsed_hours": elapsed_hours,
            "largest_gap_hours": max(gaps) if gaps else 0.0,
            "continuous": all(gap <= 1.5 for gap in gaps),
        })
        last_exit_index = exit_index
    return trades


def summarize_events(candles: list[dict], events: list[dict]) -> dict:
    """Compare overlapping close-based observations and non-overlapping next-open observations."""
    variants = {
        "cross_only": lambda event: True,
        "cross_plus_rsi": lambda event: event["rsi_pass"],
        "cross_plus_sma200": lambda event: event["trend_pass"],
        "current_filters_strict_sma200": lambda event: (
            event["rsi_pass"] and event["trend_pass"]
        ),
    }
    summaries = {}
    for name, accepts in variants.items():
        selected = [event for event in events if accepts(event)]
        horizons = {}
        for horizon in HORIZONS:
            returns = []
            for event in selected:
                future_index = event["index"] + horizon
                if future_index >= len(candles):
                    continue
                future_price = candles[future_index]["close"]
                signed_return_pct = (
                    (future_price - event["price"]) / event["price"] * 100.0
                )
                if event["side"] == "SELL":
                    signed_return_pct *= -1
                returns.append(signed_return_pct)
            next_open_trades = _non_overlapping_next_open(candles, selected, horizon)
            next_open_returns = [trade["return_pct"] for trade in next_open_trades]
            continuous_returns = [
                trade["return_pct"] for trade in next_open_trades if trade["continuous"]
            ]
            elapsed = [trade["elapsed_hours"] for trade in next_open_trades]
            largest_gaps = [trade["largest_gap_hours"] for trade in next_open_trades]
            horizons[str(horizon)] = {
                "overlapping_close_to_close": _summarize_return(returns),
                "non_overlapping_next_open_to_close": _summarize_return(next_open_returns),
                "non_overlapping_continuous_only_max_gap_1_5h": _summarize_return(continuous_returns),
                "elapsed_time_diagnostics": {
                    "trades_with_elapsed_time": len(elapsed),
                    "mean_elapsed_hours": round(sum(elapsed) / len(elapsed), 3) if elapsed else None,
                    "max_elapsed_hours": round(max(elapsed), 3) if elapsed else None,
                    "trades_crossing_gap_over_1_5h": sum(gap > 1.5 for gap in largest_gaps),
                    "largest_observed_gap_hours": round(max(largest_gaps), 3) if largest_gaps else None,
                },
            }
        summaries[name] = {
            "signals": len(selected),
            "forward_returns": horizons,
        }
    return summaries


def research_asset(asset: str, ticker: str) -> dict:
    candles = fetch_hourly_candles(ticker)
    events = build_events(candles)
    return {
        "asset": asset,
        "ticker": ticker,
        "closed_hourly_candles": len(candles),
        "first_candle_utc": (
            datetime.fromtimestamp(candles[0]["ts"], timezone.utc).isoformat()
            if candles else None
        ),
        "last_candle_utc": (
            datetime.fromtimestamp(candles[-1]["ts"], timezone.utc).isoformat()
            if candles else None
        ),
        "sma200_available": len(candles) >= 200,
        "data_quality": audit_candles(candles),
        "event_study": summarize_events(candles, events),
        "methodology": {
            "bar_interval": "1h",
            "unfinished_bars_excluded": True,
            "sma200_fallback": False,
            "forward_horizons_bars": list(HORIZONS),
            "gap_sensitive_method": "Each non-overlapping trade reports elapsed clock hours; continuous-only subset excludes any timestamp interval over 1.5 hours. This is a strict diagnostic subset and may exclude normal market closures, not just bad data.",
            "spread_commission_slippage_modeled": False,
            "stop_loss_take_profit_modeled": False,
        },
    }


def main() -> None:
    report = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "mode": "RESEARCH_ONLY_NO_TRADING",
        "assets": [],
        "errors": [],
    }
    for asset, ticker in ASSETS.items():
        try:
            report["assets"].append(research_asset(asset, ticker))
        except Exception as exc:
            report["errors"].append({
                "asset": asset,
                "error_type": type(exc).__name__,
                "message": str(exc)[:240],
            })
    with open("strategy_research_report.json", "w", encoding="utf-8") as output:
        json.dump(report, output, indent=2)
    print(json.dumps({
        "mode": report["mode"],
        "assets_completed": len(report["assets"]),
        "assets_failed": len(report["errors"]),
        "output": "strategy_research_report.json",
    }, indent=2))


if __name__ == "__main__":
    main()
