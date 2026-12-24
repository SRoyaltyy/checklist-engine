"""Enforce Cyrus's accepted 2-decimal Price World-Gate ruling (2026-11-28 / 2026-12-24).

Rules enforced:
  1. Hard facts are locked with 0 tolerance: exact byte sha256 match on locked raw
     bars.parquet (OHLCV), market_sessions.parquet, DIAGNOSTIC_REGISTRIES.json,
     answer packet (.diagnostic_answers.tar.zst), recipe fingerprint, alignment_gate
     == PASS, prefix_gate == PASS, and 0 missing/NOT_READY differences across all 22
     timeframes.
  2. Calculated binary predicate comparisons (x > ref across rising1, above_mean20,
     above_mean_plus_sd20) on cells where stored_code != replay_code are judged to at
     most 2 decimal places (Decimal quantize to 0.01 under both ROUND_HALF_EVEN and
     ROUND_HALF_UP; zero extra epsilon). A 1 <-> 2 flip passes iff both operands round
     to the exact same 2-decimal value.
  3. Scoring stays CLOSED until the Stage 4 full-universe YES/NO/NOT_READY answer
     matrix exists and non-price / $100M tradeability prerequisites are satisfied.
"""
from __future__ import annotations

import argparse
from decimal import Decimal, ROUND_HALF_EVEN, ROUND_HALF_UP
import gzip
import hashlib
import json
from pathlib import Path
from typing import Any, Dict, Iterable, List, Tuple

ROOT = Path(__file__).resolve().parents[1]
AGREED_SAMPLES: Tuple[str, ...] = ("AQMS", "BYRN", "AZIO")
TWO_DP = Decimal("0.01")

PINNED_SHA256: Dict[str, str] = {
    "official_measured": "a40b5279a017f5d08af7e32577e6663ac3d295067525ef3480dfaec6648b3734",
    "plan": "18e12eed42099647d598931868547c85f99731b14b6f6138fece0fd87a43043d",
    "evidence_index": "253d786d99a2c517cbe905f6aaa340634c697634bbeae6b904a09b0bfa7c3f34",
    "dispatch_selector": "7076bb0faf646b77e6a5694019455197324309cd3c5c9a8d8967853595dd8d24",
    "split_trace": "817bb1f9add5579d2897c81505c85205b4dcddfbe7014318a597f0ea22845dc5",
}


def sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def verify_sha256(path: Path, expected_sha256: str, label: str) -> bytes:
    raw = path.read_bytes()
    actual = sha256_bytes(raw)
    if actual != expected_sha256:
        raise ValueError(f"{label} sha256 mismatch: expected {expected_sha256}, got {actual}")
    return raw


def quantize_2dp(value: float) -> Tuple[Decimal, Decimal]:
    dec = Decimal(repr(float(value)))
    return (
        dec.quantize(TWO_DP, rounding=ROUND_HALF_EVEN),
        dec.quantize(TWO_DP, rounding=ROUND_HALF_UP),
    )


def calculated_cell_passes_2dp(
    stored_code: int,
    replay_code: int,
    left64: float,
    right64: float,
    peer_left64: float | None = None,
    peer_right64: float | None = None,
) -> Dict[str, Any]:
    if stored_code == 0 or replay_code == 0:
        return {"passes_2dp": False, "reason": "missing_or_not_ready_code_disagreement"}
    if stored_code not in (1, 2) or replay_code not in (1, 2):
        raise ValueError(f"invalid binary answer codes: {stored_code}, {replay_code}")

    l_even, l_up = quantize_2dp(left64)
    r_even, r_up = quantize_2dp(right64)
    boundary_consistent = (l_even == l_up) and (r_even == r_up)
    same_2dp = boundary_consistent and (l_even == r_even)

    peer_ok = True
    if peer_left64 is not None and peer_right64 is not None:
        pl_even, pl_up = quantize_2dp(peer_left64)
        pr_even, pr_up = quantize_2dp(peer_right64)
        peer_ok = (pl_even == pl_up == l_even) and (pr_even == pr_up == r_even)

    if stored_code == replay_code:
        passes = peer_ok
        reason = "exact_code_match" if passes else "cross_runner_2dp_drift"
    elif same_2dp and peer_ok:
        passes = True
        reason = "sub_2dp_tie_indistinguishable_at_2dp"
    elif not boundary_consistent:
        passes = False
        reason = "straddles_0.005_rounding_boundary"
    elif not peer_ok:
        passes = False
        reason = "cross_runner_2dp_drift"
    else:
        passes = False
        reason = "distinct_at_2dp_code_disagrees"

    return {
        "passes_2dp": passes,
        "reason": reason,
        "left_2dp": str(l_even),
        "right_2dp": str(r_even),
        "abs_diff_raw": abs(float(left64) - float(right64)),
        "abs_diff_2dp": str(abs(l_even - r_even)),
    }


