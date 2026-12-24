"""Tests for Stage 5 Paper Probability Miner, governance gate, EV math, and sealed ledger."""
from pathlib import Path
import numpy as np
import pytest

from scoring.combine_v1 import (
    MinerConfig,
    append_sealed_strategy_record,
    enforce_stage5_gate,
    expected_gain_metrics,
)


def test_expected_gain_identity_and_win_rate_floors():
    # 5 trades: 3 wins of +4%, 2 losses of -2% -> WR = 0.60, avg_win = 0.04, avg_loss = 0.02
    # EV = 0.60*0.04 - 0.40*0.02 = 0.024 - 0.008 = +0.016 == mean(rets)
    rets = np.array([0.04, 0.04, 0.04, -0.02, -0.02], dtype=np.float64)
    m = expected_gain_metrics(rets)
    assert m["trades"] == 5
    assert m["win_rate"] == 0.6
    assert abs(m["expected_gain_net"] - float(np.mean(rets))) < 1e-9
    assert m["floors_passed"] == {"35pct": True, "40pct": True, "45pct": True, "50pct": True}

    # High payoff but 30% win rate -> positive EV, fails 40% default floor!
    low_wr = np.array([0.20, 0.20, 0.20, -0.02, -0.02, -0.02, -0.02, -0.02, -0.02, -0.02])
    m2 = expected_gain_metrics(low_wr)
    assert m2["expected_gain_net"] > 0
    assert m2["floors_passed"]["40pct"] is False


def test_counted_scoring_gate_fails_closed_until_full_matrix_and_owner_lock(tmp_path):
    cfg = MinerConfig(owner_rulings_locked=False)
    partial_manifest = {"cohort_complete": False, "total_leak_mismatches": 0}
    with pytest.raises(PermissionError, match="SCORING_GATE_CLOSED"):
        enforce_stage5_gate("COUNTED_PAPER_RUN", partial_manifest, cfg)

    # Smoke mode is explicitly allowed and marked uncounted
    smoke = enforce_stage5_gate("UNCOUNTED_PRICE_PIPELINE_SMOKE", partial_manifest, cfg)
    assert smoke["counted_score"] is False


def test_append_only_sealed_ledger_blocks_strategy_rule_mutation(tmp_path):
    ledger = tmp_path / "sealed_paper_ledger.jsonl"
    r1 = append_sealed_strategy_record(
        ledger,
        "STRAT_PRICE_V1_001",
        {"questions": ["BM1-aaa"], "hold_sessions": 5},
        [{"ticker": "AQMS", "setup_date": "2025-02-03", "action": "PAPER_BUY"}],
    )
    # Appending a new forward day under the EXACT SAME rule_spec is allowed
    r2 = append_sealed_strategy_record(
        ledger,
        "STRAT_PRICE_V1_001",
        {"questions": ["BM1-aaa"], "hold_sessions": 5},
        [{"ticker": "BYRN", "setup_date": "2025-02-04", "action": "PAPER_BUY"}],
    )
    assert r2["prev_record_sha256"] == r1["record_sha256"]

    # Changing the rule under an existing strategy_name MUST fail!
    with pytest.raises(ValueError, match="SEALED_RECORD_IMMUTABLE"):
        append_sealed_strategy_record(
            ledger,
            "STRAT_PRICE_V1_001",
            {"questions": ["BM1-aaa", "BM1-bbb"], "hold_sessions": 5},
            [],
        )
