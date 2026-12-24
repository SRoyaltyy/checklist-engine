"""Daily OCC open-interest snapshot (no AI). OCC series-search gives CURRENT per-series OI only (no history).
Collect for retained cohort names that OCC lists as optionable. Output -> release nai-occ-oi-daily-v1, one parquet per OCC date."""
import datetime as dt
import os
import re
import sys
import pandas as pd

sys.path.insert(0, os.path.dirname(__file__))
import common

TAG = "nai-occ-oi-daily-v1"
BROWSER = "Mozilla/5.0 (checklist-engine research cyrus-checklist@users.noreply.github.com)"
SERIES_PAT = re.compile(r"^(\S+)\s+(\d{4})\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+[CP ]+\s+(\d+)\s+(\d+)")


def parse_int_env(name, default=0, environ=None):
    env = os.environ if environ is None else environ
    raw = str(env.get(name, "")).strip()
    if not raw:
        return default
    val = int(raw)
    if val < 0:
        raise ValueError(f"{name} must be non-negative, got {val}")
    return val


def parse_delo_underlyings(delo_text):
    return {
        line.split("\t")[1].strip()
        for line in delo_text.splitlines()
        if line.count("\t") >= 2 and line.split("\t")[1].strip()
    }


def select_optionable_tickers(cohort_tickers, underlyings, limit=0):
    names = [t for t in cohort_tickers if t.replace("-", ".") in underlyings or t in underlyings]
    return names[:limit] if limit else names


def parse_series_search(ticker, txt):
    rows = []
    for line in txt.splitlines():
        m = SERIES_PAT.match(line.strip())
        if m:
            p, y, mo, d, si, sd, c, pu = m.groups()
            rows.append((ticker, p, f"{y}-{int(mo):02d}-{int(d):02d}", float(f"{si}.{sd}"), int(c), int(pu)))
    return rows


def main(environ=None, now_utc=None):
    lim = parse_int_env("OCC_LIMIT", default=0, environ=environ)
    day = (now_utc or dt.datetime.now(dt.timezone.utc)).strftime("%Y%m%d")
    asset = f"occ_oi_{day}.parquet"
    common.ensure_release(TAG, "No-AI OCC daily open interest v1")
    if not lim and asset in common.assets(TAG):
        print("already have", asset)
        return {"skipped": True, "asset": asset}

    delo = common.get(
        "https://marketdata.theocc.com/delo-download?prodType=ALL&downloadFields=OS;US;SN&format=txt",
        ua=BROWSER,
    ).decode("latin1")
    und = parse_delo_underlyings(delo)
    names = select_optionable_tickers(common.cohort(), und, limit=lim)
    print("optionable cohort names:", len(names), flush=True)

    rows, fails = [], 0
    for i, t in enumerate(names):
        try:
            txt = common.get(
                f"https://marketdata.theocc.com/series-search?symbolType=U&symbol={t.replace('-', '.')}",
                ua=BROWSER,
                pace=0.35,
                tries=3,
                timeout=60,
            ).decode("latin1")
        except Exception:
            fails += 1
            continue
        rows.extend(parse_series_search(t, txt))
        if i % 500 == 0:
            print(i, len(rows), flush=True)

    if names and not rows:
        raise RuntimeError(
            f"OCC series-search returned 0 parsed rows across {len(names)} names ({fails} request failures); "
            "refusing to publish an empty snapshot"
        )

    df = pd.DataFrame(rows, columns=["ticker", "product", "expiry", "strike", "call_oi", "put_oi"])
    df["snapshot_utc"] = day
    out_path = f"occ_oi_{day}{'_test' if lim else ''}.parquet"
    df.to_parquet(out_path, compression="zstd", index=False)
    common.upload(TAG, out_path)
    summary = {
        "names": len(names),
        "fails": fails,
        "series": len(df),
        "tickers_with_rows": int(df["ticker"].nunique()) if len(df) else 0,
        "asset": out_path,
    }
    print(summary)
    return summary


if __name__ == "__main__":
    main()
