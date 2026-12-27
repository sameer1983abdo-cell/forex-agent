import unittest

from strategy_research import audit_candles, build_events, rsi_series, sma_series, simulate_executor_behavior, simulate_risk_management, summarize_events, analyze_direction_and_rsi, analyze_walk_forward, cost_sensitivity


class IndicatorTests(unittest.TestCase):
    def test_cost_sensitivity_deducts_round_trip_basis_points(self):
        result = cost_sensitivity(0.05, 12)
        self.assertEqual(result["break_even_round_trip_cost_bps"], 5.0)
        self.assertEqual(
            [item["mean_net_return_pct"] for item in result["scenarios"]],
            [0.05, 0.04, 0.03, 0.0, -0.05],
        )
        self.assertTrue(all(item["observations"] == 12 for item in result["scenarios"]))

    def test_sma_series_requires_full_window(self):
        self.assertEqual(sma_series([1, 2, 3, 4], 3), [None, None, 2.0, 3.0])

    def test_rsi_is_unavailable_until_full_period(self):
        result = rsi_series([float(value) for value in range(25)], 21)
        self.assertTrue(all(value is None for value in result[:21]))
        self.assertEqual(result[21], 100.0)

    def test_no_sma200_fallback_or_early_events(self):
        candles = [
            {"ts": index * 3600, "close": 100.0 + index * 0.01,
             "open": 100.0, "high": 101.0, "low": 99.0}
            for index in range(150)
        ]
        self.assertEqual(build_events(candles), [])

    def test_forward_returns_are_direction_adjusted_for_sells(self):
        candles = [
            {"ts": index * 3600, "close": 100.0 - index,
             "open": 100.0, "high": 101.0, "low": 99.0}
            for index in range(60)
        ]
        event = {
            "index": 0, "timestamp": 0, "side": "SELL", "price": 100.0,
            "rsi_pass": True, "trend_pass": True,
        }
        result = summarize_events(candles, [event])
        self.assertEqual(
            result["cross_only"]["forward_returns"]["6"]["overlapping_close_to_close"]["mean_forward_return_pct"],
            6.0,
        )

    def test_data_audit_flags_irregular_timestamps(self):
        candles = [
            {"ts": 0, "open": 1, "high": 1, "low": 1, "close": 1},
            {"ts": 3600, "open": 1, "high": 1, "low": 1, "close": 1},
            {"ts": 10817, "open": 1, "high": 1, "low": 1, "close": 1},
        ]
        audit = audit_candles(candles)
        self.assertEqual(audit["off_hour_boundary_timestamps"], 1)
        self.assertEqual(audit["intervals_exactly_one_hour"], 1)
        self.assertEqual(audit["intervals_over_one_hour"], 1)

    def test_non_overlapping_results_enter_at_next_open(self):
        candles = [
            {"ts": i * 3600, "open": 100.0 + i, "close": 100.0 + i,
             "high": 101.0 + i, "low": 99.0 + i}
            for i in range(30)
        ]
        events = [
            {"index": 0, "side": "BUY", "price": 100.0,
             "rsi_pass": True, "trend_pass": True},
            {"index": 2, "side": "BUY", "price": 102.0,
             "rsi_pass": True, "trend_pass": True},
        ]
        result = summarize_events(candles, events)
        self.assertEqual(
            result["cross_only"]["forward_returns"]["6"]["non_overlapping_next_open_to_close"]["observations"],
            1,
        )

    def test_gap_sensitive_metrics_exclude_large_timestamp_gaps(self):
        candles = [
            {"ts": index * 3600 + (6 * 3600 if index >= 4 else 0),
             "open": 100.0 + index, "close": 100.0 + index,
             "high": 101.0 + index, "low": 99.0 + index}
            for index in range(20)
        ]
        event = {"index": 0, "side": "BUY", "price": 100.0,
                 "rsi_pass": True, "trend_pass": True}
        result = summarize_events(candles, [event])
        horizon = result["cross_only"]["forward_returns"]["6"]
        self.assertEqual(horizon["non_overlapping_next_open_to_close"]["observations"], 1)
        self.assertEqual(horizon["non_overlapping_continuous_only_max_gap_1_5h"]["observations"], 0)
        self.assertEqual(horizon["elapsed_time_diagnostics"]["trades_crossing_gap_over_1_5h"], 1)

    def test_risk_simulation_uses_stop_first_when_stop_and_target_touch_same_bar(self):
        candles = [
            {"ts": i * 3600, "open": 100.0, "high": 100.0,
             "low": 100.0, "close": 100.0}
            for i in range(4)
        ]
        candles[1].update({"high": 106.0, "low": 98.0})
        event = {"index": 0, "side": "BUY"}
        result = simulate_risk_management(
            candles, [event], {"sl": 2.0, "tp": 5.0, "be_buffer": 0.5}, 2
        )
        self.assertEqual(result["exit_reasons"], {"SL": 1})
        self.assertAlmostEqual(result["mean_forward_return_pct"], -2.0)

    def test_risk_simulation_moves_stop_after_half_target(self):
        candles = [
            {"ts": i * 3600, "open": 100.0, "high": 100.0,
             "low": 100.0, "close": 100.0}
            for i in range(4)
        ]
        candles[1].update({"high": 103.0, "low": 100.4, "close": 101.0})
        candles[2].update({"open": 100.5, "high": 102.0, "low": 100.4, "close": 101.0})
        event = {"index": 0, "side": "BUY"}
        result = simulate_risk_management(
            candles, [event], {"sl": 2.0, "tp": 4.0, "be_buffer": 0.5}, 2
        )
        self.assertEqual(result["exit_reasons"], {"BE_AFTER_HALF_TP": 1})
        self.assertAlmostEqual(result["mean_forward_return_pct"], 1.25)

    def test_half_take_profit_realizes_half_and_remaining_position_reaches_target(self):
        candles = [
            {"ts": i * 3600, "open": 100.0, "high": 100.0,
             "low": 100.0, "close": 100.0}
            for i in range(4)
        ]
        candles[1].update({"high": 105.0, "low": 101.0, "close": 104.0})
        event = {"index": 0, "side": "BUY"}
        result = simulate_risk_management(
            candles, [event], {"sl": 2.0, "tp": 4.0, "be_buffer": 0.5}, 2
        )
        self.assertEqual(result["exit_reasons"], {"TP": 1})
        self.assertEqual(result["half_position_closed_count"], 1)
        self.assertAlmostEqual(result["mean_forward_return_pct"], 3.0)

    def test_current_executor_behavior_keeps_full_position_and_moves_stop(self):
        candles = [
            {"ts": i * 3600, "open": 100.0, "high": 100.0,
             "low": 100.0, "close": 100.0}
            for i in range(4)
        ]
        candles[1].update({"high": 103.0, "low": 101.0, "close": 102.5})
        candles[2].update({"open": 100.6, "high": 102.0, "low": 100.4, "close": 101.0})
        result = simulate_executor_behavior(
            candles, [{"index": 0, "side": "BUY"}],
            {"sl": 2.0, "tp": 4.0, "be_buffer": 0.5}, 2
        )
        self.assertEqual(result["exit_reasons"], {"BE_AFTER_HALF_TP": 1})
        self.assertEqual(result["protection_activated_count"], 1)
        self.assertAlmostEqual(result["mean_forward_return_pct"], 0.5)

    def test_current_executor_behavior_keeps_full_position_to_full_target(self):
        candles = [
            {"ts": i * 3600, "open": 100.0, "high": 100.0,
             "low": 100.0, "close": 100.0}
            for i in range(4)
        ]
        candles[1].update({"high": 103.0, "low": 101.0, "close": 102.5})
        candles[2].update({"open": 100.6, "high": 105.0, "low": 101.0, "close": 104.0})
        result = simulate_executor_behavior(
            candles, [{"index": 0, "side": "BUY"}],
            {"sl": 2.0, "tp": 4.0, "be_buffer": 0.5}, 2
        )
        self.assertEqual(result["exit_reasons"], {"TP": 1})
        self.assertAlmostEqual(result["mean_forward_return_pct"], 4.0)

    def test_holdout_metrics_use_only_signals_after_chronological_split(self):
        candles = [
            {"ts": index * 3600, "open": 100.0, "high": 101.0,
             "low": 99.0, "close": 100.0}
            for index in range(100)
        ]
        events = [
            {"index": 10, "side": "BUY", "price": 100.0,
             "rsi_pass": True, "trend_pass": True},
            {"index": 75, "side": "BUY", "price": 100.0,
             "rsi_pass": True, "trend_pass": True},
        ]
        result = summarize_events(candles, events, asset="EURUSD")
        holdout = result["cross_only"]["out_of_sample_risk_management_48_bars"]
        self.assertEqual(holdout["holdout_start_index"], 70)
        self.assertEqual(holdout["holdout_signal_count"], 1)
        self.assertEqual(holdout["observations"], 1)

    def test_gap_open_below_break_even_stop_fills_at_open_after_half_tp(self):
        candles = [
            {"ts": i * 3600, "open": 100.0, "high": 100.0,
             "low": 100.0, "close": 100.0}
            for i in range(4)
        ]
        candles[1].update({"high": 103.0, "low": 101.0, "close": 102.5})
        candles[2].update({"open": 100.2, "high": 101.0, "low": 100.1, "close": 100.4})
        result = simulate_risk_management(
            candles, [{"index": 0, "side": "BUY"}],
            {"sl": 2.0, "tp": 4.0, "be_buffer": 0.5}, 2
        )
        self.assertEqual(result["exit_reasons"], {"BE_AFTER_HALF_TP": 1})
        self.assertAlmostEqual(result["mean_forward_return_pct"], 1.1)

    def test_extension_filter_is_applied_to_crypto_holdout_signals(self):
        candles = [
            {"ts": index * 3600, "open": 100.0, "high": 101.0,
             "low": 99.0, "close": 100.0}
            for index in range(100)
        ]
        events = [{
            "index": 75, "side": "BUY", "price": 100.0,
            "rsi_pass": True, "trend_pass": True,
            "move_from_base_pct": 3.0, "counter_stretch": False,
        }]
        result = summarize_events(candles, events, asset="BTCUSD")
        self.assertEqual(result["current_filters_strict_sma200"]["signals"], 1)
        self.assertEqual(result["current_filters_with_extension"]["signals"], 0)
        diagnostics = result["current_filters_with_extension"]["extension_filter_diagnostics"]
        self.assertEqual(diagnostics["holdout_candidate_crossovers"], 1)
        self.assertEqual(diagnostics["holdout_blocked"], 1)

    def test_extension_filter_is_not_applied_to_fx(self):
        candles = [
            {"ts": index * 3600, "open": 100.0, "high": 101.0,
             "low": 99.0, "close": 100.0}
            for index in range(100)
        ]
        events = [{
            "index": 75, "side": "BUY", "price": 100.0,
            "rsi_pass": True, "trend_pass": True,
            "move_from_base_pct": 3.0, "counter_stretch": True,
        }]
        result = summarize_events(candles, events, asset="EURUSD")
        self.assertEqual(result["current_filters_with_extension"]["signals"], 1)
        diagnostics = result["current_filters_with_extension"]["extension_filter_diagnostics"]
        self.assertFalse(diagnostics["applied"])

    def test_directional_rsi_threshold_selection_uses_training_only(self):
        candles = [
            {"ts": index * 3600, "open": 100.0 + index * 0.1,
             "high": 100.2 + index * 0.1, "low": 99.8 + index * 0.1,
             "close": 100.0 + index * 0.1}
            for index in range(400)
        ]
        events = []
        for index, rsi_value in zip((10, 60, 110, 160, 210), (46, 48, 50, 52, 55)):
            events.append({
                "index": index, "side": "BUY", "rsi21": rsi_value,
                "rsi_pass": rsi_value >= 48, "trend_pass": True,
                "move_from_base_pct": 0.1, "counter_stretch": False,
            })
        events.extend([
            {"index": 290, "side": "BUY", "rsi21": 49, "rsi_pass": True,
             "trend_pass": True, "move_from_base_pct": 0.1, "counter_stretch": False},
            {"index": 350, "side": "BUY", "rsi21": 51, "rsi_pass": True,
             "trend_pass": True, "move_from_base_pct": 0.1, "counter_stretch": False},
        ])
        first = analyze_direction_and_rsi(candles, events, "EURUSD")
        chosen = first["rsi_threshold_research"]["BUY"]["selected_on_training_only"]
        self.assertEqual(chosen, 45)
        threshold_result = first["rsi_threshold_research"]["BUY"]
        self.assertIn("training_executor_simulation", threshold_result["training_grid"][0])
        self.assertIn("holdout_current_executor_simulation", threshold_result)
        self.assertFalse(threshold_result["costs_modeled"])
        self.assertEqual(first["current_filter_directional_performance_48_bars"]["BUY"]["holdout"]["observations"], 2)

        changed_holdout = [dict(candle) for candle in candles]
        for index in range(280, 400):
            changed_holdout[index]["open"] *= 1.5
            changed_holdout[index]["close"] *= 1.5
            changed_holdout[index]["high"] *= 1.5
            changed_holdout[index]["low"] *= 1.5
        second = analyze_direction_and_rsi(changed_holdout, events, "EURUSD")
        self.assertEqual(second["rsi_threshold_research"]["BUY"]["selected_on_training_only"], chosen)

    def test_filter_variants_are_separated(self):
        candles = [
            {"ts": index * 3600, "close": 100.0 + index,
             "open": 100.0, "high": 101.0, "low": 99.0}
            for index in range(60)
        ]
        events = [
            {"index": 0, "side": "BUY", "price": 100.0,
             "rsi_pass": True, "trend_pass": False},
            {"index": 1, "side": "BUY", "price": 101.0,
             "rsi_pass": True, "trend_pass": True},
        ]
        result = summarize_events(candles, events)
        self.assertEqual(result["cross_only"]["signals"], 2)
        self.assertEqual(result["current_filters_strict_sma200"]["signals"], 1)


    def test_walk_forward_uses_expanding_training_and_unseen_test_blocks(self):
        candles = [
            {"ts": i * 3600, "open": 100.0, "high": 101.0,
             "low": 99.0, "close": 100.0}
            for i in range(1003)
        ]
        events = []
        for index in range(210, 990, 10):
            events.append({
                "index": index, "side": "BUY", "price": 100.0,
                "rsi21": 50.0, "trend_pass": True,
                "move_from_base_pct": 0.1, "counter_stretch": False,
            })
        result = analyze_walk_forward(candles, events, "EURUSD")
        self.assertEqual(result["fold_count"], 5)
        self.assertTrue(result["test_blocks_are_chronological_and_unseen_during_selection"])
        first = result["folds"][0]
        self.assertEqual(first["training_end_exclusive"], 501)
        self.assertEqual(first["test_start_index"], 501)
        self.assertEqual(result["folds"][-1]["test_end_exclusive"], 1003)
        self.assertEqual(result["fold_count"], 5)
        self.assertEqual(first["sides"]["BUY"]["training_candidate_count"], 25)
        self.assertTrue(all(
            event["index"] < first["training_end_exclusive"]
            for event in events if event["index"] < 500
        ))
        self.assertGreater(
            result["aggregate_out_of_sample"]["BUY"]["out_of_sample_observations"], 0
        )
        self.assertFalse(result["costs_modeled"])

    def test_walk_forward_applies_crypto_extension_filter(self):
        candles = [
            {"ts": i * 3600, "open": 100.0, "high": 101.0,
             "low": 99.0, "close": 100.0}
            for i in range(1000)
        ]
        events = [{
            "index": 600, "side": "BUY", "price": 100.0,
            "rsi21": 60.0, "trend_pass": True,
            "move_from_base_pct": 3.0, "counter_stretch": False,
        }]
        result = analyze_walk_forward(candles, events, "BTCUSD")
        self.assertTrue(result["extension_filter_applied"])
        self.assertEqual(result["folds"][1]["sides"]["BUY"]["test_candidate_count"], 0)


if __name__ == "__main__":
    unittest.main()
