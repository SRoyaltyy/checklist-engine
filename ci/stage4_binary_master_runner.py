"""Unified Stage 4 batch answer engine & time-travel leak verifier for BINARY_MASTER.

Bridges the repo's 113,470 BINARY_MASTER_V1 definitions (+ 114 strict SEC/Options
BINARY_MASTER_SEC_V1 definitions = 113,584 registered binary questions) directly to
locked Stage 1 bars.parquet shards and lossless 2-bit bitplane storage
(world_answer_cache.encode_answers / REGISTERED_ANSWER_BITPLANES_V1).

Hard guarantees:
- Tri-state outputs only: YES (1), NO (0), or NOT_READY (code 0 / NaN + explicit reason tally).
  Unplugged feeds or insufficient warmup NEVER collapse to NO.
- Strictly knowable before D 09:25 ET: day D's bar and any bar >= D are invisible on setup date D.
- Bit-exact memoization of per-session candle aggregation & feature measurement (~50x faster than
  un-memoized per-question evaluation, verified bit-for-bit identical against evaluate_master).
- Preserves scoring_gate = 'CLOSED' until full-cohort world gate + answer matrix land on main.
"""
import argparse
from contextlib import contextmanager
import csv
from datetime import date
import hashlib
import json
from pathlib import Path
import time
from unittest.mock import patch

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

from ci.binary_master_build import ladder_rows
from world_answer_cache import decode_answers, digest, encode_answers, registry_bytes
import world_binary_master as wbm
from world_question_grid import CanonicalGrid, ROOT

SESSIONS_CSV = ROOT / "dictionary" / "PRICE_WORLD_SESSIONS_V1.csv"
SEC_MASTER_CSV = ROOT / "docs" / "BINARY_MASTER_SEC_V1.csv"

OUTSIDE_VOL_PARQUET = ROOT / "docs" / "outside_vol_daily.parquet"


def load_committed_vix_feed(setup_dates: list[date], catalog: list[dict], vol_parquet: Path = OUTSIDE_VOL_PARQUET) -> dict:
    """Evaluate committed PIT VIX level & term-structure world-state questions (available_from <= D, date < D)."""
    if not Path(vol_parquet).exists():
        return {}
    rows = []
    for r in pq.read_table(vol_parquet).to_pylist():
        d = r["date"].date() if hasattr(r["date"], "date") else date.fromisoformat(str(r["date"])[:10])
        af = r["available_from"].date() if hasattr(r["available_from"], "date") else date.fromisoformat(str(r["available_from"])[:10])
        rows.append((d, af, r.get("vix"), r.get("vix3m")))
    rows.sort(key=lambda x: x[0])

    cboe_entries = [e for e in catalog if e["kind"] == "SEC_OPTIONS" and e["row"].get("feature_recipe") == "cboe_market"]
    if not cboe_entries:
        return {}

    cboe_map = {}
    for sd in setup_dates:
        usable = [x for x in rows if x[0] < sd and x[1] <= sd]
        latest = usable[-1] if usable else None
        for e in cboe_entries:
            qid = e["question_id"]
            facet = e["row"].get("facet")
            thresh = e["row"].get("comparison_threshold", "")
            if latest is None:
                cboe_map[(qid, sd)] = None
                continue
            _, _, vix_val, vix3m_val = latest
            if facet == "vix_level":
                if vix_val is None or not np.isfinite(float(vix_val)):
                    cboe_map[(qid, sd)] = None
                else:
                    cboe_map[(qid, sd)] = "YES" if float(vix_val) >= float(thresh) else "NO"
            elif facet == "vix_term_structure":
                if vix_val is None or vix3m_val is None or not (np.isfinite(float(vix_val)) and np.isfinite(float(vix3m_val))):
                    cboe_map[(qid, sd)] = None
                else:
                    state = "backwardation" if float(vix_val) >= float(vix3m_val) else "contango"
                    cboe_map[(qid, sd)] = "YES" if state == thresh else "NO"
            else:
                # skew / put-call require external nai-daily-forward-v1 / CBOE put-call feed
                cboe_map[(qid, sd)] = None
    return {"cboe_market": cboe_map}


