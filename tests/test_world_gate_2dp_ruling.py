import copy
import json

import pytest

from ci.world_gate_2dp_ruling import (
    AGREED_SAMPLES,
    PINNED_SHA256,
    ROOT,
    calculated_cell_passes_2dp,
    quantize_2dp,
    verify_hard_facts,
    verify_sha256,
)


def test_committed_ruling_receipt_matches_pinned_artifacts_and_keeps_scoring_closed():
    verify_sha256(
        ROOT / "docs" / "PRICE_FULL_COHORT_PIT_MEASURED_V1.json",
        PINNED_SHA256["official_measured"],
        "official_measured",
    )
    receipt = json.loads((ROOT / "docs" / "PRICE_WORLD_GATE_2DP_RULING_V1.json").read_text())
    assert receipt["format"] == "PRICE_WORLD_GATE_2DP_RULING_V1"
    assert receipt["pinned_sha256"] == PINNED_SHA256
    assert receipt["samples_checked"] == list(AGREED_SAMPLES)
    assert receipt["all_agreed_samples_pass_2dp_ruling"] is True
    assert receipt["price_packet_replay_2dp_world_gate"] == "PASS"
    assert receipt["scoring_gate"] == "CLOSED"
    assert receipt["answer_matrix_gate"] == "NOT_RUN"
    for tk, expected_cells in [("AQMS", 1), ("BYRN", 16), ("AZIO", 1)]:
        entry = receipt["per_ticker"][tk]
        assert entry["hard_facts_pass"] is True
        assert entry["evaluated_cells_count"] == expected_cells
        assert entry["sample_passes_2dp_ruling"] is True
        for cell in entry["cells"]:
            recheck = calculated_cell_passes_2dp(
                cell["stored_code"],
                cell["official_replay_code"],
                cell["left64"],
                cell["right64"],
                cell["local_left64"],
                cell["local_right64"],
            )
            assert recheck["passes_2dp"] is True
            assert recheck["abs_diff_2dp"] == "0.00"


def test_strict_2dp_rejects_real_differences_and_0005_rounding_boundaries():
    assert calculated_cell_passes_2dp(2, 1, 2.611, 2.581)["passes_2dp"] is False
    assert calculated_cell_passes_2dp(2, 1, 2.575000000000001, 2.574999999999999)["passes_2dp"] is False
    even_v, up_v = quantize_2dp(2.565)
    assert even_v != up_v
    assert calculated_cell_passes_2dp(2, 1, 2.565, 2.565)["passes_2dp"] is False
    assert calculated_cell_passes_2dp(0, 1, 1.0, 1.0)["passes_2dp"] is False


def test_hard_facts_zero_tolerance():
    plan = {
        "calendar_sha256": "cal",
        "registry": {"sha256": "reg"},
        "frozen_build_request": {"corrected_recipe_fingerprint": "rec"},
    }
    ref = {"ticker": "AQMS", "query_rows": 1712, "raw_sha256": "raw", "answer_container_sha256": "pkt"}
    good = {
        "measurement_complete": True,
        "ticker": "AQMS",
        "query_rows": 1712,
        "raw_sha256": "raw",
        "calendar_sha256": "cal",
        "packet_sha256": "pkt",
        "registry_sha256": "reg",
        "recipe_fingerprint": "rec",
        "alignment_gate": "PASS",
        "alignment_checks": [{"different_cells": 0}],
        "prefix_gate": "PASS",
        "prefix_checks": [{"different_cells": 0}],
        "packet_replay": [{"missing_differences": 0}],
    }
    assert verify_hard_facts(good, plan, ref)["hard_facts_pass"] is True
    for k, v in [("raw_sha256", "x"), ("packet_sha256", "x"), ("alignment_gate", "FAIL"), ("prefix_gate", "FAIL")]:
        bad = copy.deepcopy(good)
        bad[k] = v
        assert verify_hard_facts(bad, plan, ref)["hard_facts_pass"] is False
