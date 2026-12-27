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
# Approximate price distances reconstructed from execute_trade.py's current
# conversion rules and scanner RISK_CONFIG. Broker symbol metadata may differ.
RISK_DISTANCES = {
    "EURUSD": {"sl": 0.0030, "tp": 0.0060, "be_buffer": 0.0003},
    "GBPUSD": {"sl": 0.0035, "tp": 0.0070, "be_buffer": 0.0004},
    "GBPJPY": {"sl": 0.50, "tp": 1.00, "be_buffer": 0.06},
    "XAUUSD": {"sl": 0.80, "tp": 1.60, "be_buffer": 0.08},
    "BTCUSD": {"sl": 250.0, "tp": 500.0, "be_buffer": 25.0},
}
# Mirror the current scanner's extension thresholds (XAUUSD/BTCUSD only).
EXTENSION_THRESHOLDS_PCT = {"XAUUSD": 1.5, "BTCUSD": 2.5}
INTERVAL_SECONDS = 3600
PERIOD = "730d"

# Synthetic all-in round-trip cost scenarios, expressed in basis points of notional.
# These are sensitivity assumptions, NOT measured cTrader spreads or commissions.
COST_SCENARIOS_BPS = (0, 1, 2, 5, 10)


def cost_sensitivity(mean_gross_return_pct: float | None, observations: int) -> dict:
    """Apply flat round-trip cost assumptions to a mean return; 1 bp = 0.01%."""
    scenarios = []
    for cost_bps in COST_SCENARIOS_BPS:
        net = None if mean_gross_return_pct is None else round(mean_gross_return_pct - cost_bps / 100.0, 5)
        scenarios.append({
            "round_trip_cost_bps": cost_bps,
            "mean_net_return_pct": net,
            "observations": observations,
        })
    return {
        "gross_mean_return_pct": mean_gross_return_pct,
        "break_even_round_trip_cost_bps": (
            round(mean_gross_return_pct * 100.0, 5)
            if mean_gross_return_pct is not None else None
        ),
        "scenarios": scenarios,
        "cost_basis": "Flat all-in round-trip cost as basis points of notional, deducted once per completed trade; sensitivity only, not broker quotes.",
    }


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
        lookback_min = min(candle["low"] for candle in candles[index - 4:index + 1])
        lookback_max = max(candle["high"] for candle in candles[index - 4:index + 1])
        move_from_base_pct = (
            abs(closes[index] - closes[index - 3]) / max(closes[index - 3], 1e-9) * 100.0
        )
        counter_stretch = (
            side == "BUY" and closes[index] < closes[index - 1]
            and closes[index] <= lookback_min
        ) or (
            side == "SELL" and closes[index] > closes[index - 1]
            and closes[index] >= lookback_max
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
            "move_from_base_pct": round(move_from_base_pct, 6),
            "counter_stretch": counter_stretch,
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


def simulate_risk_management(
    candles: list[dict], selected: list[dict], risk: dict, horizon: int = 48
) -> dict:
    """Simulate half-position TP, then protect the remaining half at break-even."""
    outcomes = []
    last_exit_index = -1
    sl_dist, tp_dist, buffer = risk["sl"], risk["tp"], risk["be_buffer"]
    for event in selected:
        entry_index = event["index"] + 1
        if entry_index <= last_exit_index or entry_index >= len(candles):
            continue
        entry = candles[entry_index]["open"]
        if entry <= 0:
            continue
        side = event["side"]
        sign = 1.0 if side == "BUY" else -1.0
        stop = entry - sign * sl_dist
        target = entry + sign * tp_dist
        half_target = entry + sign * (tp_dist * 0.5)
        be_stop = entry + sign * buffer
        half_closed = False
        half_return = 0.0
        exit_price = None
        exit_reason = None
        exit_index = min(entry_index + horizon, len(candles) - 1)

        for index in range(entry_index, exit_index + 1):
            bar = candles[index]
            opn, high, low = bar["open"], bar["high"], bar["low"]
            active_stop = be_stop if half_closed else stop
            stop_hit_at_open = (
                opn <= active_stop if side == "BUY" else opn >= active_stop
            )
            target_hit_at_open = (opn >= target if side == "BUY" else opn <= target)
            if stop_hit_at_open:
                exit_price = opn
                exit_reason = "BE_AFTER_HALF_TP" if half_closed else "SL"
                exit_index = index
                break
            if target_hit_at_open:
                if not half_closed:
                    half_return = ((half_target - entry) * sign / entry) * 50.0
                    half_closed = True
                exit_price, exit_reason = opn, "TP"
                exit_index = index
                break

            if not half_closed:
                original_stop_hit = (low <= stop if side == "BUY" else high >= stop)
                if original_stop_hit:
                    exit_price, exit_reason = stop, "SL"
                    exit_index = index
                    break

                half_hit = (high >= half_target if side == "BUY" else low <= half_target)
                if half_hit:
                    half_closed = True
                    half_return = ((half_target - entry) * sign / entry) * 50.0

            if half_closed:
                be_stop_hit = (low <= be_stop if side == "BUY" else high >= be_stop)
                if be_stop_hit:
                    exit_price, exit_reason = be_stop, "BE_AFTER_HALF_TP"
                    exit_index = index
                    break

            target_hit = (high >= target if side == "BUY" else low <= target)
            if target_hit:
                if not half_closed:
                    half_return = ((half_target - entry) * sign / entry) * 50.0
                    half_closed = True
                exit_price, exit_reason = target, "TP"
                exit_index = index
                break

        if exit_price is None:
            exit_price = candles[exit_index]["close"]
            exit_reason = "TIME_EXIT"
        remaining_return = ((exit_price - entry) * sign / entry) * 50.0
        combined_return = half_return + remaining_return if half_closed else remaining_return * 2.0
        outcomes.append({
            "return_pct": combined_return,
            "exit_reason": exit_reason,
            "half_position_closed": half_closed,
            "bars_held": exit_index - entry_index + 1,
            "elapsed_hours": (candles[exit_index]["ts"] - candles[entry_index]["ts"]) / INTERVAL_SECONDS,
        })
        last_exit_index = exit_index

    returns = [item["return_pct"] for item in outcomes]
    reasons = {}
    for item in outcomes:
        reasons[item["exit_reason"]] = reasons.get(item["exit_reason"], 0) + 1
    half_closes = sum(item["half_position_closed"] for item in outcomes)
    return {
        **_summarize_return(returns),
        "exit_reasons": reasons,
        "half_position_closed_count": half_closes,
        "half_position_closed_fraction": round(half_closes / len(outcomes), 5) if outcomes else None,
        "mean_bars_held": round(sum(item["bars_held"] for item in outcomes) / len(outcomes), 3) if outcomes else None,
        "mean_elapsed_hours": round(sum(item["elapsed_hours"] for item in outcomes) / len(outcomes), 3) if outcomes else None,
        "assumptions": "50% of position is realized at half TP; remaining 50% retains full TP and its stop moves to entry plus/minus buffer. If original SL is touched before half TP it exits the full position. If half TP and protective stop are both touched in one candle, the protective stop is assumed after the half close (conservative but intrabar order is unknown). Gap-through exits fill at bar open. No spread, commission, slippage, financing, volume rounding, or broker constraints.",
    }

def _side_performance(candles: list[dict], selected: list[dict], horizon: int = 48) -> dict:
    trades = _non_overlapping_next_open(candles, selected, horizon)
    return {
        **_summarize_return([trade["return_pct"] for trade in trades]),
        "mean_elapsed_hours": (
            round(sum(trade["elapsed_hours"] for trade in trades) / len(trades), 3)
            if trades else None
        ),
    }


def analyze_direction_and_rsi(candles: list[dict], events: list[dict], asset: str) -> dict:
    """Separate BUY/SELL outcomes and select RSI thresholds on training data only."""
    split_index = int(len(candles) * 0.70)
    threshold_grid = {
        "BUY": (48, 45, 50, 52, 55),
        "SELL": (52, 55, 50, 48, 45),
    }

    def extension_passes(event: dict) -> bool:
        limit = EXTENSION_THRESHOLDS_PCT.get(asset)
        return limit is None or (
            event.get("move_from_base_pct", 0.0) <= limit
            and not event.get("counter_stretch", False)
        )

    def actual_filter(event: dict) -> bool:
        return event["rsi_pass"] and event["trend_pass"] and extension_passes(event)

    directional = {}
    threshold_research = {}
    for side in ("BUY", "SELL"):
        side_events = [event for event in events if event["side"] == side]
        accepted = [event for event in side_events if actual_filter(event)]
        train_accepted = [event for event in accepted if event["index"] < split_index]
        holdout_accepted = [event for event in accepted if event["index"] >= split_index]
        directional[side] = {
            "candidate_crossovers": len(side_events),
            "accepted_by_current_filters": len(accepted),
            "training": _side_performance(candles, train_accepted),
            "holdout": _side_performance(candles, holdout_accepted),
        }

        grid_results = []
        risk = RISK_DISTANCES.get(asset, RISK_DISTANCES["EURUSD"])
        for threshold in threshold_grid[side]:
            if side == "BUY":
                train_selected = [event for event in side_events if event["index"] < split_index and event["trend_pass"] and event.get("rsi21", -1) >= threshold and extension_passes(event)]
            else:
                train_selected = [event for event in side_events if event["index"] < split_index and event["trend_pass"] and event.get("rsi21", 101) <= threshold and extension_passes(event)]
            grid_results.append({
                "threshold": threshold,
                "training_forward_return": _side_performance(candles, train_selected),
                "training_executor_simulation": simulate_executor_behavior(candles, train_selected, risk, horizon=48),
            })

        eligible = [item for item in grid_results if item["training_executor_simulation"]["observations"] >= 5 and item["training_executor_simulation"]["mean_forward_return_pct"] is not None]
        chosen = max(eligible, key=lambda item: item["training_executor_simulation"]["mean_forward_return_pct"]) if eligible else None

        if chosen is None:
            holdout_selected = []
        elif side == "BUY":
            holdout_selected = [event for event in side_events if event["index"] >= split_index and event["trend_pass"] and event.get("rsi21", -1) >= chosen["threshold"] and extension_passes(event)]
        else:
            holdout_selected = [event for event in side_events if event["index"] >= split_index and event["trend_pass"] and event.get("rsi21", 101) <= chosen["threshold"] and extension_passes(event)]
        threshold_research[side] = {
            "baseline_threshold": 48 if side == "BUY" else 52,
            "training_grid": grid_results,
            "minimum_training_observations": 5,
            "selection_metric": "highest training mean return under current-executor OHLC simulation",
            "selected_on_training_only": chosen["threshold"] if chosen else None,
            "selected_training_executor_simulation": chosen["training_executor_simulation"] if chosen else None,
            "holdout_using_training_selected_threshold": _side_performance(candles, holdout_selected) if chosen else None,
            "holdout_current_executor_simulation": simulate_executor_behavior(candles, holdout_selected, risk, horizon=48) if chosen else None,
            "costs_modeled": False,
            "note": "Threshold selected on training data using current-executor OHLC simulation; holdout evaluated only after selection. Approximate intrabar ordering; no spread, commission, slippage, financing, or broker fills.",
        }

    return {
        "current_filter_directional_performance_48_bars": directional,
        "rsi_threshold_research": threshold_research,
        "split_index": split_index,
        "selection_metric": "highest training mean non-overlapping next-open-to-close return; minimum 5 training observations",
    }


def summarize_events(candles: list[dict], events: list[dict], asset: str | None = None) -> dict:
    """Compare overlapping close-based observations and non-overlapping next-open observations."""
    def extension_passes(event: dict) -> bool:
        threshold = EXTENSION_THRESHOLDS_PCT.get(asset)
        if threshold is None:
            return True
        return (
            event.get("move_from_base_pct", 0.0) <= threshold
            and not event.get("counter_stretch", False)
        )

    variants = {
        "cross_only": lambda event: True,
        "cross_plus_rsi": lambda event: event["rsi_pass"],
        "cross_plus_sma200": lambda event: event["trend_pass"],
        "current_filters_strict_sma200": lambda event: (
            event["rsi_pass"] and event["trend_pass"]
        ),
        "cross_plus_extension": extension_passes,
        "current_filters_with_extension": lambda event: (
            event["rsi_pass"] and event["trend_pass"] and extension_passes(event)
        ),
    }
    summaries = {}
    split_index = int(len(candles) * 0.70)
    extension_candidates = [event for event in events if asset in EXTENSION_THRESHOLDS_PCT]
    extension_blocked = [event for event in extension_candidates if not extension_passes(event)]
    extension_oos = [event for event in extension_candidates if event["index"] >= split_index]
    extension_blocked_oos = [event for event in extension_oos if not extension_passes(event)]
    extension_diagnostics = {
        "applied": asset in EXTENSION_THRESHOLDS_PCT,
        "threshold_pct": EXTENSION_THRESHOLDS_PCT.get(asset),
        "candidate_crossovers": len(extension_candidates),
        "blocked_total": len(extension_blocked),
        "passed_total": len(extension_candidates) - len(extension_blocked),
        "holdout_candidate_crossovers": len(extension_oos),
        "holdout_blocked": len(extension_blocked_oos),
        "holdout_passed": len(extension_oos) - len(extension_blocked_oos),
    }
    for name, accepts in variants.items():
        selected = [event for event in events if accepts(event)]
        out_of_sample = [
            event for event in selected if event["index"] >= split_index
        ]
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
            "extension_filter_diagnostics": extension_diagnostics if "extension" in name or name == "current_filters_with_extension" else None,
            "forward_returns": horizons,
            "risk_management_simulation_48_bars": (
                simulate_risk_management(candles, selected, RISK_DISTANCES[asset], 48)
                if asset in RISK_DISTANCES else None
            ),
            "out_of_sample_risk_management_48_bars": (
                {
                    "holdout_start_index": split_index,
                    "holdout_signal_count": len(out_of_sample),
                    **simulate_risk_management(
                        candles, out_of_sample, RISK_DISTANCES[asset], 48
                    ),
                }
                if asset in RISK_DISTANCES else None
            ),
            "current_executor_behavior_48_bars": (
                simulate_executor_behavior(candles, selected, RISK_DISTANCES[asset], 48)
                if asset in RISK_DISTANCES else None
            ),
            "out_of_sample_current_executor_behavior_48_bars": (
                {
                    "holdout_start_index": split_index,
                    "holdout_signal_count": len(out_of_sample),
                    **simulate_executor_behavior(
                        candles, out_of_sample, RISK_DISTANCES[asset], 48
                    ),
                }
                if asset in RISK_DISTANCES else None
            ),
        }
    summaries["directional_diagnostics"] = analyze_direction_and_rsi(candles, events, asset or "")
    return summaries



