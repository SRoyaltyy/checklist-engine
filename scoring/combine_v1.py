import sys
from pathlib import Path as _Path
_ROOT = str(_Path(__file__).resolve().parents[1])
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
"""Stage 5 Paper-Only Probability Miner & Append-Only Sealed Ledger (Price-Only Pipeline Ready).

Implements Cyrus's Strategic Goal & 10 Nov 'combine everything' ruling:
- Morning World State (< D from committed outside_vol_daily.parquet) + combinations of YES/NO
  Stage 4 bitplane answers.
- Keeps a rule ONLY when expected gain after fees is positive:
      expected_gain_net = (win_rate * avg_win_net) - ((1 - win_rate) * avg_loss_net) > 0
  and win_rate clears the minimum win-rate floor (default 40%; also evaluates 35%, 45%, 50%).
- Leaves all OPEN owner decisions parameterized (year split, round-trip fee+slippage bps,
  min_similar_trades, hold_sessions) — never hardcoding invented owner rulings.
- Strictly enforces scoring_gate: COUNTED_PAPER_RUN fails closed unless both
  docs/PRICE_WORLD_GATE_2DP_RULING_V1.json == PASS and a full-cohort Stage 4 manifest
  (cohort_complete == True, total_leak_mismatches == 0) are supplied with owner_rulings_locked=True.
  UNCOUNTED_PRICE_PIPELINE_SMOKE exercises the exact Stage 5 engine end-to-end on real shards while
  stamping every output counted_score=False.
- Append-only SHA-256-chained sealed paper ledger: refuses to overwrite any existing strategy_name.
"""
from dataclasses import asdict, dataclass
from datetime import date
import hashlib
import json
import math
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

from ci.stage4_binary_master_runner import load_unified_catalog
from world_answer_cache import decode_answers

ROOT = Path(__file__).resolve().parents[1]
WORLD_GATE_2DP_JSON = ROOT / "docs" / "PRICE_WORLD_GATE_2DP_RULING_V1.json"
OUTSIDE_VOL_PARQUET = ROOT / "docs" / "outside_vol_daily.parquet"
WIN_RATE_FLOORS = (0.35, 0.40, 0.45, 0.50)


@dataclass(frozen=True)
class MinerConfig:
    """Parameterized Stage 5 settings (OPEN owner decisions stay explicit parameters)."""
    train_years: tuple[int, ...] = (2020, 2021, 2022)
    val_years: tuple[int, ...] = (2023, 2024)
    blind_years: tuple[int, ...] = (2025, 2026)
    round_trip_cost_bps: float = 30.0
    min_similar_trades: int = 20
    default_win_rate_floor: float = 0.40
    hold_sessions: int = 5
    max_pair_candidates: int = 40
    owner_rulings_locked: bool = False


def enforce_stage5_gate(
    run_mode: str,
    stage4_manifest: dict,
    config: MinerConfig,
    world_gate_json: Path = WORLD_GATE_2DP_JSON,
):
    if run_mode not in ("COUNTED_PAPER_RUN", "UNCOUNTED_PRICE_PIPELINE_SMOKE"):
        raise ValueError(f"Unsupported run_mode: {run_mode}")
    if run_mode == "UNCOUNTED_PRICE_PIPELINE_SMOKE":
        return {"counted_score": False, "gate_mode": "UNCOUNTED_PRICE_PIPELINE_SMOKE"}

    if not Path(world_gate_json).exists():
        raise PermissionError("SCORING_GATE_CLOSED: missing docs/PRICE_WORLD_GATE_2DP_RULING_V1.json on main")
    wg = json.loads(Path(world_gate_json).read_bytes())
    if wg.get("verdict", {}).get("price_packet_replay_2dp_world_gate") != "PASS":
        raise PermissionError("SCORING_GATE_CLOSED: Stage 1 Price World Gate is not PASS")
    if not stage4_manifest.get("cohort_complete") or stage4_manifest.get("total_leak_mismatches", 1) != 0:
        raise PermissionError("SCORING_GATE_CLOSED: Stage 4 full-universe leak-free answer matrix is incomplete")
    if not config.owner_rulings_locked:
        raise PermissionError("SCORING_GATE_CLOSED: OPEN Cyrus rulings (year split, fee, similar trades) not yet locked")
    return {"counted_score": True, "gate_mode": "COUNTED_PAPER_RUN"}


