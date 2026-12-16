#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import datetime
import json
import math
import os
import random
import sys
import unittest

import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
from data_fetcher import calculate_rsi
from oversold_distance import (
    FOCUS_CATEGORIES, THRESHOLDS, compute_from_frame, core_symbols,
    load_category_sets, required_drop_pct, rsi_from_state, wilder_state,
)


class OversoldDistanceTests(unittest.TestCase):
    @staticmethod
    def sample_prices():
        # 稳定、非平坦并含涨跌的价格序列，覆盖 Wilder 初始种子和后续递推。
        return [100 + 0.18 * i + 1.4 * math.sin(i * 0.73) + 0.35 * math.cos(i * 0.19)
                for i in range(80)]

    def test_wilder_state_matches_main_rsi14(self):
        prices = self.sample_prices()
        avg_gain, avg_loss, _ = wilder_state(prices)
        main_values = calculate_rsi(prices, 14)
        self.assertAlmostEqual(round(rsi_from_state(avg_gain, avg_loss), 2), main_values[-1], places=8)

    def test_drop_formula_reaches_each_available_threshold(self):
        prices = self.sample_prices()
        avg_gain, avg_loss, latest_price = wilder_state(prices)
        current_rsi = round(rsi_from_state(avg_gain, avg_loss), 1)
        tested = 0
        for threshold in THRESHOLDS:
            if current_rsi <= threshold:
                continue
            pct = required_drop_pct(avg_gain, avg_loss, latest_price, threshold, current_rsi)
            if pct is None:
                continue  # 数学上单日跌幅不可达的极端 RSI 情况
            next_price = latest_price * (1 - pct / 100)
            next_rsi = calculate_rsi(prices + [next_price], 14)[-1]
            self.assertAlmostEqual(next_rsi, threshold, delta=0.035)
            tested += 1
        self.assertGreaterEqual(tested, 2)

    def test_already_reached_threshold_is_null(self):
        self.assertIsNone(required_drop_pct(0.4, 0.7, 10.0, 35, 35.0))
        self.assertIsNone(required_drop_pct(0.4, 0.7, 10.0, 30, 29.9))

    def test_threshold_state_uses_main_one_decimal_rounding(self):
        rng = random.Random(2)
        prices = [100.0]
        for _ in range(80):
            prices.append(prices[-1] * (1 + rng.uniform(-0.012, 0.012)))
        dates = pd.date_range("2026-01-01", periods=len(prices), freq="D")
        frame = pd.DataFrame({"date": dates, "close": prices})
        frame["RSI_14"] = calculate_rsi(prices, 14)
        raw_rsi = rsi_from_state(*wilder_state(prices)[:2])
        source_rsi = float(frame["RSI_14"].iloc[-1])
        displayed_rsi = round(source_rsi, 1)
        # 此样本正落在两位→一位舍入边界：round(raw,1) 与页面的 round(round(raw,2),1) 不同。
        self.assertNotEqual(round(raw_rsi, 1), displayed_rsi)
        latest = {"date": dates[-1].strftime("%Y-%m-%d"), "price": round(prices[-1], 4), "rsi": displayed_rsi}
        snapshot = compute_from_frame(frame, "close", latest)
        self.assertEqual(snapshot["rsi"], displayed_rsi)

    def test_calendar_gaps_are_valid_bars_but_missing_price_is_not_bridged(self):
        prices = self.sample_prices()
        dates = [datetime.date(2026, 1, 1) + datetime.timedelta(days=i * 3) for i in range(len(prices))]
        frame = pd.DataFrame({"date": pd.to_datetime(dates), "close": prices})
        frame["RSI_14"] = calculate_rsi(frame["close"].tolist(), 14)
        latest = {"date": dates[-1].isoformat(), "price": round(prices[-1], 4),
                  "rsi": round(frame["RSI_14"].iloc[-1], 1)}
        row = compute_from_frame(frame, "close", latest)
        self.assertEqual(row["as_of"], dates[-1].isoformat())
        self.assertEqual(row["rsi"], latest["rsi"])

        # 末尾缺失记录不得伪装成“今天”的行情，快照日期保持最后有效 RSI 日期。
        frame2 = pd.concat([frame, pd.DataFrame([{"date": pd.Timestamp("2027-01-01"), "close": float("nan"), "RSI_14": float("nan")}])], ignore_index=True)
        self.assertEqual(compute_from_frame(frame2, "close", latest)["as_of"], dates[-1].isoformat())
        latest_wrong = dict(latest, date="2027-01-01")
        with self.assertRaisesRegex(ValueError, "日期与主数据不一致"):
            compute_from_frame(frame2, "close", latest_wrong)

    def test_core87_matches_page_and_excludes_remaining_51(self):
        from oversold_distance import _load_data_js
        sets = load_category_sets()
        funds = _load_data_js(os.path.join(ROOT, "result", "data.js"))
        actual_core = core_symbols(funds, sets)
        self.assertEqual(len(actual_core), 87)
        self.assertEqual(len(funds), 138)
        self.assertEqual(len(funds) - len(actual_core), 51)
        self.assertEqual(FOCUS_CATEGORIES, {
            "dividend", "bond_tier1", "global", "us_stock", "broad",
            "private", "bond", "hk", "commodity", "cn_stock",
        })
        self.assertEqual(len(sets["QUALITY_CODES"]), 21)
        self.assertEqual(len(sets["THEMATIC_CODES"]), 30)


if __name__ == "__main__":
    unittest.main(verbosity=2)
