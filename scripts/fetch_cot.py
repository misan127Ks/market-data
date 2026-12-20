#!/usr/bin/env python3
"""Fetch Gold 088691 Futures Only observations and write the CSV and health JSON.

Calendar comparisons use the last observation in the prior ISO week and four
ISO weeks earlier; absent target weeks are not backfilled. Long windows use
one observation per ISO week including the current point, with 95% coverage.
The previous release is a separate comparison. A dated CFTC calendar gates
publication; the previous good CSV stays in place if the incoming data cannot
be validated. The workflow commits health metadata even on a failed check.
"""
from __future__ import annotations

import csv
import json
import time
from datetime import date, datetime, time as clock_time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
OUT_CSV = DATA_DIR / "COT_GOLD_disagg.csv"
OUT_STATUS = DATA_DIR / "cot_status.json"
JST = timezone(timedelta(hours=9))

API = "https://publicreporting.cftc.gov/resource/72hh-3qpy.json"
MARKET_CODE = "088691"
WINDOWS = (156, 260, 780)

ET = ZoneInfo("America/New_York")
CFTC_SCHEDULE = "https://www.cftc.gov/MarketReports/CommitmentsofTraders/ReleaseSchedule/index.htm"
# Pilot coverage only. Standard Wednesday/Friday observations follow CFTC's
# announced Monday/Wednesday convention. Do not guess the Jan 4 holiday row.
CALENDAR_COVERAGE_END = date(2027, 1, 10)
RELEASES = (
    ("2026-12-16", "2026-12-14"),
    ("2026-12-18", "2026-12-16"),
    ("2026-12-23", "2026-12-21"),
    ("2026-12-30", "2026-12-28"),
    ("2027-01-04", None),
    ("2027-01-06", "2027-01-04"),
    ("2027-01-08", "2027-01-06"),
)
PUBLISH_GRACE = timedelta(hours=6)


def latest_due_release(now: datetime) -> tuple[datetime | None, date | None]:
    local = now.astimezone(ET)
    if local.date() > CALENDAR_COVERAGE_END:
        return None, None
    for release, expected in reversed(RELEASES):
        scheduled = datetime.combine(date.fromisoformat(release), clock_time(15, 30), ET)
        if scheduled <= local:
            return scheduled, date.fromisoformat(expected) if expected else None
    return None, None


def freshness(now: datetime, observed: date) -> tuple[str, datetime | None, date | None]:
    scheduled, expected = latest_due_release(now)
    if expected is None:
        return "calendar_review", scheduled, expected
    if observed < expected:
        return ("data_pending" if now - scheduled < PUBLISH_GRACE else "stale"), scheduled, expected
    if observed > expected:
        return "calendar_review", scheduled, expected
    return "current", scheduled, expected


def week_start(day: date) -> date:
    return day - timedelta(days=day.weekday())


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
    "baseline_prev_release_date", "baseline_1w_date", "baseline_4w_date",
    "oi_chg_prev_release", "mm_long_chg_prev_release", "mm_short_chg_prev_release", "mm_net_chg_prev_release",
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
    weeks: dict[date, dict] = {}
    for i, r in enumerate(rows):
        oi = r["open_interest"]
        r["mm_net"] = r["mm_long"] - r["mm_short"]
        r["swap_net"] = r["swap_long"] - r["swap_short"]
        r["mm_net_oi_pct"] = round(r["mm_net"] / oi * 100, 2) if oi else None
        r["swap_net_oi_pct"] = round(r["swap_net"] / oi * 100, 2) if oi else None
        start = week_start(date.fromisoformat(r["report_date"]))
        baselines = {
            "prev_release": rows[i - 1] if i else None,
            "1w": weeks.get(start - timedelta(weeks=1)),
            "4w": weeks.get(start - timedelta(weeks=4)),
        }
        for tag, prior in baselines.items():
            r[f"baseline_{tag}_date"] = prior["report_date"] if prior else None
            for key, out in (("open_interest", "oi"), ("mm_long", "mm_long"),
                             ("mm_short", "mm_short"), ("mm_net", "mm_net")):
                r[f"{out}_chg_{tag}"] = r[key] - prior[key] if prior else None
        weeks[start] = r
        for n in WINDOWS:
            window = [weeks.get(start - timedelta(weeks=k)) for k in range(n)]
            ratios = [x["mm_net_oi_pct"] for x in window if x and x["mm_net_oi_pct"] is not None]
            r[f"mm_net_oi_pctile_{n}w"] = (
                pct_rank(ratios, r["mm_net_oi_pct"])
                if window[-1] and len(ratios) >= n * .95 and r["mm_net_oi_pct"] is not None else None
            )
            if n == 156:
                nets = [x["mm_net"] for x in window if x]
                if window[-1] and len(nets) >= n * .95:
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


def main(now: datetime | None = None) -> int:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    now = now or datetime.now(timezone.utc)
    status = {
        "fetched_utc": now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "fetched_jst": now.astimezone(JST).strftime("%Y-%m-%d %H:%M:%S JST"),
        "source": f"{API} (Disaggregated Futures Only, code {MARKET_CODE})",
        "calendar_source": CFTC_SCHEDULE,
        "calendar_coverage_end_et": CALENDAR_COVERAGE_END.isoformat(),
        "ok": False,
        "state": "failed",
    }
    try:
        rows, notes = normalize(fetch_rows())
        if len(rows) < 2:
            raise RuntimeError(f"too few rows: {len(rows)}")
        observed = date.fromisoformat(rows[-1]["report_date"])
        state, scheduled, expected = freshness(now, observed)
        status.update(
            state=state, observed_report_date=observed.isoformat(),
            scheduled_release_et=scheduled.isoformat() if scheduled else None,
            expected_report_date=expected.isoformat() if expected else None,
        )
        if state == "current":
            rows = derive(rows)
            write_csv(rows)
            last = rows[-1]
            status.update(
                ok=True, rows=len(rows), first_report_date=rows[0]["report_date"],
                latest_report_date=observed.isoformat(),
                latest={k: last.get(k) for k in COLUMNS}, notes=notes,
                definitions="See fetch_cot.py: previous release and calendar-week comparisons are separate.",
            )
        elif state != "data_pending":
            status["error"] = f"latest observation not verified: {state}"
    except Exception as e:  # noqa: BLE001
        status.update(ok=False, state="failed", error=f"{type(e).__name__}: {e}")
    if not status["ok"] and OUT_CSV.exists():
        status["note"] = "previous CSV left untouched"
    tmp = OUT_STATUS.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(status, ensure_ascii=False, indent=2) + "\n")
    tmp.replace(OUT_STATUS)
    print(json.dumps({k: status.get(k) for k in ("ok", "state", "observed_report_date", "expected_report_date", "error")}, ensure_ascii=False))
    return 0 if status["ok"] else (2 if status["state"] == "data_pending" else 1)


if __name__ == "__main__":
    raise SystemExit(main())