def assign_morning_world_state(setup_dates: list[date], vol_parquet: Path = OUTSIDE_VOL_PARQUET) -> dict[date, str]:
    """Assign pre-open morning market weather strictly from available_from <= D (date < D)."""
    if not Path(vol_parquet).exists():
        return {d: "WORLD_UNKNOWN" for d in setup_dates}
    rows = []
    for r in pq.read_table(vol_parquet).to_pylist():
        d = r["date"].date() if hasattr(r["date"], "date") else date.fromisoformat(str(r["date"])[:10])
        af = r["available_from"].date() if hasattr(r["available_from"], "date") else date.fromisoformat(str(r["available_from"])[:10])
        rows.append((d, af, r.get("vix"), r.get("vix3m")))
    rows.sort(key=lambda x: x[0])

    out = {}
    for sd in setup_dates:
        usable = [x for x in rows if x[0] < sd and x[1] <= sd]
        if not usable:
            out[sd] = "WORLD_UNKNOWN"
            continue
        _, _, vix, vix3m = usable[-1]
        if vix is None or vix3m is None or not (math.isfinite(float(vix)) and math.isfinite(float(vix3m))):
            out[sd] = "WORLD_UNKNOWN"
            continue
        v = float(vix)
        term = "BACKWARDATION" if v >= float(vix3m) else "CONTANGO"
        band = "LOWVOL" if v < 18.0 else ("MIDVOL" if v < 25.0 else "HIGHVOL")
        out[sd] = f"{band}_{term}"
    return out


def compute_forward_paper_returns(bars_parquet: Path, setup_dates: list[date], hold_sessions: int, cost_bps: float) -> np.ndarray:
    """Compute paper-only open(D) -> close(D + hold_sessions - 1) net return after round-trip cost."""
    if hold_sessions < 1:
        raise ValueError("hold_sessions must be >= 1")
    cost_frac = cost_bps / 10_000.0
    rows = pq.read_table(bars_parquet, columns=["date", "open", "close"]).to_pylist()
    ordered = []
    for r in rows:
        d = r["date"].date() if hasattr(r["date"], "date") else date.fromisoformat(str(r["date"])[:10])
        ordered.append((d, r["open"], r["close"]))
    ordered.sort(key=lambda x: x[0])
    idx_of = {d: i for i, (d, _, _) in enumerate(ordered)}

    rets = np.full(len(setup_dates), np.nan, dtype=np.float64)
    for j, sd in enumerate(setup_dates):
        i = idx_of.get(sd)
        if i is None or (i + hold_sessions - 1) >= len(ordered):
            continue
        entry_open = ordered[i][1]
        exit_close = ordered[i + hold_sessions - 1][2]
        if entry_open is None or exit_close is None or float(entry_open) <= 0.0 or float(exit_close) <= 0.0:
            continue
        gross = (float(exit_close) / float(entry_open)) - 1.0
        rets[j] = gross - cost_frac
    return rets


def expected_gain_metrics(net_returns: np.ndarray) -> dict:
    """Compute exact (WR * avg_win) - (LR * avg_loss) after fees and floor checks."""
    clean = net_returns[np.isfinite(net_returns)]
    n = int(len(clean))
    if n == 0:
        return {
            "trades": 0,
            "win_rate": 0.0,
            "avg_win_net": 0.0,
            "avg_loss_net": 0.0,
            "expected_gain_net": 0.0,
            "floors_passed": {},
        }
    wins = clean[clean > 0.0]
    losses = clean[clean <= 0.0]
    wr = float(len(wins)) / n
    lr = 1.0 - wr
    avg_win = float(np.mean(wins)) if len(wins) else 0.0
    avg_loss = float(np.mean(-losses)) if len(losses) else 0.0
    ev = (wr * avg_win) - (lr * avg_loss)
    return {
        "trades": n,
        "win_rate": round(wr, 6),
        "avg_win_net": round(avg_win, 6),
        "avg_loss_net": round(avg_loss, 6),
        "expected_gain_net": round(ev, 6),
        "floors_passed": {f"{int(f * 100)}pct": bool(ev > 0.0 and wr >= f) for f in WIN_RATE_FLOORS},
    }


