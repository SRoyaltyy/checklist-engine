"""Stage 1 Point-in-Time cohort classification, $100M buyability mask, and pre-09:25 ET join guard.

Upgrades buyable_filter_v1 across 2020-2026 without lookahead:
1. Classifies all 8,439 retained tickers into corporate CIK states, quarantined ETNs, SPAC suffixes,
   known ETFs, and unresolved NO_CIK names (never conflating ETFs with broken corporate CIKs).
2. Evaluates pre-open (< D) stock-day liquidity, SPAC NAV-peg, ETF flag, and point-in-time $100M
   market-cap eligibility (shares_filed_strictly_before_D_0925_ET * close_{D-1}), returning explicit
   NOT_READY:NO_PIT_SHARES_BEFORE_D rather than guessing PASS/FAIL when PIT shares are absent.
3. Enforces the hard pre-09:25 ET public-timestamp cutoff (and strict filed_date < D for date-only
   records) plus half-open [valid_from, valid_to_exclusive) ticker-CIK ownership checks.
4. Emits a deterministic eligibility_mask_sha256 for world_answer_cache.PROVENANCE while keeping
   scoring_gate = 'CLOSED'.
"""
import csv
from dataclasses import dataclass
from datetime import date, datetime, time
import hashlib
import json
import math
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
JOIN_KEYS_CSV = ROOT / "dictionary" / "PRICE_WORLD_JOIN_KEYS_V1.csv"
SEC_BULK_RECEIPT = ROOT / "docs" / "SEC_BULK_RETAINED_SUCCESS_42370671052_V2.json"

# Hard owner rule (GEMINI_HANDOFF_PROMPT Part E): only evidence knowable before 09:25 ET on day D
PRE_OPEN_CUTOFF_ET = time(9, 25, 0)
SPAC_SUFFIX_RE = re.compile(r"[-.](U|WS|R)$", re.IGNORECASE)

# Verified benchmark/sector/commodity/leveraged ETFs present in outside_market & cohort panels
KNOWN_ETFS = frozenset({
    "SPY", "QQQ", "IWM", "DIA", "MDY", "VTI", "VOO", "IVV", "RSP", "AAXJ", "AAAU", "AADR",
    "AAPB", "AAPD", "AAPR", "AAPU", "AAPX", "AAPY", "XLB", "XLC", "XLE", "XLF", "XLI",
    "XLK", "XLP", "XLRE", "XLU", "XLV", "XLY", "SMH", "SOXX", "XBI", "IBB", "KRE", "XOP",
    "GDX", "GDXJ", "GLD", "SLV", "USO", "UNG", "TLT", "IEF", "SHY", "HYG", "LQD", "EEM",
    "EFA", "FXI", "KWEB", "EWJ", "EWZ", "ARKK", "IBIT", "BITO", "SQQQ", "TQQQ", "SOXL",
    "SOXS", "SPXU", "UPRO", "UVXY", "SVXY", "QID", "SDS", "SH", "PSQ", "DZZ",
})


@dataclass(frozen=True)
class ShareObservation:
    shares: float
    filed_date: date
    accepted_dt_et: datetime | None = None
    cik: str | None = None


@dataclass(frozen=True)
class OwnershipInterval:
    ticker: str
    cik: str
    valid_from: date
    valid_to_exclusive: date | None = None

    def covers(self, setup_date: date) -> bool:
        if setup_date < self.valid_from:
            return False
        if self.valid_to_exclusive is not None and setup_date >= self.valid_to_exclusive:
            return False
        return True


def is_record_knowable_before_open(
    setup_date: date,
    *,
    public_dt_et: datetime | None = None,
    filed_date: date | None = None,
    cutoff_et: time = PRE_OPEN_CUTOFF_ET,
) -> bool:
    """Enforce strict pre-09:25 ET availability on day D.

    - If an exact ET public acceptance timestamp exists: must be strictly < (D, 09:25:00 ET).
    - Otherwise, if only a date is known: conservative session rule requires filed_date < D
      (a date-only record stamped D could have been filed at 16:30 ET after D's open).
    - Never accepts period_end or transaction_date as substitutes.
    """
    if type(setup_date) is not date:
        raise ValueError("setup_date must be a canonical datetime.date")
    if public_dt_et is not None:
        if type(public_dt_et) is not datetime or public_dt_et.tzinfo is not None:
            raise ValueError("public_dt_et must be naive ET datetime normalized to America/New_York")
        return public_dt_et < datetime.combine(setup_date, cutoff_et)
    if filed_date is not None:
        if type(filed_date) is not date:
            raise ValueError("filed_date must be a canonical datetime.date")
        return filed_date < setup_date
    return False


