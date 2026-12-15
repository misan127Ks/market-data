#!/usr/bin/env python3
"""Fetch the full CFTC COT history for COMEX Gold and save it with derived columns.

Source : CFTC Public Reporting API, Disaggregated Futures Only (dataset 72hh-3qpy)
Market : GOLD - COMMODITY EXCHANGE INC. (cftc_contract_market_code = 088691)
Output : data/COT_GOLD_disagg.csv  (one row per weekly report, oldest first)
         data/cot_status.json      (fetch time, latest report date, errors)

Derived columns (all computed here, NOT the TradingView indicator values):
  mm_net            = MM Long - MM Short
  mm_net_oi_pct     = mm_net / open_interest * 100
  *_chg_1w / *_4w   = change versus 1 / 4 reports earlier
  mm_net_oi_pctile_{156,260,780}w
                    = percentile rank of mm_net_oi_pct within the trailing
                      N reports including the current one
                      (share of values <= current, x100). Empty if fewer
                      than N reports are available.
  mm_cot_index_156w = (mm_net - min) / (max - min) * 100 over the trailing
                      156 reports (classic COT Index on MM net).

If the fetch fails, the previous CSV is left untouched and the error is
written to cot_status.json. The script always exits 0 so the status is
committed; check cot_status.json "ok".
"""
from __future__ import annotations

import csv
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
OUT_CSV = DATA_DIR / "COT_GOLD_disagg.csv"
OUT_STATUS = DATA_DIR / "cot_status.json"
JST = timezone(timedelta(hours=9))

API = "https://publicreporting.cftc.gov/resource/72hh-3qpy.json"
MARKET_CODE = "088691"
WINDOWS = (156, 260, 780)

# Required source columns (names as used by the dataset).
REQUIRED = {
    "open_interest": "open_interest_all",
    "mm_long": "m_money_positions_long_all",
    "mm_short": "m_money_positions_short_all",
    "swap_long": "swap_positions_long_all",
    "swap_short": "swap__positions_short_all",
}
# Optional columns: first candidate name that exists is used.
OPTIONAL = {
    "prod_long": ["prod_merc_positions_long_all", "prod_merc_positions_long"],
    "prod_short": ["prod_merc_positions_short_all", "prod_merc_positions_short"],
    "other_long": ["other_rept_positions_long_all", "other_rept_positions_long"],
    "other_short": ["other_rept_positions_short_all", "other_rept_positions_short"],
}

COLUMNS = [
    "report_date", "open_interest",
    "mm_long", "mm_short", "mm_net", "mm_net_oi_pct",
    "swap_long", "swap_short", "swap_net", "swap_net_oi_pct",
    "prod_long", "prod_short", "other_long", "other_short",
    "oi_chg_1w", "mm_long_chg_1w", "mm_short_chg_1w", "mm_net_chg_1w",
    "oi_chg_4w", "mm_long_chg_4w", "mm_short_chg_4w", "mm_net_chg_4w",
    "mm_net_oi_pctile_156w", "mm_net_oi_pctile_260w", "mm_net_oi_pctile_780w",
    "mm_cot_index_156w",
]


def fetch_rows() -> list[dict]:
    params = {
        "$where": f"cftc_contract_market_code='{MARKET_CODE}'",
        "$order": "report_date_as_yyyy_mm_dd",
        "$limit": "5000",
    }
    last_err = None
    for attempt in range(4):
        try:
            r = requests.get(API, params=params, timeout=60)
            r.raise_for_status()
            rows = r.json()
            if not isinstance(rows, list) or not rows:
                raise RuntimeError("empty response")
            return rows
        except Exception as e:  # noqa: BLE001
            last_err = e
            time.sleep(10 * (attempt + 1))
    raise RuntimeError(f"CFTC API: {last_err}")


def to_int(v) -> int | None:
    if v in (None, "", "."):
        return None
    return int(float(v))