def mine_stage4_shard(
    shard_dir: Path,
    bars_dir: Path,
    config: MinerConfig,
    *,
    run_mode: str = "COUNTED_PAPER_RUN",
    question_limit: int = 0,
    world_gate_json: Path = WORLD_GATE_2DP_JSON,
):
    """Decode Stage 4 bitplanes, tag World State, mine single & 2-rule combinations, and score."""
    shard_dir = Path(shard_dir)
    manifest = json.loads((shard_dir / "STAGE4_SHARD_MANIFEST_V1.json").read_bytes())
    gate_info = enforce_stage5_gate(run_mode, manifest, config, world_gate_json=world_gate_json)

    q_lim = question_limit or manifest["questions_per_row"]
    catalog, registry, _ = load_unified_catalog(limit=q_lim)
    qids = [e["question_id"] for e in catalog]

    yes_blocks = []
    ret_blocks = []
    year_blocks = []
    ws_blocks = []

    for srec in manifest["stocks"]:
        ticker = srec["ticker"]
        meta = json.loads((shard_dir / srec["meta_asset"]).read_bytes())
        compressed = (shard_dir / srec["answers_asset"]).read_bytes()
        bm = meta["bitplane_meta"]
        decoded = decode_answers(compressed, bm, registry, bm["provenance"])
        arr = decoded.to_numpy()
        yes_mat = (arr == 1).astype(np.bool_)

        sdates = [date.fromisoformat(d) for d in meta["setup_dates"]]
        hex_bars = Path(bars_dir) / f"{ticker.encode('utf-8').hex()}.bars.parquet"
        p_bars = hex_bars if hex_bars.exists() else (Path(bars_dir) / f"{ticker}.bars.parquet")
        rets = compute_forward_paper_returns(p_bars, sdates, config.hold_sessions, config.round_trip_cost_bps)
        wstates = assign_morning_world_state(sdates)

        valid_mask = np.isfinite(rets)
        if not np.any(valid_mask):
            continue
        yes_blocks.append(yes_mat[valid_mask])
        ret_blocks.append(rets[valid_mask])
        year_blocks.append(np.array([sdates[i].year for i in range(len(sdates)) if valid_mask[i]], dtype=np.int32))
        ws_blocks.append(np.array([wstates[sdates[i]] for i in range(len(sdates)) if valid_mask[i]], dtype=object))

    if not yes_blocks:
        raise ValueError("No valid stock-day return rows found in shard")

    Y = np.vstack(yes_blocks)
    R = np.concatenate(ret_blocks)
    YEARS = np.concatenate(year_blocks)
    WS = np.concatenate(ws_blocks)

    train_m = np.isin(YEARS, config.train_years)
    val_m = np.isin(YEARS, config.val_years)
    blind_m = np.isin(YEARS, config.blind_years)

    # 1. Single-question scan on train_years
    candidates = []
    train_counts = Y[train_m].sum(axis=0)
    eligible_cols = np.where(train_counts >= config.min_similar_trades)[0]

    for col in eligible_cols:
        tr_stats = expected_gain_metrics(R[train_m & Y[:, col]])
        if tr_stats["expected_gain_net"] > 0.0 and tr_stats["win_rate"] >= config.default_win_rate_floor:
            candidates.append((col, tr_stats))

    candidates.sort(key=lambda x: x[1]["expected_gain_net"], reverse=True)
    top_singles = candidates[: config.max_pair_candidates]

    survivors = []
    # Evaluate top singles on val_years; only val-passing rules touch blind_years once
    for col, tr_stats in top_singles:
        val_hits = R[val_m & Y[:, col]]
        val_stats = expected_gain_metrics(val_hits)
        if val_stats["trades"] >= max(5, config.min_similar_trades // 2) and val_stats["expected_gain_net"] > 0.0 and val_stats["win_rate"] >= config.default_win_rate_floor:
            blind_stats = expected_gain_metrics(R[blind_m & Y[:, col]])
            survivors.append({
                "rule_kind": "SINGLE_YES",
                "world_state": "ANY",
                "questions": [qids[col]],
                "train": tr_stats,
                "validation": val_stats,
                "blind_one_shot": blind_stats,
            })

    # 2. Pairwise combinations + World-State conditioned combinations (10 Nov 'combine everything' ruling)
    top_cols = [c for c, _ in top_singles[:15]]
    observed_ws = sorted(set(WS[train_m]))
    for i_idx in range(len(top_cols)):
        for j_idx in range(i_idx + 1, len(top_cols)):
            c1, c2 = top_cols[i_idx], top_cols[j_idx]
            pair_mask = Y[:, c1] & Y[:, c2]
            for ws_label in ["ANY"] + observed_ws:
                cond = pair_mask if ws_label == "ANY" else (pair_mask & (WS == ws_label))
                if int(np.sum(train_m & cond)) < config.min_similar_trades:
                    continue
                tr_stats = expected_gain_metrics(R[train_m & cond])
                if tr_stats["expected_gain_net"] <= 0.0 or tr_stats["win_rate"] < config.default_win_rate_floor:
                    continue
                val_stats = expected_gain_metrics(R[val_m & cond])
                if val_stats["trades"] >= max(3, config.min_similar_trades // 3) and val_stats["expected_gain_net"] > 0.0 and val_stats["win_rate"] >= config.default_win_rate_floor:
                    blind_stats = expected_gain_metrics(R[blind_m & cond])
                    survivors.append({
                        "rule_kind": "PAIR_AND_WORLD_STATE",
                        "world_state": ws_label,
                        "questions": [qids[c1], qids[c2]],
                        "train": tr_stats,
                        "validation": val_stats,
                        "blind_one_shot": blind_stats,
                    })

    survivors.sort(key=lambda s: (s["validation"]["expected_gain_net"], s["train"]["expected_gain_net"]), reverse=True)
    return {
        "format": "STAGE5_PAPER_MINER_REPORT_V1",
        "paper_only": True,
        "real_trading_enabled": False,
        "counted_score": gate_info["counted_score"],
        "gate_mode": gate_info["gate_mode"],
        "open_parameters_used": asdict(config),
        "stock_days_evaluated": int(len(R)),
        "questions_scanned": int(Y.shape[1]),
        "train_single_candidates_passing_floor": len(candidates),
        "validation_confirmed_survivors": len(survivors),
        "top_survivors": survivors[:10],
    }


def append_sealed_strategy_record(ledger_path: Path, strategy_name: str, rule_spec: dict, paper_signals: list[dict], *, counted_score: bool = False):
    """Append-only SHA-256 hash-chained paper trading log. Never rewrites or mutates prior strategies."""
    if not strategy_name or not isinstance(strategy_name, str):
        raise ValueError("non-empty strategy_name required")
    ledger_path = Path(ledger_path)
    ledger_path.parent.mkdir(parents=True, exist_ok=True)

    rule_hash = hashlib.sha256(json.dumps(rule_spec, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    prev_hash = "0" * 64

    if ledger_path.exists():
        for line in ledger_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            existing = json.loads(line)
            prev_hash = existing["record_sha256"]
            if existing["strategy_name"] == strategy_name and existing["rule_sha256"] != rule_hash:
                raise ValueError(
                    f"SEALED_RECORD_IMMUTABLE: strategy_name '{strategy_name}' already sealed with rule_sha256 "
                    f"{existing['rule_sha256']}; a rule change requires a new strategy_name"
                )

    payload = {
        "paper_only": True,
        "counted_score": bool(counted_score),
        "strategy_name": strategy_name,
        "rule_sha256": rule_hash,
        "rule_spec": rule_spec,
        "paper_signals": paper_signals,
        "prev_record_sha256": prev_hash,
    }
    rec_sha = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    payload["record_sha256"] = rec_sha
    with ledger_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(payload, sort_keys=True) + "\n")
    return payload


def main():
    import argparse
    p = argparse.ArgumentParser(description="Stage 5 gated paper probability miner & sealed SHA-256 ledger")
    p.add_argument("--shard-dir", type=Path, required=True)
    p.add_argument("--bars-dir", type=Path, required=True)
    p.add_argument("--out-report", type=Path, required=True)
    p.add_argument("--ledger-path", type=Path, default=None)
    p.add_argument("--strategy-name", type=str, default="SMOKE_PRICE_V1_TOP1")
    p.add_argument("--run-mode", type=str, default="UNCOUNTED_PRICE_PIPELINE_SMOKE")
    p.add_argument("--hold-sessions", type=int, default=5)
    p.add_argument("--round-trip-cost-bps", type=float, default=30.0)
    p.add_argument("--min-similar-trades", type=int, default=5)
    p.add_argument("--default-win-rate-floor", type=float, default=0.40)
    args = p.parse_args()

    cfg = MinerConfig(
        hold_sessions=args.hold_sessions,
        round_trip_cost_bps=args.round_trip_cost_bps,
        min_similar_trades=args.min_similar_trades,
        default_win_rate_floor=args.default_win_rate_floor,
    )
    report = mine_stage4_shard(args.shard_dir, args.bars_dir, config=cfg, run_mode=args.run_mode)
    args.out_report.parent.mkdir(parents=True, exist_ok=True)
    args.out_report.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    if args.ledger_path is not None and report.get("top_survivors"):
        top = report["top_survivors"][0]
        rec = append_sealed_strategy_record(
            args.ledger_path,
            args.strategy_name,
            {"rule_kind": top["rule_kind"], "questions": top["questions"], "config": report["open_parameters_used"]},
            [],
            counted_score=bool(report.get("counted_score", False)),
        )
        report["sealed_record_sha256"] = rec["record_sha256"]
        args.out_report.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    print(json.dumps({k: v for k, v in report.items() if k != "top_survivors"}, indent=2))


if __name__ == "__main__":
    main()
