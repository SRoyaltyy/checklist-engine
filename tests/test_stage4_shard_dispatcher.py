"""Tests for Stage 4 full-universe shard partitioning and SHA-verified shard execution."""
from datetime import date
from pathlib import Path
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from ci.stage4_shard_dispatcher import run_shard, select_shard_rows


def test_shard_partitioning_covers_all_8439_stocks_without_overlap():
    seen = []
    for idx in range(7):
        part, total = select_shard_rows(shard_index=idx, shard_count=7)
        assert total == 8439
        seen.extend(r["price_ticker"] for r in part)
    assert len(seen) == 8439
    assert len(set(seen)) == 8439


def test_run_shard_produces_manifest_bitplanes_and_enforces_closed_scoring_gate(tmp_path):
    bars_dir = tmp_path / "bars"
    out_dir = tmp_path / "out"
    bars_dir.mkdir()

    # Build synthetic AAPL bars aligned to frozen NYSE sessions
    from ci.stage4_binary_master_runner import load_session_calendar
    slot_of, _, _ = load_session_calendar()
    dates = sorted(d for d in slot_of if date(2023, 1, 1) <= d <= date(2024, 6, 10))
    rows = [
        {
            "ticker": "AAPL",
            "date": d,
            "open": 150.0 + i * 0.1,
            "high": 152.0 + i * 0.1,
            "low": 149.0 + i * 0.1,
            "close": 151.0 + i * 0.1,
            "volume": 900_000.0,
        }
        for i, d in enumerate(dates)
    ]
    pq.write_table(pa.Table.from_pylist(rows), bars_dir / f"{'AAPL'.encode().hex()}.bars.parquet")

    manifest = run_shard(
        bars_dir,
        out_dir,
        tickers=["AAPL"],
        max_dates_per_stock=2,
        question_limit=120,
        verify_raw_sha=False,
        verify_leak_each_stock=True,
    )
    assert manifest["stocks_processed"] == 1
    assert manifest["cohort_complete"] is False
    assert manifest["total_leak_mismatches"] == 0
    assert manifest["scoring_gate"] == "CLOSED"
    assert (out_dir / "STAGE4_SHARD_MANIFEST_V1.json").exists()


def test_legs_3atr_short_non_shock_merge_never_slices_empty_sequence():
    import numpy as np
    import world_binary_master as wbm
    # Reproduces consecutive short non-shock legs that crashed main @ d32c1ca with empty argmin
    closes = np.array([10.0, 12.2, 10.1, 12.3, 10.0, 10.2, 10.1, 10.3, 10.2, 10.4, 8.0, 8.1, 8.2], dtype=np.float64)
    atrs = np.full_like(closes, 0.5)
    legs = wbm._legs_3atr(
        closes, atrs,
        leg_atr=3.0, leg_min_bars=5, base_min_bars=5,
        retest_tol=0.5, break_atr=1.0, shock_max_bars=1,
    )
    assert legs is not None and len(legs) >= 1
    for leg in legs:
        assert 0 <= leg["start"] <= leg["end"] < len(closes)
