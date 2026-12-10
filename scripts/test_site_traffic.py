"""Regression checks for incomplete or failed Azure metrics responses."""
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import importlib.util
import io
import json
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('site_traffic', Path(__file__).with_name('site-traffic.py'))
traffic = importlib.util.module_from_spec(spec)
spec.loader.exec_module(traffic)

START = datetime(2026, 12, 8, tzinfo=timezone.utc)
END = START + timedelta(days=3)


def metric(data, **fields):
    return {'name': {'value': 'SiteHits'}, 'timeseries': [{'data': data}], **fields}


def point(day, total=None):
    return {'timeStamp': (START + timedelta(days=day)).isoformat(), 'total': total}


def response(*metrics, interval='P1D', timespan=None):
    return {
        'interval': interval,
        'timespan': timespan or f'{START.isoformat()}/{END.isoformat()}',
        'value': list(metrics),
    }


class TrafficTests(unittest.TestCase):
    def test_missing_metrics_are_not_zero(self):
        rows = traffic.summarize(response(), START, END)
        self.assertTrue(all(row['total'] is None for row in rows))

    def test_missing_days_remain_visible_in_partial_total(self):
        payload = response(metric([point(0, 2), point(1), point(2, 3)]))
        row = traffic.summarize(payload, START, END)[0]
        self.assertEqual((row['total'], row['measured_days'], row['requested_days']), (5, 2, 3))

    def test_measured_zero_is_distinct_from_no_data(self):
        row = traffic.summarize(response(metric([point(0, 0)])), START, END)[0]
        self.assertEqual((row['total'], row['measured_days']), (0, 1))

    def test_metric_failure_is_not_silently_a_zero(self):
        with self.assertRaisesRegex(ValueError, 'could not return'):
            traffic.summarize(response(metric([], errorCode='InternalServerError')), START, END)

    def test_split_series_cannot_be_double_counted(self):
        with self.assertRaisesRegex(ValueError, 'split series'):
            traffic.summarize(response(metric([], timeseries=[{'data': []}, {'data': []}])), START, END)

    def test_out_of_window_buckets_cannot_replace_missing_days(self):
        payload = response(metric([point(-1, 200), point(0, 100), point(1), point(2, 38)]))
        row = traffic.summarize(payload, START, START + timedelta(days=2))[0]
        self.assertEqual((row['total'], row['measured_days'], row['requested_days']), (100, 1, 2))

    def test_days_only_partially_covered_by_readback_are_omitted(self):
        payload = response(
            metric([point(0, 2), point(1, 3), point(2, 5)]),
            timespan='2026-12-08T09:00:00Z/2026-12-10T18:00:00Z',
        )
        row = traffic.summarize(payload, START, END)[0]
        self.assertEqual((row['total'], row['measured_days'], row['requested_days']), (3, 1, 3))

    def test_duplicate_buckets_cannot_be_double_counted(self):
        duplicate = {'timeStamp': '2026-12-08T01:00:00+01:00', 'total': 5}
        with self.assertRaisesRegex(ValueError, 'duplicate SiteHits buckets'):
            traffic.summarize(response(metric([point(0, 2), duplicate])), START, END)

    def test_unaligned_and_unidentified_buckets_are_rejected(self):
        for timestamp in ('2026-12-08T02:00:00Z', '2026-12-08T00:00:00', None):
            with self.subTest(timestamp=timestamp):
                payload = response(metric([{'timeStamp': timestamp, 'total': 2}]))
                with self.assertRaisesRegex(ValueError, 'UTC midnight|timezone|Invalid timestamp'):
                    traffic.summarize(payload, START, END)

    def test_non_daily_grain_cannot_be_reported_as_days(self):
        with self.assertRaisesRegex(ValueError, 'one-day metric buckets'):
            traffic.summarize(response(metric([point(0, 1)]), interval='PT1H'), START, END)

    def test_equivalent_daily_interval_formats(self):
        for interval in ('PT24H', '1 day, 0:00:00'):
            with self.subTest(interval=interval):
                row = traffic.summarize(response(metric([point(0, 1)]), interval=interval), START, END)[0]
                self.assertEqual((row['total'], row['measured_days']), (1, 1))

    def test_missing_or_reversed_readback_timespan_is_rejected(self):
        payload = response(metric([point(0, 1)]))
        for span in (None, f'{END.isoformat()}/{START.isoformat()}'):
            with self.subTest(span=span):
                payload['timespan'] = span
                with self.assertRaisesRegex(ValueError, 'metrics timespan'):
                    traffic.summarize(payload, START, END)

    def test_cli_uses_same_utc_boundaries_for_query_and_report(self):
        class FixedClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2026, 12, 10, 14, 30, tzinfo=timezone.utc)

        payload = response(metric([point(0, 100), point(1), point(2, 38)]))
        result = subprocess.CompletedProcess(args=[], returncode=0, stdout=json.dumps(payload))
        output = io.StringIO()
        with (
            patch.object(traffic, 'datetime', FixedClock),
            patch.object(traffic.sys, 'argv', ['site-traffic.py', '--days', '2', '--json']),
            patch.object(traffic.subprocess, 'run', return_value=result) as run,
            redirect_stdout(output),
        ):
            traffic.main()

        command = run.call_args.args[0]
        self.assertEqual(command[command.index('--interval') + 1], 'PT24H')
        report = json.loads(output.getvalue())
        self.assertEqual(report['start_utc'], command[command.index('--start-time') + 1])
        self.assertEqual(report['end_utc_exclusive'], command[command.index('--end-time') + 1])
        self.assertEqual(report['end_utc_exclusive'], '2026-12-10T00:00:00Z')
        self.assertEqual(report['metrics'][0]['total'], 100)
        self.assertEqual(report['metrics'][0]['measured_days'], 1)


if __name__ == '__main__':
    unittest.main()