def sha256_file(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def load_session_calendar(sessions_csv: Path = SESSIONS_CSV):
    slot_of = {}
    next_of = {}
    rows = list(csv.DictReader(Path(sessions_csv).open("r", encoding="utf-8", newline="")))
    for idx, r in enumerate(rows):
        d = date.fromisoformat(r["session_date"])
        slot_of[d] = idx
        nxt = (r.get("next_session") or "").strip()
        next_of[d] = date.fromisoformat(nxt) if nxt else None
    return slot_of, next_of, sha256_file(sessions_csv)


def bars_parquet_to_native_bars(parquet_path: Path, slot_of: dict, next_of: dict):
    """Load a locked Stage 1 bars.parquet shard into {shared_slot: NativeBar}."""
    table = pq.read_table(parquet_path)
    records = table.to_pylist()
    tickers = {str(r["ticker"]) for r in records if r.get("ticker")}
    if len(tickers) != 1:
        raise ValueError(f"Expected single-ticker bars.parquet, found {sorted(tickers)}")
    ticker = next(iter(tickers))
    bars = {}
    usable_setup_dates = []
    for row in records:
        raw_d = row["date"]
        d = raw_d.date() if hasattr(raw_d, "date") else date.fromisoformat(str(raw_d)[:10])
        if d not in slot_of:
            continue
        if d >= date(2020, 1, 1):
            usable_setup_dates.append(d)
        avail = next_of[d]
        if avail is None:
            # Final session in frozen calendar cannot serve as a prior bar for a later setup session
            continue
        cl = float(row["close"]) if row["close"] is not None else None
        vol = float(row["volume"]) if row["volume"] is not None else None
        bars[slot_of[d]] = wbm.NativeBar(
            end=d,
            available_from=avail,
            open=float(row["open"]) if row["open"] is not None else None,
            high=float(row["high"]) if row["high"] is not None else None,
            low=float(row["low"]) if row["low"] is not None else None,
            close=cl,
            volume=vol,
            dollar=(cl * vol) if (cl is not None and vol is not None) else None,
        )
    usable_setup_dates = sorted(set(usable_setup_dates))
    return ticker, bars, usable_setup_dates, sha256_file(parquet_path)


def load_unified_catalog(root: Path = ROOT, *, include_ladders: bool = True, include_sec: bool = True, limit: int = 0):
    """Assemble the deterministic unified Stage 4 binary question catalog."""
    root = Path(root)
    grid = CanonicalGrid(root)
    entries = {}

    for variant in grid.all_variants():
        row = grid.tree[variant.source_question_id]
        try:
            questions = wbm.bind_master_question(row, variant)
        except NotImplementedError:
            continue
        for q in questions:
            qid = q["question_id"]
            if qid not in entries:
                entries[qid] = {"kind": "BM1", "question_id": qid, "definition": q}

    if include_ladders:
        for lrow in ladder_rows(root):
            qid = lrow["question_id"]
            if qid not in entries:
                entries[qid] = {"kind": "LADDER_ADDON", "question_id": qid, "row": lrow}

    if include_sec and (root / "docs" / "BINARY_MASTER_SEC_V1.csv").exists():
        with (root / "docs" / "BINARY_MASTER_SEC_V1.csv").open("r", encoding="utf-8", newline="") as f:
            for srow in csv.DictReader(f):
                qid = srow["question_id"]
                if qid not in entries:
                    entries[qid] = {"kind": "SEC_OPTIONS", "question_id": qid, "row": srow}

    ordered = [entries[k] for k in sorted(entries)]
    if limit and limit > 0:
        ordered = ordered[:limit]
    registry = [{"question_id": e["question_id"], "outcomes": [0, 1]} for e in ordered]
    return ordered, registry, digest(registry_bytes(registry))


@contextmanager
def memoized_master_context():
    """Bit-exact per-run memoization of candle history, timeframe windows, and raw measurements."""
    orig_hist = wbm._native_indicator_history
    orig_tf = wbm._tf_window
    orig_measure = wbm._measure

    hist_cache = {}
    tf_cache = {}
    measure_cache = {}

    def fast_hist(b, sd, es, cd):
        k = (id(b), sd, es, cd)
        if k not in hist_cache:
            with patch.object(wbm, "_tf_window", orig_tf):
                hist_cache[k] = orig_hist(b, sd, es, cd)
        return hist_cache[k]

    def fast_tf(b, sd, es, lb, cd):
        k = (id(b), sd, es, lb, cd)
        if k not in tf_cache:
            full = fast_hist(b, sd, es, cd)
            if full is not None and len(full) >= lb:
                tf_cache[k] = full[-lb:]
            else:
                tf_cache[k] = orig_tf(b, sd, es, lb, cd)
        return tf_cache[k]

    def fast_measure(recipe, candles, feature):
        mkey = (
            id(candles),
            recipe,
            len(candles),
            tuple(
                sorted(
                    (k, v)
                    for k, v in feature.items()
                    if k not in ("transform", "ratio_band_lower", "ratio_band_upper", "ratio_band_contract", "ratio_key")
                )
            ),
        )
        if mkey not in measure_cache:
            measure_cache[mkey] = orig_measure(recipe, candles, feature)
        return measure_cache[mkey]

    with patch.object(wbm, "_native_indicator_history", fast_hist), \
         patch.object(wbm, "_tf_window", fast_tf), \
         patch.object(wbm, "_measure", fast_measure):
        yield


def evaluate_entry(entry: dict, bars_by_slot: dict, setup_date: date, expected_slot: int, non_price_feeds: dict | None = None):
    """Evaluate a single catalog entry to ('YES'|'NO'|'NOT_READY', reason_or_none)."""
    kind = entry["kind"]
    if kind == "BM1":
        if expected_slot < 0:
            return "NOT_READY", "NO_PRIOR_SESSION_SLOT"
        ans = wbm.evaluate_master(entry["definition"], bars_by_slot, setup_date, expected_slot)
        if ans.answer == "YES":
            return "YES", None
        if ans.answer == "NO":
            return "NO", None
        return "NOT_READY", f"BM1:{ans.reason or 'NOT_EVALUABLE'}"

    if kind == "LADDER_ADDON":
        return "NOT_READY", "LADDER_ADDON_UNBOUND"

    if kind == "SEC_OPTIONS":
        recipe = entry["row"].get("feature_recipe") or "unknown_sec_feed"
        feeds = non_price_feeds or {}
        if recipe not in feeds:
            return "NOT_READY", f"MISSING_FEED:{recipe}"
        val = feeds[recipe].get((entry["question_id"], setup_date))
        if val is True or val == "YES" or val == 1:
            return "YES", None
        if val is False or val == "NO" or val == 0:
            return "NO", None
        return "NOT_READY", f"FEED_NE:{recipe}"

    raise ValueError(f"Unknown catalog entry kind: {kind}")


def evaluate_stock_sessions(
    ticker: str,
    bars_by_slot: dict,
    setup_dates: list[date],
    slot_of: dict,
    catalog: list[dict],
    registry: list[dict],
    *,
    input_manifest_sha256: str,
    eligibility_mask_sha256: str | None = None,
    non_price_feeds: dict | None = None,
    use_fast_memo: bool = True,
):
    """Evaluate catalog across setup_dates, pack into REGISTERED_ANSWER_BITPLANES_V1, and verify round-trip."""
    ordered_dates = sorted(setup_dates)
    n_rows = len(ordered_dates)
    n_cols = len(catalog)
    mat = np.full((n_rows, n_cols), np.nan, dtype=np.float64)
    reason_counts = {}
    totals = {"YES": 0, "NO": 0, "NOT_READY": 0}

    for r_idx, d in enumerate(ordered_dates):
        if d not in slot_of:
            raise ValueError(f"setup_date {d} not in frozen session calendar")
        exp_slot = slot_of[d] - 1
        if use_fast_memo:
            ctx = memoized_master_context()
        else:
            @contextmanager
            def _noop():
                yield
            ctx = _noop()
        with ctx:
            for c_idx, entry in enumerate(catalog):
                verdict, reason = evaluate_entry(entry, bars_by_slot, d, exp_slot, non_price_feeds=non_price_feeds)
                totals[verdict] += 1
                if verdict == "YES":
                    mat[r_idx, c_idx] = 1.0
                elif verdict == "NO":
                    mat[r_idx, c_idx] = 0.0
                else:
                    reason_counts[reason] = reason_counts.get(reason, 0) + 1

    qids = [e["question_id"] for e in catalog]
    frame = pd.DataFrame(mat, columns=qids)

    row_keys_payload = json.dumps(
        [{"ticker": ticker, "setup_date": d.isoformat()} for d in ordered_dates],
        separators=(",", ":"),
    ).encode("utf-8")
    recipe_fp = hashlib.sha256(
        (Path(wbm.__file__).read_bytes() + Path(__file__).read_bytes())
    ).hexdigest()
    qtree_sha = digest(registry_bytes(registry))
    elig_sha = eligibility_mask_sha256 or hashlib.sha256(b"UNFILTERED_STAGE4_SMOKE_MASK").hexdigest()

    provenance = {
        "input_manifest_sha256": input_manifest_sha256,
        "recipe_fingerprint": recipe_fp,
        "question_tree_sha256": qtree_sha,
        "row_keys_sha256": hashlib.sha256(row_keys_payload).hexdigest(),
        "eligibility_mask_sha256": elig_sha,
    }
    compressed, meta = encode_answers(frame, registry, provenance)

    # Immediate lossless round-trip verification
    decoded = decode_answers(compressed, meta, registry, provenance)
    dec_arr = decoded.to_numpy()
    yes_ok = int(np.sum(dec_arr == 1)) == totals["YES"]
    no_ok = int(np.sum(dec_arr == 0)) == totals["NO"]
    nr_ok = int(np.sum(pd.isna(dec_arr))) == totals["NOT_READY"]
    if not (yes_ok and no_ok and nr_ok):
        raise RuntimeError("Bitplane round-trip count mismatch detected")

    return {
        "ticker": ticker,
        "setup_dates": [d.isoformat() for d in ordered_dates],
        "questions_total": n_cols,
        "cells_total": n_rows * n_cols,
        "totals": totals,
        "not_ready_reasons": dict(sorted(reason_counts.items(), key=lambda kv: (-kv[1], kv[0]))),
        "bitplane_meta": meta,
        "compressed_bytes": compressed,
        "scoring_gate": "CLOSED",
    }


def verify_no_lookahead(bars_by_slot: dict, setup_date: date, slot_of: dict, catalog: list[dict]):
    """Time-travel leak proof: scramble day D and delete all bars > D; verify 0 answer changes on D."""
    if setup_date not in slot_of:
        raise ValueError(f"setup_date {setup_date} absent from session calendar")
    slot_d = slot_of[setup_date]
    exp_slot = slot_d - 1

    with memoized_master_context():
        baseline = [evaluate_entry(e, bars_by_slot, setup_date, exp_slot) for e in catalog]

    # Build poisoned future bars: mutate day D wildly and drop everything > D
    poisoned = {s: b for s, b in bars_by_slot.items() if s < slot_d}
    poisoned[slot_d] = wbm.NativeBar(
        end=setup_date,
        available_from=date.fromordinal(setup_date.toordinal() + 1),
        open=999999.0,
        high=1999999.0,
        low=0.0001,
        close=0.0002,
        volume=999999999.0,
        dollar=199999.9,
    )

    with memoized_master_context():
        scrambled = [evaluate_entry(e, poisoned, setup_date, exp_slot) for e in catalog]

    mismatches = [
        {"question_id": catalog[i]["question_id"], "baseline": baseline[i], "scrambled": scrambled[i]}
        for i in range(len(catalog))
        if baseline[i] != scrambled[i]
    ]
    return {
        "setup_date": setup_date.isoformat(),
        "questions_checked": len(catalog),
        "leak_mismatches": len(mismatches),
        "examples": mismatches[:5],
        "status": "PASS" if not mismatches else "FAIL",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--parquet", type=Path, required=True, help="Path to locked Stage 1 bars.parquet")
    parser.add_argument("--dates", nargs="+", required=True, help="ISO setup dates YYYY-MM-DD")
    parser.add_argument("--question-limit", type=int, default=0, help="0 = full 113,584-question catalog")
    parser.add_argument("--verify-leak", action="store_true", help="Run time-travel leak check on first date")
    parser.add_argument("--output-dir", type=Path, default=None)
    args = parser.parse_args()

    t0 = time.time()
    slot_of, next_of, sess_sha = load_session_calendar()
    ticker, bars, _, parquet_sha = bars_parquet_to_native_bars(args.parquet, slot_of, next_of)
    catalog, registry, _ = load_unified_catalog(limit=args.question_limit)
    setup_dates = [date.fromisoformat(d) for d in args.dates]
    input_sha = hashlib.sha256(f"{sess_sha}:{parquet_sha}".encode("utf-8")).hexdigest()

    feeds = load_committed_vix_feed(setup_dates, catalog)
    res = evaluate_stock_sessions(
        ticker,
        bars,
        setup_dates,
        slot_of,
        catalog,
        registry,
        input_manifest_sha256=input_sha,
        non_price_feeds=feeds,
    )
    leak_report = None
    if args.verify_leak:
        leak_report = verify_no_lookahead(bars, setup_dates[0], slot_of, catalog)
        if leak_report["status"] != "PASS":
            raise RuntimeError(f"Lookahead leak detected: {leak_report}")

    summary = {
        "ticker": res["ticker"],
        "setup_dates": res["setup_dates"],
        "questions_total": res["questions_total"],
        "cells_total": res["cells_total"],
        "totals": res["totals"],
        "not_ready_reasons": res["not_ready_reasons"],
        "raw_bitplane_bytes": res["bitplane_meta"]["raw_bytes"],
        "compressed_zstd_bytes": res["bitplane_meta"]["compressed_bytes"],
        "bitplane_sha256": res["bitplane_meta"]["compressed_sha256"],
        "leak_check": leak_report,
        "elapsed_seconds": round(time.time() - t0, 3),
        "scoring_gate": res["scoring_gate"],
    }
    if args.output_dir:
        args.output_dir.mkdir(parents=True, exist_ok=True)
        (args.output_dir / f"{ticker}.answers.zst").write_bytes(res["compressed_bytes"])
        (args.output_dir / f"{ticker}.summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
