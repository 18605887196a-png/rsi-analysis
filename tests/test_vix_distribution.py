import datetime
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'lib'))
import vix_distribution as vix


class VixDailyCloseTests(unittest.TestCase):
    def test_daily_bar_for_today_is_excluded_before_close(self):
        rows = pd.DataFrame([
            {'date': datetime.date(2026, 11, 16), 'close': 19.30},
            {'date': datetime.date(2026, 11, 17), 'close': 88.88},
        ])
        before_close = datetime.datetime(2026, 11, 17, 16, 59, tzinfo=vix.NY_TZ)
        cleaned = vix._clean_daily_frame(rows, cutoff=vix.latest_completed_trade_date(before_close))
        self.assertEqual(cleaned.iloc[-1]['date'].date(), datetime.date(2026, 11, 16))
        self.assertEqual(float(cleaned.iloc[-1]['close']), 19.30)

    def test_today_can_be_used_only_after_daily_close_buffer(self):
        before_buffer = datetime.datetime(2026, 11, 17, 16, 59, tzinfo=vix.NY_TZ)
        after_buffer = datetime.datetime(2026, 11, 17, 17, 0, tzinfo=vix.NY_TZ)
        self.assertEqual(vix.latest_completed_trade_date(before_buffer), datetime.date(2026, 11, 16))
        self.assertEqual(vix.latest_completed_trade_date(after_buffer), datetime.date(2026, 11, 17))

    def test_cboe_parser_uses_close_and_filters_future_date(self):
        start = datetime.date(1990, 1, 2)
        rows = ['DATE,OPEN,HIGH,LOW,CLOSE']
        for i in range(6000):
            day = start + datetime.timedelta(days=i)
            rows.append(f'{day:%m/%d/%Y},20,25,18,21.25')
        rows.append('11/17/2026,20,24,19,88.88')
        parsed = vix.parse_cboe_daily_csv('\n'.join(rows), cutoff=datetime.date(2026, 11, 16))
        self.assertEqual(parsed.iloc[0]['date'].date(), start)
        self.assertEqual(float(parsed.iloc[-1]['close']), 21.25)
        self.assertLessEqual(parsed.iloc[-1]['date'].date(), datetime.date(2026, 11, 16))

    def test_yahoo_daily_rows_are_appended_after_cboe_history(self):
        old = pd.DataFrame([
            {'date': pd.Timestamp('2026-11-13'), 'close': 19.30},
            {'date': pd.Timestamp('2026-11-16'), 'close': 22.91},
        ])
        yahoo = pd.DataFrame([
            {'date': pd.Timestamp('2026-11-16'), 'close': 22.91},
            {'date': pd.Timestamp('2026-11-17'), 'close': 23.50},
        ])
        with patch.object(vix, 'latest_completed_trade_date', return_value=datetime.date(2026, 11, 16)), \
             patch.object(vix, 'fetch_cboe_daily_history', return_value=old), \
             patch.object(vix, 'fetch_yahoo_daily_history', return_value=yahoo):
            combined = vix.fetch_vix_history()
        self.assertEqual(combined.iloc[-1]['date'].date(), datetime.date(2026, 11, 16))
        self.assertEqual(float(combined.iloc[-1]['close']), 22.91)
        self.assertEqual(combined.attrs['source'], 'Cboe official daily close')

    def test_source_failure_keeps_existing_snapshot_unchanged(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            json_path = os.path.join(temp_dir, 'vix.json')
            html_path = os.path.join(temp_dir, 'index.html')
            old_json = '{"date_range":["1990-01-02","2026-10-14"],"current":15.32}\n'
            old_html = 'const VIX_DIST = {"date_range":["1990-01-02","2026-10-14"],"current":15.32};\n'
            with open(json_path, 'w', encoding='utf-8') as handle:
                handle.write(old_json)
            with open(html_path, 'w', encoding='utf-8') as handle:
                handle.write(old_html)
            with patch.object(vix, 'JSON_OUT', json_path), \
                 patch.object(vix, 'INDEX_HTML', html_path), \
                 patch.object(vix, 'fetch_vix_history', side_effect=RuntimeError('source offline')):
                self.assertFalse(vix.main())
            with open(json_path, 'r', encoding='utf-8') as handle:
                self.assertEqual(handle.read(), old_json)
            with open(html_path, 'r', encoding='utf-8') as handle:
                self.assertEqual(handle.read(), old_html)

    def test_older_source_date_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            json_path = os.path.join(temp_dir, 'vix.json')
            html_path = os.path.join(temp_dir, 'index.html')
            old = {'date_range': ['1990-01-02', '2026-11-16'], 'latest_close_date': '2026-11-16', 'current': 22.91}
            with open(json_path, 'w', encoding='utf-8') as handle:
                json.dump(old, handle)
            with open(html_path, 'w', encoding='utf-8') as handle:
                handle.write('const VIX_DIST = {"current":22.91};')
            stale = pd.DataFrame([{'date': pd.Timestamp('2026-11-13'), 'close': 19.30}])
            with patch.object(vix, 'JSON_OUT', json_path), \
                 patch.object(vix, 'INDEX_HTML', html_path), \
                 patch.object(vix, 'fetch_vix_history', return_value=stale):
                self.assertFalse(vix.main())
            with open(json_path, 'r', encoding='utf-8') as handle:
                self.assertEqual(json.load(handle), old)


if __name__ == '__main__':
    unittest.main()