def verify_hard_facts(
    stock_pit: Dict[str, Any],
    plan: Dict[str, Any],
    reference: Dict[str, Any],
    raw_bars_bytes: bytes | None = None,
    packet_bytes: bytes | None = None,
) -> Dict[str, Any]:
    checks = {
        "measurement_complete": stock_pit.get("measurement_complete") is True,
        "ticker_matches": stock_pit.get("ticker") == reference["ticker"],
        "query_rows_matches": stock_pit.get("query_rows") == reference["query_rows"],
        "raw_sha256_matches_plan": stock_pit.get("raw_sha256") == reference["raw_sha256"],
        "calendar_sha256_matches_plan": stock_pit.get("calendar_sha256") == plan["calendar_sha256"],
        "packet_sha256_matches_plan": stock_pit.get("packet_sha256") == reference["answer_container_sha256"],
        "registry_sha256_matches_plan": stock_pit.get("registry_sha256") == plan["registry"]["sha256"],
        "recipe_matches_plan": (
            stock_pit.get("recipe_fingerprint")
            == plan["frozen_build_request"]["corrected_recipe_fingerprint"]
        ),
        "alignment_gate_pass": stock_pit.get("alignment_gate") == "PASS"
        and sum(x["different_cells"] for x in stock_pit.get("alignment_checks", [])) == 0,
        "prefix_gate_pass": stock_pit.get("prefix_gate") == "PASS"
        and sum(x["different_cells"] for x in stock_pit.get("prefix_checks", [])) == 0,
        "zero_missing_differences": sum(
            x["missing_differences"] for x in stock_pit.get("packet_replay", [])
        )
        == 0,
    }
    if raw_bars_bytes is not None:
        checks["raw_bars_file_sha256_verified"] = sha256_bytes(raw_bars_bytes) == reference["raw_sha256"]
    if packet_bytes is not None:
        checks["packet_file_sha256_verified"] = (
            sha256_bytes(packet_bytes) == reference["answer_container_sha256"]
        )
    return {"hard_facts_pass": all(checks.values()), "checks": checks}


def _recompute_fragile_operands(
    bars_bytes: bytes,
    packet_bytes: bytes,
    calendar_bytes: bytes,
    registry: Dict[str, Any],
    timeframes: Iterable[str],
) -> Tuple[List[str], Dict[Tuple[str, int], Tuple[int, float, float, int]]]:
    import io
    import numpy as np
    import pandas as pd
    from ci.price_numeric_runtime_trace import decode_codes
    from ci.row0_part172_replay import members
    from world_bar_statistics import bar_statistics
    import world_timeframes as wt

    bars = pd.read_parquet(io.BytesIO(bars_bytes))
    cal_idx = pd.DatetimeIndex(pd.read_parquet(io.BytesIO(calendar_bytes)).date).as_unit("ns")
    query = cal_idx[(cal_idx >= pd.Timestamp("2020-01-01")) & cal_idx.isin(pd.DatetimeIndex(bars.date))]
    qdates = [d.strftime("%Y-%m-%d") for d in query]
    contents = members(packet_bytes)
    lookup: Dict[Tuple[str, int], Tuple[int, float, float, int]] = {}

    for tf in timeframes:
        native = wt.completed_candles(bars, tf, session_calendar=cal_idx)
        o, h, l, c, v = [native[col].to_numpy(dtype=float) for col in ("open", "high", "low", "close", "volume")]
        fmap = bar_statistics(o, h, l, c, v, tf)
        pos = (
            np.searchsorted(
                native.available_from.to_numpy(dtype="datetime64[ns]"),
                query.to_numpy(dtype="datetime64[ns]"),
                side="right",
            )
            - 1
        )
        for name in sorted(contents):
            if not name.endswith(".json") or not name.startswith(tf + "_"):
                continue
            meta = json.loads(contents[name])
            schema = registry[meta["registry_sha256"]]
            qids = [q["question_id"] for q in schema]
            matched = [q for q in qids if q.rsplit(":", 1)[0] in fmap]
            if not matched:
                continue
            _, _, codes = decode_codes(contents, name[:-5], registry)
            for qid in matched:
                field, rest = qid.rsplit(":", 1)
                facet = rest.split("__")[0]
                col = qids.index(qid)
                s = pd.Series(np.asarray(fmap[field], dtype=np.float64))
                if facet == "rising1":
                    ref = s.shift(1).to_numpy()
                elif facet == "above_mean20":
                    ref = s.rolling(20).mean().to_numpy()
                elif facet == "above_mean_plus_sd20":
                    ref = (s.rolling(20).mean() + s.rolling(20).std(ddof=0)).to_numpy()
                else:
                    continue
                arr = s.to_numpy()
                for row_i in range(len(query)):
                    idx = int(pos[row_i])
                    if idx >= 1 and np.isfinite(arr[idx]) and np.isfinite(ref[idx]):
                        lookup[(qid, row_i)] = (
                            idx,
                            float(arr[idx]),
                            float(ref[idx]),
                            int(codes[col, row_i]),
                        )
    return qdates, lookup