def simulate_executor_behavior(
    candles: list[dict], selected: list[dict], risk: dict, horizon: int = 48
) -> dict:
    """Simulate the current executor: full position remains open; SL moves after half TP distance."""
    outcomes = []
    last_exit_index = -1
    sl_dist, tp_dist, buffer = risk["sl"], risk["tp"], risk["be_buffer"]
    for event in selected:
        entry_index = event["index"] + 1
        if entry_index <= last_exit_index or entry_index >= len(candles):
            continue
        entry = candles[entry_index]["open"]
        if entry <= 0:
            continue
        side = event["side"]
        sign = 1.0 if side == "BUY" else -1.0
        stop = entry - sign * sl_dist
        target = entry + sign * tp_dist
        protection_trigger = entry + sign * (tp_dist * 0.5)
        protected_stop = entry + sign * buffer
        protected = False
        exit_price = None
        exit_reason = None
        exit_index = min(entry_index + horizon, len(candles) - 1)

        for index in range(entry_index, exit_index + 1):
            bar = candles[index]
            opn, high, low = bar["open"], bar["high"], bar["low"]
            active_stop = protected_stop if protected else stop
            stop_hit_at_open = opn <= active_stop if side == "BUY" else opn >= active_stop
            target_hit_at_open = opn >= target if side == "BUY" else opn <= target
            if stop_hit_at_open:
                exit_price, exit_reason, exit_index = opn, ("BE_AFTER_HALF_TP" if protected else "SL"), index
                break
            if target_hit_at_open:
                exit_price, exit_reason, exit_index = opn, "TP", index
                break

            if not protected:
                original_stop_hit = low <= stop if side == "BUY" else high >= stop
                if original_stop_hit:
                    exit_price, exit_reason, exit_index = stop, "SL", index
                    break
                trigger_hit = high >= protection_trigger if side == "BUY" else low <= protection_trigger
                if trigger_hit:
                    protected = True

            if protected:
                protected_stop_hit = low <= protected_stop if side == "BUY" else high >= protected_stop
                if protected_stop_hit:
                    exit_price, exit_reason, exit_index = protected_stop, "BE_AFTER_HALF_TP", index
                    break

            target_hit = high >= target if side == "BUY" else low <= target
            if target_hit:
                exit_price, exit_reason, exit_index = target, "TP", index
                break

        if exit_price is None:
            exit_price = candles[exit_index]["close"]
            exit_reason = "TIME_EXIT"
        value = ((exit_price - entry) * sign / entry) * 100.0
        outcomes.append({
            "return_pct": value,
            "exit_reason": exit_reason,
            "protection_activated": protected,
            "bars_held": exit_index - entry_index + 1,
            "elapsed_hours": (candles[exit_index]["ts"] - candles[entry_index]["ts"]) / INTERVAL_SECONDS,
        })
        last_exit_index = exit_index

    returns = [item["return_pct"] for item in outcomes]
    reasons = {}
    for item in outcomes:
        reasons[item["exit_reason"]] = reasons.get(item["exit_reason"], 0) + 1
    protected_count = sum(item["protection_activated"] for item in outcomes)
    return {
        **_summarize_return(returns),
        "exit_reasons": reasons,
        "protection_activated_count": protected_count,
        "protection_activated_fraction": round(protected_count / len(outcomes), 5) if outcomes else None,
        "mean_bars_held": round(sum(item["bars_held"] for item in outcomes) / len(outcomes), 3) if outcomes else None,
        "mean_elapsed_hours": round(sum(item["elapsed_hours"] for item in outcomes) / len(outcomes), 3) if outcomes else None,
        "assumptions": "Matches current executor structure: full position remains open; once price reaches half the configured TP distance, SL moves to entry plus/minus the configured buffer; full TP remains active. No partial volume is closed. If original SL and protection trigger are both touched in one candle, original SL is assumed first; after protection, protective stop is checked before TP. Gap-through exits fill at bar open. No spread, commission, slippage, financing, or broker execution constraints.",
    }