def filter_pit_records_before_open(
    records,
    setup_date: date,
    *,
    ticker: str | None = None,
    ownership_intervals: list[OwnershipInterval] | None = None,
    cutoff_et: time = PRE_OPEN_CUTOFF_ET,
):
    """Filter event/filing dicts to records strictly knowable before D 09:25 ET and owned on D."""
    allowed_ciks = None
    if ownership_intervals is not None:
        if not ticker:
            raise ValueError("ticker required when ownership_intervals are supplied")
        matching = [iv for iv in ownership_intervals if iv.ticker == ticker and iv.covers(setup_date)]
        ciks = {iv.cik for iv in matching}
        if len(ciks) > 1:
            raise ValueError(f"conflicting CIK ownership intervals for {ticker} on {setup_date}: {sorted(ciks)}")
        if not ciks:
            return [], "NOT_READY:NO_DATED_TICKER_CIK_OWNERSHIP"
        allowed_ciks = ciks

    usable = []
    for rec in records:
        if allowed_ciks is not None and str(rec.get("cik", "")).zfill(10) not in {c.zfill(10) for c in allowed_ciks}:
            continue
        pub_dt = rec.get("public_dt_et")
        f_date = rec.get("filed_date")
        if is_record_knowable_before_open(setup_date, public_dt_et=pub_dt, filed_date=f_date, cutoff_et=cutoff_et):
            usable.append(rec)
    return usable, "OK"


def classify_cohort_identities(join_keys_csv=JOIN_KEYS_CSV, extra_etfs=()):
    """Classify all 8,439 retained cohort tickers without conflating ETFs with missing corporate CIKs."""
    etf_set = KNOWN_ETFS | frozenset(extra_etfs)
    rows = list(csv.DictReader(Path(join_keys_csv).open("r", encoding="utf-8", newline="")))
    classified = {}
    counts = {}
    for r in rows:
        t = r["price_ticker"]
        m_status = r["mapping_status"]
        if m_status == "QUARANTINED_ISSUER_PRODUCT_ALIAS":
            cat = "QUARANTINED_ETN_PRODUCT_ALIAS"
        elif SPAC_SUFFIX_RE.search(t):
            cat = "SPAC_UNIT_WARRANT_RIGHT"
        elif t in etf_set:
            cat = "KNOWN_ETF_OR_TRUST"
        elif m_status == "UNIQUE_CIK":
            cat = "CORPORATE_UNIQUE_CIK"
        else:
            cat = "UNRESOLVED_NO_CIK"
        classified[t] = {
            "ticker": t,
            "category": cat,
            "candidate_cik": r["candidate_cik"] or None,
            "is_etf_or_product_alias": cat in ("KNOWN_ETF_OR_TRUST", "QUARANTINED_ETN_PRODUCT_ALIAS"),
            "historical_join_allowed": r["historical_join_allowed"].lower() == "true",
        }
        counts[cat] = counts.get(cat, 0) + 1
    return {
        "retained_total": len(rows),
        "category_counts": dict(sorted(counts.items())),
        "tickers": classified,
        "scoring_gate": "CLOSED",
    }


def latest_pit_shares(share_observations: list[ShareObservation], setup_date: date) -> float | None:
    """Return latest positive shares-outstanding observation knowable strictly before D 09:25 ET."""
    usable = [
        obs for obs in share_observations
        if obs.shares is not None and math.isfinite(obs.shares) and obs.shares > 0
        and is_record_knowable_before_open(
            setup_date,
            public_dt_et=obs.accepted_dt_et,
            filed_date=obs.filed_date,
        )
    ]
    if not usable:
        return None
    usable.sort(key=lambda o: (o.filed_date, o.accepted_dt_et or datetime.min))
    return float(usable[-1].shares)


