"""Tests for Stage 1 PIT cohort classification, $100M mask, and pre-09:25 ET join guard."""
from datetime import date, datetime, timedelta
import pytest

from ci.stage1_pit_eligibility import (
    OwnershipInterval,
    ShareObservation,
    classify_cohort_identities,
    evaluate_stock_day_eligibility,
    filter_pit_records_before_open,
    is_record_knowable_before_open,
)


def test_pre_0925_et_cutoff_blocks_same_day_0925_and_date_only_same_day():
    d = date(2025, 6, 10)
    assert is_record_knowable_before_open(d, public_dt_et=datetime(2025, 6, 10, 9, 24, 59)) is True
    assert is_record_knowable_before_open(d, public_dt_et=datetime(2025, 6, 10, 9, 25, 0)) is False
    assert is_record_knowable_before_open(d, public_dt_et=datetime(2025, 6, 10, 16, 5, 0)) is False
    # Date-only records on D must be blocked (could have been filed after open)
    assert is_record_knowable_before_open(d, filed_date=date(2025, 6, 9)) is True
    assert is_record_knowable_before_open(d, filed_date=date(2025, 6, 10)) is False


def test_ownership_interval_blocks_undated_and_expired_ticker_joins():
    d = date(2024, 5, 1)
    intervals = [
        OwnershipInterval(ticker="ABCD", cik="0000111111", valid_from=date(2020, 1, 1), valid_to_exclusive=date(2023, 1, 1)),
        OwnershipInterval(ticker="ABCD", cik="0000222222", valid_from=date(2023, 1, 1), valid_to_exclusive=None),
    ]
    records = [
        {"cik": "111111", "filed_date": date(2024, 4, 20), "val": "wrong_old_issuer"},
        {"cik": "222222", "filed_date": date(2024, 4, 20), "val": "right_current_issuer"},
        {"cik": "222222", "public_dt_et": datetime(2024, 5, 1, 9, 26, 0), "val": "late_after_0925"},
    ]
    usable, status = filter_pit_records_before_open(records, d, ticker="ABCD", ownership_intervals=intervals)
    assert status == "OK"
    assert [r["val"] for r in usable] == ["right_current_issuer"]

    # Missing interval returns explicit NOT_READY, never guesses
    usable_none, status_none = filter_pit_records_before_open(records, d, ticker="UNMAPPED", ownership_intervals=intervals)
    assert usable_none == []
    assert status_none == "NOT_READY:NO_DATED_TICKER_CIK_OWNERSHIP"


def test_cohort_classification_separates_etfs_and_quarantined_etns_across_8439_names():
    report = classify_cohort_identities()
    assert report["retained_total"] == 8439
    assert report["scoring_gate"] == "CLOSED"
    cats = report["category_counts"]
    assert cats["QUARANTINED_ETN_PRODUCT_ALIAS"] == 24
    assert cats["KNOWN_ETF_OR_TRUST"] >= 20
    assert report["tickers"]["AAAU"]["is_etf_or_product_alias"] is True
    assert report["tickers"]["AAPL"]["category"] == "CORPORATE_UNIQUE_CIK"


def test_stock_day_eligibility_100m_mcap_and_zero_future_lookahead():
    start = date(2024, 1, 2)
    bars = [
        {"date": start + timedelta(days=i), "close": 25.0, "volume": 600_000.0}
        for i in range(70)
    ]
    setup_d = start + timedelta(days=65)

    # Without PIT shares -> explicit NOT_READY:NO_PIT_SHARES_BEFORE_D (never guesses ELIGIBLE or DROP)
    no_shares = evaluate_stock_day_eligibility("TEST", bars, [setup_d])
    assert no_shares["rows"][0]["mcap_100m_status"] == "NOT_READY:NO_PIT_SHARES_BEFORE_D"
    assert no_shares["rows"][0]["final_eligibility"] == "NOT_READY:NO_PIT_SHARES_BEFORE_D"

    # With 5M shares filed before D (5M * $25 = $125M >= $100M) -> ELIGIBLE
    shares = [
        ShareObservation(shares=5_000_000, filed_date=setup_d - timedelta(days=10)),
        # Future huge dilution/reverse split filed on D at 09:26 ET MUST NOT leak into D!
        ShareObservation(shares=1_000_000, filed_date=setup_d, accepted_dt_et=datetime.combine(setup_d, datetime.min.time()).replace(hour=9, minute=26)),
    ]
    res_clean = evaluate_stock_day_eligibility("TEST", bars, [setup_d], share_observations=shares)
    assert res_clean["rows"][0]["pit_market_cap_usd"] == 125_000_000.0
    assert res_clean["rows"][0]["final_eligibility"] == "ELIGIBLE"

    # Mutate bars on setup_d and > setup_d wildly -> hash and eligibility on setup_d must be identical
    mutated_bars = [
        (dict(b, close=0.01, volume=0.0) if b["date"] >= setup_d else dict(b))
        for b in bars
    ]
    res_mutated = evaluate_stock_day_eligibility("TEST", mutated_bars, [setup_d], share_observations=shares)
    assert res_clean["eligibility_mask_sha256"] == res_mutated["eligibility_mask_sha256"]
