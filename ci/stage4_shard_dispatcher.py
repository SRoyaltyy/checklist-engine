import sys
from pathlib import Path as _Path
_ROOT = str(_Path(__file__).resolve().parents[1])
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
"""Sharded Stage 4 Price-Only answer-matrix dispatcher for the 8,439-stock universe.

Partitions dictionary/PRICE_WORLD_JOIN_KEYS_V1.csv deterministically into shards,
verifies raw bars.parquet SHA-256 bindings when requested, computes Stage 1 PIT
buyability masks (ci.stage1_pit_eligibility), runs the unified 113,584-question
BINARY_MASTER evaluator & bitplane packer (ci.stage4_binary_master_runner), runs
time-travel leak checks, and emits STAGE4_SHARD_MANIFEST_V1.json.
"""
import argparse
import csv
from datetime import date
import hashlib
import json
from pathlib import Path
import time

import pyarrow.parquet as pq

from ci.stage1_pit_eligibility import classify_cohort_identities, evaluate_stock_day_eligibility
from ci.stage4_binary_master_runner import (
    bars_parquet_to_native_bars,
    evaluate_stock_sessions,
    load_committed_vix_feed,
    load_session_calendar,
    load_unified_catalog,
    verify_no_lookahead,
)

ROOT = Path(__file__).resolve().parents[1]
JOIN_KEYS_CSV = ROOT / "dictionary" / "PRICE_WORLD_JOIN_KEYS_V1.csv"


def select_shard_rows(join_keys_csv: Path = JOIN_KEYS_CSV, *, shard_index: int = 0, shard_count: int = 1, tickers: list[str] | None = None):
    if shard_count < 1 or not (0 <= shard_index < shard_count):
        raise ValueError(f"Invalid shard {shard_index}/{shard_count}")
    rows = list(csv.DictReader(Path(join_keys_csv).open("r", encoding="utf-8", newline="")))
    rows.sort(key=lambda r: r["price_ticker"])
    if tickers:
        wanted = set(tickers)
        selected = [r for r in rows if r["price_ticker"] in wanted]
        missing = sorted(wanted - {r["price_ticker"] for r in selected})
        if missing:
            raise ValueError(f"Requested tickers not in retained cohort: {missing}")
        return selected, len(rows)
    return rows[shard_index::shard_count], len(rows)



DEFAULT_PLAN_RELEASE = "compact-world-build-v1-41071592258-1-inputs"


def fetch_missing_bars_from_release(bars_dir: Path, tickers: list[str], *, plan_release: str = DEFAULT_PLAN_RELEASE) -> list[str]:
    """Fetch missing locked <hex>.bars.parquet shards from immutable GitHub Releases."""
    bars_dir = Path(bars_dir)
    bars_dir.mkdir(parents=True, exist_ok=True)
    missing = []
    for t in tickers:
        hex_p = bars_dir / f"{t.encode('utf-8').hex()}.bars.parquet"
        plain_p = bars_dir / f"{t}.bars.parquet"
        if not hex_p.exists() and not plain_p.exists():
            missing.append(t)
    if not missing:
        return []

    from ci.native_price_blocks import read_member
    from ci.release_assets import download_asset

    cache_root = bars_dir / "_release_cache"
    plan_file = download_asset(plan_release, "COMPACT_WORLD_BUILD_PLAN.json", cache_root / "plan")
    plan = json.loads(plan_file.read_bytes())
    wanted = set(missing)
    fetched = []

    for part in plan["parts"]:
        names = [t for t in part["tickers"] if t in wanted]
        if not names:
            continue
        src_dir = cache_root / hashlib.sha256(part["release"].encode("utf-8")).hexdigest()[:16]
        manifest = json.loads(download_asset(part["release"], part["part"] + ".json", src_dir).read_bytes())
        archive = download_asset(part["release"], part["part"] + ".tar", src_dir)
        actual_arch_sha = hashlib.sha256(archive.read_bytes()).hexdigest()
        if manifest.get("archive_sha256") != part["archive_sha256"] or actual_arch_sha != part["archive_sha256"]:
            raise ValueError(f"Release archive SHA-256 mismatch for {part['part']}")
        for ticker in names:
            member_name = f"{ticker.encode('utf-8').hex()}.bars.parquet"
            raw_bytes = read_member(archive, manifest, member_name)
            (bars_dir / member_name).write_bytes(raw_bytes)
            fetched.append(ticker)
        archive.unlink(missing_ok=True)

    still_missing = sorted(wanted - set(fetched))
    if still_missing:
        raise FileNotFoundError(f"Tickers missing from release plan {plan_release}: {still_missing}")
    return sorted(fetched)


