"""Daily forward collectors (no AI): FINRA Reg SHO daily short volume (CNMS) + Cboe index daily history CSVs.
FINRA: backfills any missing trading days in the last FINRA_DAYS calendar days, or from FINRA_START_DATE (YYYY-MM-DD)
through today using exact NYSE sessions from dictionary/PRICE_WORLD_SESSIONS_V1.csv when available.
Output -> release nai-daily-forward-v1."""
import csv
import datetime as dt
import os
from pathlib import Path
import sys

sys.path.insert(0, os.path.dirname(__file__))
import common

TAG = "nai-daily-forward-v1"
ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SESSIONS_CSV = ROOT / "dictionary" / "PRICE_WORLD_SESSIONS_V1.csv"
INDEXES = ["VIX", "VIX9D", "VIX3M", "VIX6M", "VIX1Y", "VVIX", "SKEW", "OVX", "GVZ", "VXN", "RVX"]


def parse_int_env(name, default=30, environ=None):
    env = os.environ if environ is None else environ
    raw = str(env.get(name, "")).strip()
    if not raw:
        return default
    val = int(raw)
    if val < 0:
        raise ValueError(f"{name} must be non-negative, got {val}")
    return val


def load_known_sessions(sessions_csv=DEFAULT_SESSIONS_CSV):
    path = Path(sessions_csv)
    if not path.exists():
        return None, None
    dates = set()
    max_d = None
    with path.open("r", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            raw = (row.get("session_date") or row.get("setup_session_date") or "").strip()
            if raw:
                d = dt.date.fromisoformat(raw)
                dates.add(d)
                if max_d is None or d > max_d:
                    max_d = d
    return (dates, max_d) if dates else (None, None)


def plan_finra_dates(today, finra_days=30, start_date_str="", sessions_csv=DEFAULT_SESSIONS_CSV):
    start_raw = (start_date_str or "").strip()
    known, max_known = load_known_sessions(sessions_csv)
    if start_raw:
        start_d = dt.date.fromisoformat(start_raw)
        if start_d > today:
            raise ValueError(f"FINRA_START_DATE {start_d} is after today {today}")
        span = (today - start_d).days + 1
        candidates = [today - dt.timedelta(days=k) for k in range(span)]
    else:
        candidates = [today - dt.timedelta(days=k) for k in range(finra_days)]

    out = []
    for d in candidates:
        if d.weekday() >= 5:
            continue
        if known is not None and max_known is not None and d <= max_known and d not in known:
            continue
        out.append(d)
    return out


def validate_finra_cnms_bytes(raw):
    lines = [ln.strip() for ln in raw.decode("latin1", errors="replace").splitlines() if ln.strip()]
    if len(lines) < 2 or not lines[0].startswith("Date|Symbol|ShortVolume|"):
        raise ValueError("FINRA CNMS payload missing expected Date|Symbol|ShortVolume| header")
    if lines[1].count("|") < 5:
        raise ValueError("FINRA CNMS first data row malformed")
    return len(lines) - 1


def main(environ=None, today=None, sessions_csv=DEFAULT_SESSIONS_CSV):
    env = os.environ if environ is None else environ
    finra_days = parse_int_env("FINRA_DAYS", default=30, environ=env)
    start_date_str = str(env.get("FINRA_START_DATE", "")).strip()
    ref_today = today or dt.datetime.now(dt.timezone.utc).date()

    common.ensure_release(TAG, "No-AI daily forward collectors v1")
    have = common.assets(TAG)
    got = []

    for d in plan_finra_dates(ref_today, finra_days=finra_days, start_date_str=start_date_str, sessions_csv=sessions_csv):
        n = f"finra_CNMSshvol{d:%Y%m%d}.txt"
        if n in have:
            continue
        try:
            common.get(f"https://cdn.finra.org/equity/regsho/daily/CNMSshvol{d:%Y%m%d}.txt", n, tries=2)
            validate_finra_cnms_bytes(Path(n).read_bytes())
        except Exception as e:
            if os.path.exists(n):
                os.remove(n)
            print("no file", d, e)
            continue
        common.upload(TAG, n)
        os.remove(n)
        got.append(n)

    for ix in INDEXES:
        n = f"cboe_{ix}_History.csv"
        try:
            common.get(f"https://cdn.cboe.com/api/global/us_indices/daily_prices/{ix}_History.csv", n, ua="Mozilla/5.0", tries=2)
            common.upload(TAG, n)
            os.remove(n)
            got.append(n)
        except Exception as e:
            if os.path.exists(n):
                os.remove(n)
            print("cboe fail", ix, e)

    print("uploaded", len(got), got[:20])
    return got


if __name__ == "__main__":
    main()
