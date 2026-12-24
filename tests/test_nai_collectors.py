"""Regression tests for Stage 1 no-AI OCC OI and FINRA/Cboe forward collectors."""
import datetime as dt
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts.nai import daily_forward, occ_oi_daily


class OccOiDailyTests(unittest.TestCase):
    def test_scheduled_cron_empty_occ_limit_resolves_to_zero(self):
        # Reproduces the exact scheduled GitHub Actions env where ${{ inputs.limit }} == ""
        self.assertEqual(occ_oi_daily.parse_int_env("OCC_LIMIT", default=0, environ={"OCC_LIMIT": ""}), 0)
        self.assertEqual(occ_oi_daily.parse_int_env("OCC_LIMIT", default=0, environ={"OCC_LIMIT": "  "}), 0)
        self.assertEqual(occ_oi_daily.parse_int_env("OCC_LIMIT", default=0, environ={}), 0)
        self.assertEqual(occ_oi_daily.parse_int_env("OCC_LIMIT", default=0, environ={"OCC_LIMIT": "25"}), 25)
        with self.assertRaises(ValueError):
            occ_oi_daily.parse_int_env("OCC_LIMIT", default=0, environ={"OCC_LIMIT": "-1"})
        with self.assertRaises(ValueError):
            occ_oi_daily.parse_int_env("OCC_LIMIT", default=0, environ={"OCC_LIMIT": "abc"})

    def test_delo_and_series_search_parsing_preserve_hyphen_tickers_and_contracts(self):
        delo = (
            "1AAPL \tAAPL  \tApple Inc (AMER/FLEX)\t\r\n"
            "1BRKB \tBRK.B \tBerkshire Hathaway Class B\t\r\n"
        )
        und = occ_oi_daily.parse_delo_underlyings(delo)
        self.assertEqual(und, {"AAPL", "BRK.B"})
        selected = occ_oi_daily.select_optionable_tickers(["AAPL", "BRK-B", "ZZZZ"], und, limit=0)
        self.assertEqual(selected, ["AAPL", "BRK-B"])
        self.assertEqual(occ_oi_daily.select_optionable_tickers(["AAPL", "BRK-B"], und, limit=1), ["AAPL"])

        sample_series = (
            "Series Search Results for AAPL\r\n"
            "ProductSymbol\tyear\tMonth\tDay\tInteger\tDec\tC/P\tCall\tPut\tPosition Limit\r\n"
            "2AAPL\t2026\t12\t22\t335\t000\tC P\t0\t0\t250000\r\n"
            "AAPL\t2026\t12\t23\t270\t500\tC P\t89\t18\t250000\r\n"
        )
        rows = occ_oi_daily.parse_series_search("AAPL", sample_series)
        self.assertEqual(
            rows,
            [
                ("AAPL", "2AAPL", "2026-12-22", 335.0, 0, 0),
                ("AAPL", "AAPL", "2026-12-23", 270.5, 89, 18),
            ],
        )

    def test_zero_parsed_rows_refuses_to_poison_release_with_empty_parquet(self):
        delo_bytes = b"1AAPL \tAAPL  \tApple Inc\t\r\n"
        with patch.object(occ_oi_daily.common, "ensure_release"), \
             patch.object(occ_oi_daily.common, "assets", return_value=set()), \
             patch.object(occ_oi_daily.common, "cohort", return_value=["AAPL"]), \
             patch.object(occ_oi_daily.common, "get", side_effect=[delo_bytes, RuntimeError("timeout")]), \
             patch.object(occ_oi_daily.common, "upload") as mock_upload:
            with self.assertRaisesRegex(RuntimeError, "refusing to publish an empty snapshot"):
                occ_oi_daily.main(
                    environ={"OCC_LIMIT": ""},
                    now_utc=dt.datetime(2026, 12, 24, 1, 0, tzinfo=dt.timezone.utc),
                )
            mock_upload.assert_not_called()


class DailyForwardTests(unittest.TestCase):
    def test_empty_finra_days_env_and_payload_validation(self):
        self.assertEqual(daily_forward.parse_int_env("FINRA_DAYS", default=30, environ={"FINRA_DAYS": ""}), 30)
        valid = (
            b"Date|Symbol|ShortVolume|ShortExemptVolume|TotalVolume|Market\r\n"
            b"20200102|AAPL|1000|10|2500|B,Q,N\r\n"
        )
        self.assertEqual(daily_forward.validate_finra_cnms_bytes(valid), 1)
        with self.assertRaises(ValueError):
            daily_forward.validate_finra_cnms_bytes(b"<html>404 Not Found</html>")
        with self.assertRaises(ValueError):
            daily_forward.validate_finra_cnms_bytes(b"Date|Symbol|ShortVolume|ShortExemptVolume|TotalVolume|Market\r\n")

    def test_start_date_backfill_honors_frozen_nyse_session_calendar_holidays(self):
        # 2020-01-01 (New Year's Day, Wednesday) and 2020-01-20 (MLK Day, Monday) are market holidays
        dates = daily_forward.plan_finra_dates(
            today=dt.date(2020, 1, 22),
            finra_days=30,
            start_date_str="2020-01-01",
        )
        self.assertNotIn(dt.date(2020, 1, 1), dates)
        self.assertIn(dt.date(2020, 1, 2), dates)
        self.assertNotIn(dt.date(2020, 1, 20), dates)
        self.assertIn(dt.date(2020, 1, 21), dates)

    def test_main_skips_existing_finra_assets_and_cleans_up_invalid_downloads(self):
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path.cwd()
            try:
                import os
                os.chdir(tmp)
                sessions_csv = Path(tmp) / "sessions.csv"
                sessions_csv.write_text("session_date\n2026-10-22\n2026-10-23\n", encoding="utf-8")

                def fake_get(url, dest=None, **kwargs):
                    if "20261023" in url:
                        Path(dest).write_bytes(
                            b"Date|Symbol|ShortVolume|ShortExemptVolume|TotalVolume|Market\n"
                            b"20261023|AAPL|500|0|1000|Q\n"
                        )
                    elif "cboe_" in str(dest):
                        Path(dest).write_bytes(b"DATE,OPEN,HIGH,LOW,CLOSE\n2026-10-23,15,16,14,15\n")
                    else:
                        Path(dest).write_bytes(b"<html>holiday error</html>")
                    return dest

                with patch.object(daily_forward.common, "ensure_release"), \
                     patch.object(daily_forward.common, "assets", return_value={"finra_CNMSshvol20261021.txt"}), \
                     patch.object(daily_forward.common, "get", side_effect=fake_get), \
                     patch.object(daily_forward.common, "upload") as mock_upload, \
                     patch.object(daily_forward, "INDEXES", ["VIX"]):
                    uploaded = daily_forward.main(
                        environ={"FINRA_DAYS": "", "FINRA_START_DATE": "2026-10-21"},
                        today=dt.date(2026, 10, 23),
                        sessions_csv=sessions_csv,
                    )
                self.assertEqual(uploaded, ["finra_CNMSshvol20261023.txt", "cboe_VIX_History.csv"])
                self.assertEqual(mock_upload.call_count, 2)
                self.assertFalse((Path(tmp) / "finra_CNMSshvol20261022.txt").exists())
            finally:
                os.chdir(cwd)


if __name__ == "__main__":
    unittest.main()