def resolve_bars_parquet(bars_dir: Path, ticker: str) -> Path:
    hex_path = Path(bars_dir) / f"{ticker.encode('utf-8').hex()}.bars.parquet"
    if hex_path.exists():
        return hex_path
    plain_path = Path(bars_dir) / f"{ticker}.bars.parquet"
    if plain_path.exists():
        return plain_path
    raise FileNotFoundError(f"Missing bars.parquet for {ticker} in {bars_dir}")


def run_shard(
    bars_dir: Path,
    output_dir: Path,
    *,
    shard_index: int = 0,
    shard_count: int = 1,
    tickers: list[str] | None = None,
    date_stride: int = 1,
    max_dates_per_stock: int = 0,
    question_limit: int = 0,
    verify_raw_sha: bool = True,
    verify_leak_each_stock: bool = True,
    fetch_from_release: bool = False,
    plan_release: str = DEFAULT_PLAN_RELEASE,
    join_keys_csv: Path = JOIN_KEYS_CSV,
):
    t0 = time.time()
    if date_stride < 1:
        raise ValueError("date_stride must be >= 1")
    selected_rows, cohort_total = select_shard_rows(
        join_keys_csv, shard_index=shard_index, shard_count=shard_count, tickers=tickers
    )
    if fetch_from_release:
        fetch_missing_bars_from_release(bars_dir, [r['price_ticker'] for r in selected_rows], plan_release=plan_release)
    cohort_classes = classify_cohort_identities(join_keys_csv)["tickers"]
    slot_of, next_of, sess_sha = load_session_calendar()
    catalog, registry, reg_sha = load_unified_catalog(limit=question_limit)

    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    stock_receipts = []
    agg_totals = {"YES": 0, "NO": 0, "NOT_READY": 0}
    agg_reasons = {}
    total_leak_mismatches = 0

    for row in selected_rows:
        ticker = row["price_ticker"]
        p_path = resolve_bars_parquet(bars_dir, ticker)
        actual_sha = hashlib.sha256(p_path.read_bytes()).hexdigest()
        expected_sha = (row.get("raw_sha256") or "").strip()
        if verify_raw_sha and expected_sha and actual_sha != expected_sha:
            raise ValueError(f"Raw bars.parquet SHA-256 mismatch for {ticker}: {actual_sha} != {expected_sha}")

        parsed_ticker, bars_by_slot, usable_dates, _ = bars_parquet_to_native_bars(p_path, slot_of, next_of)
        if parsed_ticker != ticker:
            raise ValueError(f"Ticker mismatch inside {p_path}: {parsed_ticker} != {ticker}")

        chosen_dates = usable_dates[::date_stride]
        if max_dates_per_stock and max_dates_per_stock > 0:
            chosen_dates = chosen_dates[-max_dates_per_stock:]
        if not chosen_dates:
            continue

        # Stage 1 PIT liquidity / ETF / $100M mask
        raw_daily = [
            {
                "date": r["date"].date() if hasattr(r["date"], "date") else date.fromisoformat(str(r["date"])[:10]),
                "close": r["close"],
                "volume": r["volume"],
            }
            for r in pq.read_table(p_path, columns=["date", "close", "volume"]).to_pylist()
        ]
        is_etf = cohort_classes.get(ticker, {}).get("is_etf_or_product_alias", False)
        elig = evaluate_stock_day_eligibility(
            ticker, raw_daily, chosen_dates, is_etf_or_product_alias=is_etf
        )

        # Stage 4 evaluation + bitplane encoding
        feeds = load_committed_vix_feed(chosen_dates, catalog)
        input_sha = hashlib.sha256(f"{sess_sha}:{actual_sha}".encode("utf-8")).hexdigest()
        res = evaluate_stock_sessions(
            ticker,
            bars_by_slot,
            chosen_dates,
            slot_of,
            catalog,
            registry,
            input_manifest_sha256=input_sha,
            eligibility_mask_sha256=elig["eligibility_mask_sha256"],
            non_price_feeds=feeds,
        )

        leak_status = "SKIPPED"
        if verify_leak_each_stock:
            leak = verify_no_lookahead(bars_by_slot, chosen_dates[-1], slot_of, catalog)
            total_leak_mismatches += leak["leak_mismatches"]
            leak_status = leak["status"]
            if leak_status != "PASS":
                raise RuntimeError(f"Lookahead leak detected on {ticker}: {leak}")

        hex_stem = ticker.encode("utf-8").hex()
        zst_name = f"{hex_stem}.answers.zst"
        meta_name = f"{hex_stem}.meta.json"
        (output_dir / zst_name).write_bytes(res["compressed_bytes"])
        stock_meta = {
            "ticker": ticker,
            "raw_bars_sha256": actual_sha,
            "setup_dates": res["setup_dates"],
            "eligibility_mask_sha256": elig["eligibility_mask_sha256"],
            "eligibility_rows": elig["rows"],
            "bitplane_meta": res["bitplane_meta"],
            "totals": res["totals"],
            "not_ready_reasons": res["not_ready_reasons"],
            "leak_check_status": leak_status,
        }
        (output_dir / meta_name).write_text(json.dumps(stock_meta, sort_keys=True) + "\n", encoding="utf-8")

        for k in ("YES", "NO", "NOT_READY"):
            agg_totals[k] += res["totals"][k]
        for rk, rv in res["not_ready_reasons"].items():
            agg_reasons[rk] = agg_reasons.get(rk, 0) + rv

        stock_receipts.append({
            "ticker": ticker,
            "answers_asset": zst_name,
            "meta_asset": meta_name,
            "compressed_sha256": res["bitplane_meta"]["compressed_sha256"],
            "compressed_bytes": res["bitplane_meta"]["compressed_bytes"],
            "rows": len(chosen_dates),
            "leak_check_status": leak_status,
        })

    cohort_complete = (
        len(stock_receipts) == cohort_total
        and date_stride == 1
        and max_dates_per_stock == 0
        and question_limit == 0
        and total_leak_mismatches == 0
    )
    manifest = {
        "format": "STAGE4_SHARD_MANIFEST_V1",
        "shard_index": shard_index,
        "shard_count": shard_count,
        "stocks_processed": len(stock_receipts),
        "cohort_expected_total": cohort_total,
        "cohort_complete": cohort_complete,
        "questions_per_row": len(catalog),
        "registry_sha256": reg_sha,
        "aggregate_totals": agg_totals,
        "aggregate_not_ready_reasons": dict(sorted(agg_reasons.items(), key=lambda kv: (-kv[1], kv[0]))),
        "total_leak_mismatches": total_leak_mismatches,
        "stocks": stock_receipts,
        "elapsed_seconds": round(time.time() - t0, 3),
        "scoring_gate": "CLOSED",
    }
    (output_dir / "STAGE4_SHARD_MANIFEST_V1.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--bars-dir", type=Path, required=True)
    p.add_argument("--output-dir", type=Path, required=True)
    p.add_argument("--shard-index", type=int, default=0)
    p.add_argument("--shard-count", type=int, default=1)
    p.add_argument("--tickers", nargs="*", default=None)
    p.add_argument("--date-stride", type=int, default=1)
    p.add_argument("--max-dates-per-stock", type=int, default=0)
    p.add_argument("--question-limit", type=int, default=0)
    p.add_argument("--no-verify-raw-sha", action="store_true")
    p.add_argument("--skip-leak-check", action="store_true")
    p.add_argument("--fetch-from-release", action="store_true")
    p.add_argument("--plan-release", type=str, default=DEFAULT_PLAN_RELEASE)
    args = p.parse_args()

    manifest = run_shard(
        args.bars_dir,
        args.output_dir,
        shard_index=args.shard_index,
        shard_count=args.shard_count,
        tickers=args.tickers,
        date_stride=args.date_stride,
        max_dates_per_stock=args.max_dates_per_stock,
        question_limit=args.question_limit,
        verify_raw_sha=not args.no_verify_raw_sha,
        verify_leak_each_stock=not args.skip_leak_check,
        fetch_from_release=args.fetch_from_release,
        plan_release=args.plan_release,
    )
    print(json.dumps({k: v for k, v in manifest.items() if k != "stocks"}, indent=2))


if __name__ == "__main__":
    main()