def analyze_walk_forward(candles: list[dict], events: list[dict], asset: str) -> dict:
    """Expanding-window walk-forward evaluation; each test block is unseen at selection time."""
    total = len(candles)
    initial_train_fraction = 0.50
    test_fraction = 0.10
    initial_train_end = int(total * initial_train_fraction)
    test_size = max(1, int(total * test_fraction))
    risk = RISK_DISTANCES.get(asset, RISK_DISTANCES["EURUSD"])
    grids = {"BUY": (48, 45, 50, 52, 55), "SELL": (52, 55, 50, 48, 45)}
    extension_limit = EXTENSION_THRESHOLDS_PCT.get(asset)

    def extension_ok(event: dict) -> bool:
        return extension_limit is None or (
            event.get("move_from_base_pct", 0.0) <= extension_limit
            and not event.get("counter_stretch", False)
        )

    folds = []
    aggregate = {side: {"returns_weighted_sum": 0.0, "observations": 0,
                        "selected_thresholds": [], "exit_reasons": {}} 
                for side in ("BUY", "SELL")}
    fold_number = 0
    train_end = initial_train_end
    while train_end < total:
        test_end = min(train_end + test_size, total)
        # Absorb a tiny remainder into the current block instead of creating a near-empty final fold.
        if total - test_end < test_size:
            test_end = total
        fold_number += 1
        fold = {
            "fold": fold_number,
            "training_start_index": 0,
            "training_end_exclusive": train_end,
            "test_start_index": train_end,
            "test_end_exclusive": test_end,
            "test_start_utc": datetime.fromtimestamp(candles[train_end]["ts"], timezone.utc).isoformat(),
            "test_end_utc": datetime.fromtimestamp(candles[test_end - 1]["ts"], timezone.utc).isoformat(),
            "sides": {},
        }
        for side in ("BUY", "SELL"):
            side_events = [event for event in events if event["side"] == side and extension_ok(event)]
            # Every training outcome must finish inside the training window; otherwise its
            # simulated exit would read prices from the unseen test period.
            training = [
                event for event in side_events
                if 200 <= event["index"] <= train_end - 50
                and event.get("trend_pass", False)
            ]
            grid = []
            for threshold in grids[side]:
                selected = [
                    event for event in training
                    if (event.get("rsi21", -1) >= threshold if side == "BUY"
                        else event.get("rsi21", 101) <= threshold)
                ]
                simulation = simulate_executor_behavior(candles, selected, risk, horizon=48)
                grid.append({"threshold": threshold, "training_simulation": simulation})
            eligible = [
                item for item in grid
                if item["training_simulation"]["observations"] >= 5
                and item["training_simulation"]["mean_forward_return_pct"] is not None
            ]
            chosen = max(
                eligible,
                key=lambda item: item["training_simulation"]["mean_forward_return_pct"]
            ) if eligible else None
            test_candidates = [
                event for event in side_events
                if train_end <= event["index"] <= test_end - 50 and event.get("trend_pass", False)
            ]
            if chosen:
                threshold = chosen["threshold"]
                test_selected = [
                    event for event in test_candidates
                    if (event.get("rsi21", -1) >= threshold if side == "BUY"
                        else event.get("rsi21", 101) <= threshold)
                ]
                test_sim = simulate_executor_behavior(candles, test_selected, risk, horizon=48)
                state = aggregate[side]
                n = test_sim["observations"]
                if n and test_sim["mean_forward_return_pct"] is not None:
                    state["returns_weighted_sum"] += test_sim["mean_forward_return_pct"] * n
                    state["observations"] += n
                    state["selected_thresholds"].append(threshold)
                    for reason, count in test_sim["exit_reasons"].items():
                        state["exit_reasons"][reason] = state["exit_reasons"].get(reason, 0) + count
            else:
                threshold = None
                test_selected = []
                test_sim = simulate_executor_behavior(candles, [], risk, horizon=48)
            fold["sides"][side] = {
                "training_candidate_count": len(training),
                "training_grid": grid,
                "selected_threshold": threshold,
                "test_candidate_count": len(test_candidates),
                "test_selected_count": len(test_selected),
                "test_executor_simulation": test_sim,
                "test_cost_sensitivity": cost_sensitivity(
                    test_sim["mean_forward_return_pct"], test_sim["observations"]
                ),
                "selection_failed": chosen is None,
            }
        folds.append(fold)
        train_end = test_end

    summary = {}
    for side, state in aggregate.items():
        n = state["observations"]
        summary[side] = {
            "out_of_sample_observations": n,
            "weighted_mean_executor_return_pct": round(state["returns_weighted_sum"] / n, 5) if n else None,
            "selected_thresholds_by_fold": state["selected_thresholds"],
            "exit_reasons": state["exit_reasons"],
            "cost_sensitivity": cost_sensitivity(
                round(state["returns_weighted_sum"] / n, 5) if n else None, n
            ),
        }
    return {
        "method": "expanding training window; first 50% used for initial training; subsequent non-overlapping 10% test blocks",
        "selection_metric": "highest training mean return under current-executor OHLC simulation; minimum 5 training observations; all simulated outcomes are constrained to finish within their respective training/test block",
        "test_blocks_are_chronological_and_unseen_during_selection": True,
        "extension_filter_applied": extension_limit is not None,
        "extension_threshold_pct": extension_limit,
        "costs_modeled": False,
        "cost_sensitivity_modeled": True,
        "cost_sensitivity_assumptions": {
            "round_trip_cost_bps_of_notional": list(COST_SCENARIOS_BPS),
            "deduction": "Subtract cost_bps / 100 from each trade's gross percentage return; 1 bp = 0.01%.",
            "warning": "Not measured cTrader spreads, commissions, slippage, financing, or execution. Replace with broker-specific historical costs before drawing a live conclusion.",
        },
        "fold_count": len(folds),
        "folds": folds,
        "aggregate_out_of_sample": summary,
        "limitations": "Approximate OHLC simulation; no spread, commission, slippage, financing, broker fills, or intrabar tick sequence. Yahoo GC=F is a futures proxy, not cTrader spot XAUUSD.",
    }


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
        "chronological_split": {
            "training_fraction": 0.70,
            "holdout_fraction": 0.30,
            "holdout_start_index": int(len(candles) * 0.70),
            "holdout_start_utc": (
                datetime.fromtimestamp(candles[int(len(candles) * 0.70)]["ts"], timezone.utc).isoformat()
                if len(candles) > int(len(candles) * 0.70) else None
            ),
            "note": "Indicators use the full chronological history to warm up, but holdout performance is calculated only from signals at or after the 70% time split.",
        },
        "data_quality": audit_candles(candles),
        "event_study": summarize_events(candles, events, asset=asset),
        "walk_forward_robustness": analyze_walk_forward(candles, events, asset),
        "methodology": {
            "bar_interval": "1h",
            "unfinished_bars_excluded": True,
            "sma200_fallback": False,
            "forward_horizons_bars": list(HORIZONS),
            "gap_sensitive_method": "Each non-overlapping trade reports elapsed clock hours; continuous-only subset excludes any timestamp interval over 1.5 hours. This is a strict diagnostic subset and may exclude normal market closures, not just bad data.",
            "spread_commission_slippage_modeled": False,
            "stop_loss_take_profit_modeled": True,
            "risk_management_simulation": "Two separate simulations are reported: legacy partial-close scenario and current-executor behavior (full position retained; stop moves after half-TP distance). Neither is broker execution.",
            "walk_forward": "Expanding-window evaluation: initial 50% training, followed by non-overlapping 10% chronological test blocks; each block threshold is selected using only prior data.",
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
