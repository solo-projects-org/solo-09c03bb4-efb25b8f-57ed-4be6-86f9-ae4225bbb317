#!/usr/bin/env python3
"""Generate the two-month reconciliation demo samples (2026-11 vs 2026-12).

Outputs (into ../samples):
  sample_readings_2026-12.csv
      M001..M007 (same meter narratives as the November sample) with
      deterministic December loads that differ from November, plus M009,
      a meter that only appears in December.  A few paired hours are
      deliberately missing and one paired hour is an explicit zero so the
      reconciliation shows 可比 / 缺报 / 日历 categories with known shapes.
  extra_meter_m008_2026-11.csv
      M008 门卫室: a full 2026-11 meter that has no December readings at all,
      producing many 缺报 rows (paired slots, late side absent) plus
      日历 rows for the 5th Sunday/Monday of November.

Pairing anchors used by the scenario edits (verified against the calendar
rule in app/reconcile.py):
  2026-11-09 08:00 = 2nd Monday 08  <-> 2026-12-14 08:00 = 2nd Monday 08
  2026-11-10 14:00 = 2nd Tuesday 14   <-> 2026-12-08 14:00 = 2nd Tuesday 14
  2026-11-18 12:00 = 3rd Wednesday 12 <-> 2026-12-16 12:00 = 3rd Wednesday 12
  2026-11-07 03:00 = 1st Saturday 03 <-> 2026-12-05 03:00 = 1st Saturday 03

All values are deterministic non-negative integer Wh.
"""
from __future__ import annotations

import csv
import random
import sys
from datetime import datetime
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
SAMPLE_DIR = SCRIPT_DIR.parent / "samples"

# Reuse the November profiles / weekend factors so M001..M007 stay the same
# physical meters with a December load shape.
sys.path.insert(0, str(SCRIPT_DIR))
from generate_sample import PROFILES, WEEKEND_FACTOR  # noqa: E402

HEADER = ["表号", "时间", "电量(Wh)"]

# December monthly targets (kWh) — deliberately different from November so
# the 可比 category carries visible (non-zero) changes.
DEC_TARGET_KWH = {
    "M001": 4350,
    "M002": 2500,
    "M003": 8900,
    "M004": 3250,
    "M005": 1950,
    "M006": 2300,
    "M007": 2200,
    "M009": 1250,
}

# M009 新接入仓储：平稳的 24h 小负荷（约 500 Wh/h 量级）。
M009_PROFILE = [
    420, 410, 400, 400, 410, 430, 470, 520, 560, 580, 590, 585,
    560, 555, 570, 585, 590, 575, 540, 500, 470, 450, 435, 425,
]
M009_WEEKEND_FACTOR = 0.95

# M008 门卫室（仅 2026-11 有表）：低负荷、夜间略高（值守/照明）。
M008_PROFILE = [
    55, 58, 60, 62, 60, 55, 45, 40, 42, 48, 52, 55,
    58, 55, 52, 50, 48, 52, 60, 68, 72, 70, 65, 60,
]
M008_WEEKEND_FACTOR = 0.90
M008_TARGET_KWH = 620

DEC_YEAR, DEC_MONTH, DEC_DAYS = 2026, 12, 31
NOV_YEAR, NOV_MONTH, NOV_DAYS = 2026, 11, 30


def build_month_rows(
    meter_id: str,
    profile: list[float],
    weekend_factor: float,
    target_kwh: float,
    year: int,
    month: int,
    days: int,
    seed: int,
) -> dict[str, int]:
    """Deterministic {hour_key: wh} for every hour of one month."""
    base_month_wh = sum(
        sum(profile) * (weekend_factor if datetime(year, month, d).weekday() >= 5 else 1.0)
        for d in range(1, days + 1)
    )
    scale = target_kwh * 1000.0 / base_month_wh
    rng = random.Random(seed)
    rows: dict[str, int] = {}
    for d in range(1, days + 1):
        day_factor = weekend_factor if datetime(year, month, d).weekday() >= 5 else 1.0
        for hour in range(24):
            ts = datetime(year, month, d, hour, 0, 0)
            noise = rng.uniform(0.94, 1.06)
            wh = int(round(profile[hour] * scale * day_factor * noise))
            rows[ts.strftime("%Y-%m-%d %H:%M:%S")] = max(wh, 0)
    return rows


def write_csv(path: Path, rows: list[tuple[str, str, str]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(HEADER)
        writer.writerows(rows)


def main() -> None:
    SAMPLE_DIR.mkdir(parents=True, exist_ok=True)

    # ---- December main sample: M001..M007 + M009 -----------------------
    dec_all: dict[str, dict[str, int]] = {}
    for meter_id in [f"M{i:03d}" for i in range(1, 8)]:
        dec_all[meter_id] = build_month_rows(
            meter_id,
            PROFILES[meter_id],
            WEEKEND_FACTOR[meter_id],
            DEC_TARGET_KWH[meter_id],
            DEC_YEAR, DEC_MONTH, DEC_DAYS,
            seed=20261201 + int(meter_id[1:]),
        )
    dec_all["M009"] = build_month_rows(
        "M009", M009_PROFILE, M009_WEEKEND_FACTOR, DEC_TARGET_KWH["M009"],
        DEC_YEAR, DEC_MONTH, DEC_DAYS, seed=20261209,
    )

    # Deliberate 缺报 scenarios: delete paired December hours.
    del dec_all["M002"]["2026-12-14 08:00:00"]
    del dec_all["M003"]["2026-12-08 14:00:00"]
    del dec_all["M005"]["2026-12-16 12:00:00"]
    # Explicit reported zero on a paired hour (must stay a 可比 row).
    dec_all["M006"]["2026-12-05 03:00:00"] = 0

    dec_rows: list[tuple[str, str, str]] = []
    dec_totals: dict[str, int] = {}
    for meter_id in sorted(dec_all):
        total = 0
        for hour_key, wh in sorted(dec_all[meter_id].items()):
            dec_rows.append((meter_id, hour_key, str(wh)))
            total += wh
        dec_totals[meter_id] = total

    dec_path = SAMPLE_DIR / "sample_readings_2026-12.csv"
    write_csv(dec_path, dec_rows)

    # ---- November-only M008 gatehouse ---------------------------------
    m008 = build_month_rows(
        "M008", M008_PROFILE, M008_WEEKEND_FACTOR, M008_TARGET_KWH,
        NOV_YEAR, NOV_MONTH, NOV_DAYS, seed=20261108,
    )
    m008_rows = [("M008", k, str(v)) for k, v in sorted(m008.items())]
    m008_path = SAMPLE_DIR / "extra_meter_m008_2026-11.csv"
    write_csv(m008_path, m008_rows)

    print(f"wrote {dec_path} ({len(dec_rows)} data rows)")
    for meter_id in sorted(dec_totals):
        print(f"  {meter_id}: {dec_totals[meter_id]/1000:8.2f} kWh (December)")
    print(f"  scenario gaps: M002 2026-12-14 08, M003 2026-12-08 14, "
          f"M005 2026-12-16 12 removed; M006 2026-12-05 03 = 0")
    print(f"wrote {m008_path} ({len(m008_rows)} data rows, "
          f"{sum(m008.values())/1000:.2f} kWh, November only)")


if __name__ == "__main__":
    main()
