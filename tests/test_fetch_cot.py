import csv
import json
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

from scripts import fetch_cot as cot


def row(day, net):
    raw = {key: "0" for key in cot.REQUIRED.values()}
    raw.update(report_date_as_yyyy_mm_dd=day, open_interest_all="400000",
               m_money_positions_long_all=str(net + 25000), m_money_positions_short_all="25000")
    return raw


class COTTests(unittest.TestCase):
    def setUp(self):
        self.rows = [row(day, net) for day, net in (
            ("2026-11-17", 102942), ("2026-11-24", 101411), ("2026-12-01", 92294),
            ("2026-12-08", 98851), ("2026-12-14", 107629), ("2026-12-16", 106910),
        )]

    def test_observation_and_weekly_differences(self):
        latest = cot.derive(cot.normalize(self.rows)[0])[-1]
        self.assertEqual((latest["baseline_prev_release_date"], latest["mm_net_chg_prev_release"]),
                         ("2026-12-14", -719))
        self.assertEqual((latest["baseline_1w_date"], latest["mm_net_chg_1w"]), ("2026-12-08", 8059))
        self.assertEqual((latest["baseline_4w_date"], latest["mm_net_chg_4w"]), ("2026-11-17", 3968))

    def test_missing_week_not_backfilled(self):
        latest = cot.derive(cot.normalize([r for r in self.rows if r["report_date_as_yyyy_mm_dd"] != "2026-12-08"])[0])[-1]
        self.assertIsNone(latest["mm_net_chg_1w"])
        self.assertEqual(latest["mm_net_chg_prev_release"], -719)

    def test_rank_uses_latest_row_per_calendar_week(self):
        rows = [row("2026-12-01", 100), row("2026-12-07", 100),
                row("2026-12-08", 400), row("2026-12-16", 200)]
        with patch.object(cot, "WINDOWS", (3,)):
            updated = cot.derive(cot.normalize(rows)[0])
        self.assertEqual(updated[-1]["mm_net_oi_pctile_3w"], 66.7)

    def test_calendar_before_release_holiday_and_expiry(self):
        def state(stamp, observed):
            return cot.freshness(datetime.fromisoformat(stamp), date.fromisoformat(observed))[0]
        self.assertEqual(state("2026-12-23T15:29:00-05:00", "2026-12-16"), "current")
        self.assertEqual(state("2026-12-23T15:30:00-05:00", "2026-12-16"), "data_pending")
        self.assertEqual(state("2026-12-25T20:00:00-05:00", "2026-12-21"), "current")
        self.assertEqual(state("2026-12-25T20:00:00-05:00", "2026-12-16"), "stale")
        self.assertEqual(state("2027-01-04T18:00:00-05:00", "2026-12-28"), "calendar_review")
        self.assertEqual(state("2027-01-11T18:00:00-05:00", "2027-01-06"), "calendar_review")

    def test_output_and_exit_codes_preserve_last_good_csv(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            csv_path, status_path = root/"data.csv", root/"status.json"
            with patch.multiple(cot, DATA_DIR=root, OUT_CSV=csv_path, OUT_STATUS=status_path):
                with patch.object(cot, "fetch_rows", return_value=self.rows):
                    good = cot.main(datetime.fromisoformat("2026-12-18T20:00:00-05:00"))
                    self.assertEqual(good, 0)
                    self.assertTrue(json.loads(status_path.read_text())["ok"])
                    with csv_path.open() as f:
                        self.assertEqual(list(csv.DictReader(f))[-1]["mm_net_chg_prev_release"], "-719")
                    saved = csv_path.read_bytes()
                    self.assertEqual(cot.main(datetime.fromisoformat("2026-12-23T16:00:00-05:00")), 2)
                    self.assertEqual(json.loads(status_path.read_text())["state"], "data_pending")
                    self.assertEqual(cot.main(datetime.fromisoformat("2026-12-23T23:00:00-05:00")), 1)
                    stale=json.loads(status_path.read_text())
                    self.assertEqual(stale["state"], "stale")
                    self.assertEqual(stale["observed_report_date"], "2026-12-16")
                    self.assertNotIn("latest_report_date", stale)
                with patch.object(cot, "fetch_rows", side_effect=TimeoutError("fixture")):
                    self.assertEqual(cot.main(datetime.fromisoformat("2026-12-24T01:00:00-05:00")), 1)
                    self.assertEqual(json.loads(status_path.read_text())["state"], "failed")
                self.assertEqual(csv_path.read_bytes(), saved)


if __name__ == "__main__":
    unittest.main()