def evaluate_agreed_samples(artifact_dir: Path) -> Dict[str, Any]:
    measured = json.loads(
        verify_sha256(
            ROOT / "docs" / "PRICE_FULL_COHORT_PIT_MEASURED_V1.json",
            PINNED_SHA256["official_measured"],
            "official_measured",
        )
    )
    plan = json.loads(
        verify_sha256(
            artifact_dir / "PRICE_FULL_COHORT_PIT_PLAN_V1.json",
            PINNED_SHA256["plan"],
            "plan",
        )
    )
    verify_sha256(
        artifact_dir / "PRICE_FULL_COHORT_PIT_EVIDENCE_V1.json.gz",
        PINNED_SHA256["evidence_index"],
        "evidence_index",
    )
    with gzip.open(artifact_dir / "PRICE_FULL_COHORT_PIT_EVIDENCE_V1.json.gz", "rt") as gz:
        ev_index = {r["ticker"]: r for r in json.load(gz)["records"]}

    verify_sha256(
        artifact_dir
        / "price-full-cohort-pit-v1-46038599219-1-dispatch-selector__PRICE_PIT_DISPATCH_SELECTOR_V1.json",
        PINNED_SHA256["dispatch_selector"],
        "dispatch_selector",
    )
    split_trace = json.loads(
        verify_sha256(
            artifact_dir
            / "price-full-cohort-pit-v1-46047321217-1-split-trace__PRICE_PIT_SPLIT_TRACE_V1.json",
            PINNED_SHA256["split_trace"],
            "split_trace",
        )
    )

    refs = {r["ticker"]: r for r in plan["references"] if r["ticker"] in AGREED_SAMPLES}
    traces_by_tk = {t["ticker"]: t for t in split_trace["traces"]}
    cal_bytes = verify_sha256(
        artifact_dir / "market_sessions.parquet", plan["calendar_sha256"], "calendar"
    )
    reg_bytes = verify_sha256(
        artifact_dir / "registry.json", plan["registry"]["sha256"], "registry"
    )
    registry = json.loads(reg_bytes)

    per_ticker: Dict[str, Any] = {}
    for tk in AGREED_SAMPLES:
        ev_rec = ev_index[tk]
        verify_sha256(
            artifact_dir / f"official_{tk}.pit.json.gz", ev_rec["sha256"], f"{tk}_official_pit"
        )
        with gzip.open(artifact_dir / f"official_{tk}.pit.json.gz", "rt") as gz:
            stock_pit = json.load(gz)

        bars_bytes = verify_sha256(
            artifact_dir / f"{tk.encode().hex()}.bars.parquet", refs[tk]["raw_sha256"], f"{tk}_bars"
        )
        pkt_bytes = verify_sha256(
            artifact_dir / refs[tk]["asset"], refs[tk]["answer_container_sha256"], f"{tk}_packet"
        )

        hard = verify_hard_facts(stock_pit, plan, refs[tk], bars_bytes, pkt_bytes)
        tfs_needed = sorted(
            {d["timeframe"] for d in stock_pit["packet_replay"] if d["different_cells"] > 0}
            | {c["timeframe"] for c in traces_by_tk[tk]["cells"]}
        )
        qdates, local_lookup = _recompute_fragile_operands(
            bars_bytes, pkt_bytes, cal_bytes, registry, tfs_needed
        )
        trace_cell_map = {
            (c["question_id"], int(c["query_row"])): c for c in traces_by_tk[tk]["cells"]
        }

        target_cells: List[Tuple[str, int, int, int, str]] = []
        seen_pairs = set()
        for tf_block in stock_pit["packet_replay"]:
            if tf_block["different_cells"] == 0:
                continue
            for diff in tf_block["differences"]:
                qid = diff["question_id"]
                ex_map = {int(e["query_row"]): e for e in diff["examples"]}
                for r_i, ex in sorted(ex_map.items()):
                    target_cells.append(
                        (qid, r_i, int(ex["stored_code"]), int(ex["replay_code"]), "official_example")
                    )
                    seen_pairs.add((qid, r_i))
                if len(ex_map) < int(diff["different_cells"]):
                    ex_native_idxs = {local_lookup[(qid, r_i)][0] for r_i in ex_map}
                    sample_ex = next(iter(ex_map.values()))
                    for (q_k, r_k), (n_idx, _, _, st_code) in sorted(local_lookup.items()):
                        if q_k == qid and n_idx in ex_native_idxs and (qid, r_k) not in seen_pairs:
                            rep_code = 1 if st_code == 2 else 2
                            assert st_code == int(sample_ex["stored_code"])
                            target_cells.append(
                                (qid, r_k, st_code, rep_code, "official_multiday_candle_block")
                            )
                            seen_pairs.add((qid, r_k))

        official_diff_total = sum(x["different_cells"] for x in stock_pit["packet_replay"])
        if len(target_cells) != official_diff_total:
            raise ValueError(
                f"{tk}: enumerated {len(target_cells)} cells != official different_cells {official_diff_total}"
            )

        evaluated_cells = []
        for qid, row_i, st_c, rep_c, source_kind in sorted(target_cells, key=lambda x: (x[0], x[1])):
            n_idx, loc_l64, loc_r64, pkt_st = local_lookup[(qid, row_i)]
            if pkt_st != st_c:
                raise ValueError(f"{tk} {qid} row {row_i}: decoded stored {pkt_st} != {st_c}")
            tr = trace_cell_map.get((qid, row_i))
            if tr is not None:
                l64, r64 = float(tr["left64"]), float(tr["right64"])
                peer_l64, peer_r64 = loc_l64, loc_r64
            else:
                l64, r64 = loc_l64, loc_r64
                peer_l64, peer_r64 = None, None
            res = calculated_cell_passes_2dp(st_c, rep_c, l64, r64, peer_l64, peer_r64)
            evaluated_cells.append(
                {
                    "question_id": qid,
                    "query_row": row_i,
                    "query_date": qdates[row_i],
                    "native_index": n_idx,
                    "origin": "predeclared_split_trace" if tr is not None else source_kind,
                    "stored_code": st_c,
                    "official_replay_code": rep_c,
                    "left64": l64,
                    "right64": r64,
                    "local_left64": loc_l64,
                    "local_right64": loc_r64,
                    **res,
                }
            )

        all_cells_pass = all(c["passes_2dp"] for c in evaluated_cells)
        per_ticker[tk] = {
            "hard_facts_pass": hard["hard_facts_pass"],
            "hard_fact_checks": hard["checks"],
            "total_cells_compared": sum(x["cells"] for x in stock_pit["packet_replay"]),
            "official_different_cells": official_diff_total,
            "predeclared_split_trace_cells": len(traces_by_tk[tk]["cells"]),
            "evaluated_cells_count": len(evaluated_cells),
            "all_calculated_cells_pass_2dp": all_cells_pass,
            "sample_passes_2dp_ruling": bool(hard["hard_facts_pass"] and all_cells_pass),
            "cells": evaluated_cells,
        }

    samples_pass = all(per_ticker[tk]["sample_passes_2dp_ruling"] for tk in AGREED_SAMPLES)
    return {
        "format": "PRICE_WORLD_GATE_2DP_RULING_V1",
        "ruling_authority": "Cyrus Fung 2026-11-28 22:26 HKT ruling, confirmed 2026-12-24 09:36 HKT",
        "ruling_definition": "hard_facts_byte_identical_zero_tolerance_and_calculated_comparisons_at_most_2dp",
        "pinned_sha256": PINNED_SHA256,
        "cohort_names": measured["measured_names"],
        "cohort_query_rows": measured["measured_query_rows"],
        "cohort_alignment_gate": measured["alignment_gate"],
        "cohort_prefix_gate": measured["prefix_gate"],
        "samples_checked": list(AGREED_SAMPLES),
        "all_agreed_samples_pass_2dp_ruling": samples_pass,
        "price_packet_replay_2dp_world_gate": "PASS" if samples_pass else "FAIL",
        "remaining_stage1_gates_still_open": [
            "historical_tradeable_and_nominal_100M_eligibility_filter",
            "non_price_pit_feeds_and_ticker_cik_history",
            "discrete_pre_open_world_state_tagger",
        ],
        "answer_matrix_gate": "NOT_RUN",
        "scoring_gate": "CLOSED",
        "per_ticker": per_ticker,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--artifact-dir", type=Path, required=True)
    parser.add_argument("--output-json", type=Path)
    args = parser.parse_args()
    report = evaluate_agreed_samples(args.artifact_dir.resolve())
    text = json.dumps(report, indent=2, sort_keys=True)
    if args.output_json:
        args.output_json.write_text(text + "\n")
    print(text)


if __name__ == "__main__":
    main()