def normalize(raw: list[dict]) -> tuple[list[dict], list[str]]:
    keys = set().union(*(r.keys() for r in raw))
    missing = [src for src in REQUIRED.values() if src not in keys]
    if missing:
        raise RuntimeError(f"missing columns: {missing}")
    opt_map = {k: next((c for c in cands if c in keys), None) for k, cands in OPTIONAL.items()}
    notes = [f"optional column not found: {k}" for k, v in opt_map.items() if v is None]

    by_date: dict[str, dict] = {}
    for r in raw:
        d = (r.get("report_date_as_yyyy_mm_dd") or "")[:10]
        if not d:
            continue
        row = {"report_date": d}
        for k, src in REQUIRED.items():
            row[k] = to_int(r.get(src))
        for k, src in opt_map.items():
            row[k] = to_int(r.get(src)) if src else None
        by_date[d] = row  # last one wins if duplicated
    rows = [by_date[d] for d in sorted(by_date)]
    rows = [r for r in rows if all(r[k] is not None for k in REQUIRED)]
    return rows, notes


def pct_rank(window: list[float], current: float) -> float:
    return round(sum(1 for x in window if x <= current) / len(window) * 100, 1)


def derive(rows: list[dict]) -> list[dict]:
    for i, r in enumerate(rows):
        oi = r["open_interest"]
        r["mm_net"] = r["mm_long"] - r["mm_short"]
        r["swap_net"] = r["swap_long"] - r["swap_short"]
        r["mm_net_oi_pct"] = round(r["mm_net"] / oi * 100, 2) if oi else None
        r["swap_net_oi_pct"] = round(r["swap_net"] / oi * 100, 2) if oi else None
        for lag, tag in ((1, "1w"), (4, "4w")):
            p = rows[i - lag] if i >= lag else None
            for k, out in (("open_interest", "oi"), ("mm_long", "mm_long"),
                           ("mm_short", "mm_short"), ("mm_net", "mm_net")):
                r[f"{out}_chg_{tag}"] = (r[k] - p[k]) if p else None
        for n in WINDOWS:
            col = f"mm_net_oi_pctile_{n}w"
            win = [x["mm_net_oi_pct"] for x in rows[max(0, i - n + 1): i + 1]
                   if x.get("mm_net_oi_pct") is not None]
            r[col] = pct_rank(win, r["mm_net_oi_pct"]) if len(win) >= n and r["mm_net_oi_pct"] is not None else None
        nets = [x["mm_net"] for x in rows[max(0, i - 155): i + 1]]
        if len(nets) >= 156:
            lo, hi = min(nets), max(nets)
            r["mm_cot_index_156w"] = 50.0 if hi == lo else round((r["mm_net"] - lo) / (hi - lo) * 100, 1)
        else:
            r["mm_cot_index_156w"] = None
    return rows


def write_csv(rows: list[dict]) -> None:
    tmp = OUT_CSV.with_suffix(".csv.tmp")
    with tmp.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({k: ("" if r.get(k) is None else r.get(k)) for k in COLUMNS})
    tmp.replace(OUT_CSV)


def main() -> int:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    status = {
        "fetched_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "fetched_jst": now.astimezone(JST).strftime("%Y-%m-%d %H:%M:%S JST"),
        "source": f"{API} (Disaggregated Futures Only, code {MARKET_CODE})",
        "ok": False,
    }
    try:
        rows, notes = normalize(fetch_rows())
        if len(rows) < 2:
            raise RuntimeError(f"too few rows: {len(rows)}")
        rows = derive(rows)
        write_csv(rows)
        last = rows[-1]
        status.update({
            "ok": True,
            "rows": len(rows),
            "first_report_date": rows[0]["report_date"],
            "latest_report_date": last["report_date"],
            "latest": {k: last.get(k) for k in COLUMNS},
            "notes": notes,
            "definitions": "see header of scripts/fetch_cot.py; values are computed here, not TradingView indicator values",
        })
    except Exception as e:  # noqa: BLE001
        status["error"] = f"{type(e).__name__}: {e}"
        if OUT_CSV.exists():
            status["note"] = "previous CSV left untouched"
    OUT_STATUS.write_text(json.dumps(status, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({k: status.get(k) for k in ("fetched_utc", "ok", "latest_report_date", "rows", "error")}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
