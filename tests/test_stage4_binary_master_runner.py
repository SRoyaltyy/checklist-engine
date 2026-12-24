"""Tests for unified Stage 4 BINARY_MASTER batch runner, bitplane round-trip, and leak check."""
from datetime import date
import hashlib
import pytest

from ci.stage4_binary_master_runner import (
    evaluate_entry,
    evaluate_stock_sessions,
    load_session_calendar,
    load_unified_catalog,
    memoized_master_context,
    verify_no_lookahead,
)
import world_binary_master as wbm


@pytest.fixture(scope="module")
def calendar_and_catalog():
    slot_of, next_of, sess_sha = load_session_calendar()
    catalog, registry, reg_sha = load_unified_catalog()
    return slot_of, next_of, sess_sha, catalog, registry, reg_sha


def _synthetic_bars(slot_of, next_of, end_date=date(2025, 1, 15), count=320):
    ordered = sorted(d for d in slot_of if d <= end_date)[-count:]
    bars = {}
    for i, d in enumerate(ordered):
        avail = next_of[d]
        if avail is None:
            continue
        base = 20.0 + 0.05 * i + (0.4 if i % 2 == 0 else -0.25)
        op = base - 0.15
        hi = base + 0.45
        lo = base - 0.40
        cl = base + 0.10
        vol = float(600_000 + (i % 17) * 25_000)
        bars[slot_of[d]] = wbm.NativeBar(
            end=d, available_from=avail,
            open=op, high=hi, low=lo, close=cl,
            volume=vol, dollar=cl * vol,
        )
    return bars


def test_unified_catalog_counts_match_113470_plus_114_sec_definitions(calendar_and_catalog):
    _, _, _, catalog, registry, _ = calendar_and_catalog
    bm1 = sum(1 for e in catalog if e["kind"] == "BM1")
    ladders = sum(1 for e in catalog if e["kind"] == "LADDER_ADDON")
    sec = sum(1 for e in catalog if e["kind"] == "SEC_OPTIONS")
    assert bm1 == 110_806
    assert ladders == 2_664
    assert bm1 + ladders == 113_470
    assert sec == 114
    assert len(catalog) == 113_584
    assert len(registry) == 113_584


def test_memoized_evaluator_is_bit_identical_to_raw_evaluate_master(calendar_and_catalog):
    slot_of, next_of, _, catalog, _, _ = calendar_and_catalog
    bars = _synthetic_bars(slot_of, next_of)
    setup_d = date(2025, 1, 10)
    exp_slot = slot_of[setup_d] - 1

    # Stride across all 110,806 BM1 definitions + ladders + SEC entries
    sample = catalog[::450]
    raw_out = [evaluate_entry(e, bars, setup_d, exp_slot) for e in sample]
    with memoized_master_context():
        fast_out = [evaluate_entry(e, bars, setup_d, exp_slot) for e in sample]
    assert fast_out == raw_out


def test_bitplane_roundtrip_not_ready_reasons_and_zero_lookahead(calendar_and_catalog):
    slot_of, next_of, sess_sha, catalog, registry, _ = calendar_and_catalog
    bars = _synthetic_bars(slot_of, next_of)
    setup_d = date(2025, 1, 10)

    # Include BM1, LADDER_ADDON, and SEC_OPTIONS slices
    bm1_slice = [e for e in catalog if e["kind"] == "BM1"][:300]
    ladder_slice = [e for e in catalog if e["kind"] == "LADDER_ADDON"][:25]
    sec_slice = [e for e in catalog if e["kind"] == "SEC_OPTIONS"][:25]
    sub_cat = bm1_slice + ladder_slice + sec_slice
    sub_reg = [{"question_id": e["question_id"], "outcomes": [0, 1]} for e in sub_cat]

    res = evaluate_stock_sessions(
        "SYNTH",
        bars,
        [setup_d],
        slot_of,
        sub_cat,
        sub_reg,
        input_manifest_sha256=hashlib.sha256(sess_sha.encode()).hexdigest(),
    )
    assert res["scoring_gate"] == "CLOSED"
    assert res["cells_total"] == 350
    assert sum(res["totals"].values()) == 350
    # Unplugged SEC/Options and unbound Ladders must report explicit NOT_READY reasons, never NO
    assert res["not_ready_reasons"].get("LADDER_ADDON_UNBOUND") == 25
    assert any(k.startswith("MISSING_FEED:") for k in res["not_ready_reasons"])

    leak = verify_no_lookahead(bars, setup_d, slot_of, sub_cat)
    assert leak["status"] == "PASS"
    assert leak["leak_mismatches"] == 0