def evaluate_stock_day_eligibility(
    ticker: str,
    daily_bars: list[dict],
    setup_dates: list[date],
    *,
    share_observations: list[ShareObservation] | None = None,
    is_etf_or_product_alias: bool = False,
    min_avg_vol_20d: float = 500_000.0,
    min_market_cap_usd: float = 100_000_000.0,
):
    """Evaluate strictly pre-open (< D) buyability and $100M market-cap gate across setup_dates.

    daily_bars: list of {'date': date, 'close': float, 'volume': float} sorted or unsorted.
    Uses ONLY bars with bar['date'] < D; mutations to day D or > D cannot change any flag on D.
    """
    ordered = sorted(
        (b for b in daily_bars if b.get("date") is not None),
        key=lambda b: b["date"],
    )
    spac_suffix = bool(SPAC_SUFFIX_RE.search(ticker))
    shares_list = list(share_observations or [])

    results = []
    ptr = 0
    prior = []
    for d in sorted(setup_dates):
        while ptr < len(ordered) and ordered[ptr]["date"] < d:
            prior.append(ordered[ptr])
            ptr += 1

        prev_bar = prior[-1] if prior else None
        prev_vol = float(prev_bar["volume"]) if (prev_bar and prev_bar.get("volume") is not None) else None
        prev_close = float(prev_bar["close"]) if (prev_bar and prev_bar.get("close") is not None) else None

        r_zero_vol = prev_vol is None or not math.isfinite(prev_vol) or prev_vol <= 0.0

        if len(prior) >= 20:
            vols20 = [float(b["volume"]) for b in prior[-20:] if b.get("volume") is not None and math.isfinite(float(b["volume"]))]
            avgvol20 = (sum(vols20) / 20.0) if len(vols20) == 20 else None
        else:
            avgvol20 = None
        r_avgvol = avgvol20 is None or avgvol20 < min_avg_vol_20d

        if len(prior) >= 60:
            closes60 = [float(b["close"]) for b in prior[-60:] if b.get("close") is not None and math.isfinite(float(b["close"]))]
            near10_share = (sum(1 for c in closes60 if 9.50 <= c <= 10.50) / 60.0) if len(closes60) == 60 else None
        else:
            near10_share = None
        r_flat10 = near10_share is not None and near10_share >= 0.90

        pit_shares = latest_pit_shares(shares_list, d)
        if pit_shares is None or prev_close is None or not math.isfinite(prev_close) or prev_close <= 0.0:
            pit_mcap = None
            mcap_status = "NOT_READY:NO_PIT_SHARES_BEFORE_D" if pit_shares is None else "NOT_READY:NO_PRIOR_CLOSE"
        else:
            pit_mcap = pit_shares * prev_close
            mcap_status = "PASS" if pit_mcap >= min_market_cap_usd else "FAIL:MCAP_LT_100M"

        price_liquidity_pass = not (r_avgvol or r_zero_vol or spac_suffix or r_flat10 or is_etf_or_product_alias)
        if not price_liquidity_pass:
            final_status = "DROP_PRICE_OR_PRODUCT_FILTER"
        elif mcap_status == "PASS":
            final_status = "ELIGIBLE"
        elif mcap_status.startswith("FAIL:"):
            final_status = "DROP_MCAP_LT_100M"
        else:
            final_status = mcap_status

        results.append({
            "ticker": ticker,
            "setup_date": d.isoformat(),
            "r_avgvol20_lt_500k": r_avgvol,
            "r_prev_vol_zero": r_zero_vol,
            "r_spac_suffix": spac_suffix,
            "r_spac_nav_peg": r_flat10,
            "is_etf_or_product_alias": bool(is_etf_or_product_alias),
            "pit_market_cap_usd": round(pit_mcap, 2) if pit_mcap is not None else None,
            "mcap_100m_status": mcap_status,
            "final_eligibility": final_status,
        })

    canonical = json.dumps(results, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return {
        "ticker": ticker,
        "rows": results,
        "eligibility_mask_sha256": hashlib.sha256(canonical).hexdigest(),
        "scoring_gate": "CLOSED",
    }
