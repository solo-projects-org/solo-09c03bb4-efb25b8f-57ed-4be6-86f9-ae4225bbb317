"""Two-month reconciliation (对账单) engine.

Business rule (from the task):

* The operator picks an earlier and a later natural month.
* For every meter, each Beijing hour of a month is identified by the pairing
  key ``(weekday, occurrence-of-that-weekday-in-the-month, hour-of-day)``;
  e.g. the second Monday 08:00 in 2026-11 (2026-11-09 08:00) pairs with the
  second Monday 08:00 in 2026-12 (2026-12-14 08:00).
* A paired slot with readings on both sides is a **comparable** row
  (可比差额).
* A slot whose calendar hour exists in both months but was reported on only
  one side is a **missing-report** row (缺报差额).  An explicit ``0`` Wh
  reading IS a report; only a absent row counts as missing.
* A slot whose ``(weekday, nth occurrence)`` has no counterpart in the other
  month's calendar (e.g. a fifth Monday that a 4-Monday month lacks) with a
  reading is a **calendar** row (日历差额).
* Slots with no reading on either side are not listed at all.

Every row difference is ``late_wh - early_wh`` with a missing side treated as
0 for the arithmetic (the reading itself is still displayed as blank).  Since
every effective reading belongs to exactly one row,

    sum(all row diffs) == total(late readings) - total(early readings)

and therefore ``可比差额合计 + 缺报差额合计 + 日历差额合计`` equals the
difference of the two months' reported totals exactly (integer Wh).

Each generated statement is frozen: its rows are copied into ``recon_rows``
at generation time, so later CSV imports (补报/更正) never change a viewed or
downloaded statement.  A failed generation only computes in memory and
writes nothing; the previous statement stays available.
"""
from __future__ import annotations

import csv
import io
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .config import BEIJING_TZ, MONTH_RE

CATEGORY_COMPARABLE = "comparable"
CATEGORY_MISSING = "missing"
CATEGORY_CALENDAR = "calendar"

CATEGORY_LABELS: dict[str, str] = {
    CATEGORY_COMPARABLE: "可比差额",
    CATEGORY_MISSING: "缺报差额",
    CATEGORY_CALENDAR: "日历差额",
}
CATEGORY_ORDER = (CATEGORY_COMPARABLE, CATEGORY_MISSING, CATEGORY_CALENDAR)

WEEKDAY_CN = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]

_MONTH_RE = re.compile(MONTH_RE)
_HOUR_KEY_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2}):(\d{2})$")


class ReconcileError(ValueError):
    """The reconciliation request cannot be built (bad selection / no data)."""


# ---------------------------------------------------------------------------
# Calendar pairing
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class CalendarSlot:
    key: tuple[int, int, int]          # (weekday Mon=0..Sun=6, nth occurrence, hour)
    time_text: str                     # 'YYYY-MM-DD HH:MM:SS' Beijing wall time
    weekday: int
    occurrence: int
    hour: int

    @property
    def key_text(self) -> str:
        return f"{self.weekday}-{self.occurrence}-{self.hour:02d}"

    @property
    def rule_text(self) -> str:
        return f"第{self.occurrence}个{WEEKDAY_CN[self.weekday]} {self.hour:02d}:00"


def month_parts(month: str) -> tuple[int, int]:
    match = _MONTH_RE.match(month or "")
    if not match:
        raise ReconcileError(f"月份格式应为 YYYY-MM，收到：{month!r}")
    return int(month[:4]), int(month[5:7])


def validate_month_pair(early: str, late: str) -> None:
    """Validate the two selected natural months and their ordering."""
    if not _MONTH_RE.match(early or ""):
        raise ReconcileError(f"前月格式应为 YYYY-MM，收到：{early!r}")
    if not _MONTH_RE.match(late or ""):
        raise ReconcileError(f"后月格式应为 YYYY-MM，收到：{late!r}")
    if early == late:
        raise ReconcileError("前月与后月不能是同一个自然月，请选择两个不同的月份")
    if early > late:
        raise ReconcileError(
            f"前月必须早于后月（{early} 晚于 {late}）；请把较早的月份放在“前月”"
        )


def month_calendar(month: str) -> dict[tuple[int, int, int], CalendarSlot]:
    """All integer-hour slots of a natural month keyed by the pairing key."""
    import calendar as _calendar

    year, mon = month_parts(month)
    days = _calendar.monthrange(year, mon)[1]
    slots: dict[tuple[int, int, int], CalendarSlot] = {}
    for day in range(1, days + 1):
        # datetime.weekday(): Monday=0 ... Sunday=6.
        weekday = datetime(year, mon, day).weekday()
        occurrence = (day - 1) // 7 + 1
        for hour in range(24):
            dt = datetime(year, mon, day, hour, 0, 0)
            key = (weekday, occurrence, hour)
            slots[key] = CalendarSlot(
                key=key,
                time_text=dt.strftime("%Y-%m-%d %H:%M:%S"),
                weekday=weekday,
                occurrence=occurrence,
                hour=hour,
            )
    return slots


def pairing_key_from_time(time_text: str) -> tuple[int, int, int]:
    """Pairing key of a stored reading timestamp ('YYYY-MM-DD HH:MM:SS')."""
    match = _HOUR_KEY_RE.match(time_text.strip())
    if not match:
        # Stored keys are always canonical; fall back to fromisoformat.
        dt = datetime.fromisoformat(time_text.replace("/", "-"))
        if dt.tzinfo is not None:
            dt = dt.astimezone(BEIJING_TZ).replace(tzinfo=None)
        return (dt.weekday(), (dt.day - 1) // 7 + 1, dt.hour)
    year, mon, day, hour = (int(match.group(i)) for i in range(1, 5))
    weekday = datetime(year, mon, day).weekday()
    occurrence = (day - 1) // 7 + 1
    return (weekday, occurrence, hour)


def now_beijing_text() -> str:
    return datetime.now(BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------------------
# Snapshot model
# ---------------------------------------------------------------------------

@dataclass
class ReconRow:
    meter_id: str
    weekday: int
    occurrence: int
    hour: int
    category: str
    early_time: str | None
    late_time: str | None
    early_wh: int | None       # None = no report; 0 = an explicit zero reading
    late_wh: int | None
    diff_wh: int               # late(or 0) - early(or 0)
    sort_ts: str               # ordering timestamp (early calendar slot preferred)

    @property
    def rule_text(self) -> str:
        return f"第{self.occurrence}个{WEEKDAY_CN[self.weekday]} {self.hour:02d}:00"

    @property
    def category_label(self) -> str:
        return CATEGORY_LABELS[self.category]

    def to_dict(self) -> dict[str, Any]:
        return {
            "meter_id": self.meter_id,
            "pair_rule": self.rule_text,
            "weekday": self.weekday,
            "weekday_cn": WEEKDAY_CN[self.weekday],
            "occurrence": self.occurrence,
            "hour": self.hour,
            "category": self.category,
            "category_label": self.category_label,
            "early_time": self.early_time,
            "late_time": self.late_time,
            "early_wh": self.early_wh,
            "late_wh": self.late_wh,
            "diff_wh": self.diff_wh,
        }


@dataclass
class MeterReconSummary:
    meter_id: str
    early_total_wh: int = 0
    late_total_wh: int = 0
    diff_wh: int = 0
    row_count: int = 0
    early_reported_hours: int = 0
    late_reported_hours: int = 0
    category_counts: dict[str, int] = field(
        default_factory=lambda: {c: 0 for c in CATEGORY_ORDER}
    )
    category_sums: dict[str, int] = field(
        default_factory=lambda: {c: 0 for c in CATEGORY_ORDER}
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "meter_id": self.meter_id,
            "early_total_wh": self.early_total_wh,
            "late_total_wh": self.late_total_wh,
            "diff_wh": self.diff_wh,
            "row_count": self.row_count,
            "early_reported_hours": self.early_reported_hours,
            "late_reported_hours": self.late_reported_hours,
            "category_counts": dict(self.category_counts),
            "category_sums": dict(self.category_sums),
        }


@dataclass
class ReconSnapshot:
    early_month: str
    late_month: str
    rows: list[ReconRow]
    meters: list[MeterReconSummary]
    total_early_wh: int
    total_late_wh: int
    total_diff_wh: int
    category_counts: dict[str, int]
    category_sums: dict[str, int]
    source_reading_rows: int

    @property
    def balance_gap(self) -> int:
        """Should be 0: sum of the three category diffs vs reported-total diff."""
        return sum(self.category_sums.values()) - self.total_diff_wh


# ---------------------------------------------------------------------------
# Reading snapshot + pairing build (pure apart from the single read query)
# ---------------------------------------------------------------------------

def load_two_month_readings(
    conn: sqlite3.Connection, early_month: str, late_month: str
) -> tuple[dict[str, dict[str, int]], dict[str, dict[str, int]], list[str]]:
    """One read-only query for both months -> {month: {meter: {time: wh}}}.

    A single SELECT gives one consistent snapshot of the committed readings at
    generation time; the statement then freezes the computed rows.
    """
    rows = conn.execute(
        """
        SELECT meter_id, hour_start, wh, month
          FROM readings
         WHERE month IN (?, ?)
         ORDER BY meter_id ASC, hour_start ASC
        """,
        (early_month, late_month),
    ).fetchall()
    by_month: dict[str, dict[str, dict[str, int]]] = {
        early_month: {},
        late_month: {},
    }
    meters: set[str] = set()
    for row in rows:
        month = row["month"]
        if month not in by_month:  # defensive: month column should match
            continue
        meter_map = by_month[month]
        meter_map.setdefault(row["meter_id"], {})[row["hour_start"]] = int(row["wh"])
        meters.add(row["meter_id"])
    return by_month[early_month], by_month[late_month], sorted(meters)


def _readings_by_key(
    readings: dict[str, int],
) -> dict[tuple[int, int, int], tuple[str, int]]:
    out: dict[tuple[int, int, int], tuple[str, int]] = {}
    for time_text, wh in readings.items():
        out[pairing_key_from_time(time_text)] = (time_text, wh)
    return out


def build_snapshot(
    early_month: str,
    late_month: str,
    early_readings: dict[str, dict[str, int]],
    late_readings: dict[str, dict[str, int]],
    meter_ids: list[str] | None = None,
) -> ReconSnapshot:
    """Pair every meter's readings by weekday-occurrence + hour and classify."""
    validate_month_pair(early_month, late_month)
    cal_early = month_calendar(early_month)
    cal_late = month_calendar(late_month)

    if meter_ids is None:
        meter_ids = sorted(set(early_readings) | set(late_readings))

    rows: list[ReconRow] = []
    meter_summaries: list[MeterReconSummary] = []

    total_early = sum(sum(v.values()) for v in early_readings.values())
    total_late = sum(sum(v.values()) for v in late_readings.values())
    source_reading_rows = (
        sum(len(m) for m in early_readings.values())
        + sum(len(m) for m in late_readings.values())
    )

    cat_counts = {c: 0 for c in CATEGORY_ORDER}
    cat_sums = {c: 0 for c in CATEGORY_ORDER}

    for meter_id in meter_ids:
        e_map = early_readings.get(meter_id, {})
        l_map = late_readings.get(meter_id, {})
        e_by_key = _readings_by_key(e_map)
        l_by_key = _readings_by_key(l_map)

        summary = MeterReconSummary(
            meter_id=meter_id,
            early_total_wh=sum(e_map.values()),
            late_total_wh=sum(l_map.values()),
            early_reported_hours=len(e_map),
            late_reported_hours=len(l_map),
        )

        # Calendar keys of both months plus any reading key (defensive).
        all_keys = set(cal_early) | set(cal_late) | set(e_by_key) | set(l_by_key)

        meter_rows: list[ReconRow] = []
        for key in all_keys:
            slot_e = cal_early.get(key)
            slot_l = cal_late.get(key)
            e_rec = e_by_key.get(key)
            l_rec = l_by_key.get(key)

            # 两边都没报：不列。
            if e_rec is None and l_rec is None:
                continue

            e_wh = e_rec[1] if e_rec is not None else None
            l_wh = l_rec[1] if l_rec is not None else None

            if slot_e is not None and slot_l is not None:
                if e_wh is not None and l_wh is not None:
                    category = CATEGORY_COMPARABLE
                else:
                    category = CATEGORY_MISSING
            else:
                # The pairing key has no corresponding calendar hour in the
                # other month (e.g. a 5th weekday that month does not have).
                category = CATEGORY_CALENDAR

            diff_wh = (l_wh if l_wh is not None else 0) - (
                e_wh if e_wh is not None else 0
            )
            early_time = slot_e.time_text if slot_e is not None else (
                e_rec[0] if e_rec is not None else None
            )
            late_time = slot_l.time_text if slot_l is not None else (
                l_rec[0] if l_rec is not None else None
            )
            sort_ts = early_time or late_time or ""

            row = ReconRow(
                meter_id=meter_id,
                weekday=key[0],
                occurrence=key[1],
                hour=key[2],
                category=category,
                early_time=early_time,
                late_time=late_time,
                early_wh=e_wh,
                late_wh=l_wh,
                diff_wh=diff_wh,
                sort_ts=sort_ts,
            )
            meter_rows.append(row)

            summary.row_count += 1
            summary.category_counts[category] += 1
            summary.category_sums[category] += diff_wh
            cat_counts[category] += 1
            cat_sums[category] += diff_wh

        # Chronological order within the meter by the earlier-month slot
        # (late-only calendar extras carry their late timestamp).
        meter_rows.sort(key=lambda r: r.sort_ts)
        rows.extend(meter_rows)

        summary.diff_wh = summary.late_total_wh - summary.early_total_wh
        # Per-meter identity guard (kept as an assertion-free sanity value).
        meter_summaries.append(summary)

    rows.sort(key=lambda r: (r.meter_id, r.sort_ts, r.hour))

    snapshot = ReconSnapshot(
        early_month=early_month,
        late_month=late_month,
        rows=rows,
        meters=meter_summaries,
        total_early_wh=total_early,
        total_late_wh=total_late,
        total_diff_wh=total_late - total_early,
        category_counts=cat_counts,
        category_sums=cat_sums,
        source_reading_rows=source_reading_rows,
    )
    # The accounting identity is guaranteed by construction; surface it as
    # data so the UI/tests can audit the frozen statement.
    if snapshot.balance_gap != 0:  # pragma: no cover - defensive
        raise ReconcileError(f"对账差额平衡校验失败，缺口 {snapshot.balance_gap} Wh")
    return snapshot


# ---------------------------------------------------------------------------
# Persistence (frozen statements)
# ---------------------------------------------------------------------------

_INSERT_HEADER = """
INSERT INTO reconciliations (
    month_early, month_late, created_at, status, row_count, meter_count,
    total_early_wh, total_late_wh, total_diff_wh,
    comparable_sum_wh, missing_sum_wh, calendar_sum_wh,
    comparable_rows, missing_rows, calendar_rows, source_reading_rows
) VALUES (?, ?, ?, 'ready', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

_INSERT_ROW = """
INSERT INTO recon_rows (
    recon_id, meter_id, weekday, occurrence, hour, category,
    early_time, late_time, early_wh, late_wh, diff_wh, sort_order
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def create_reconciliation(
    conn: sqlite3.Connection, early_month: str, late_month: str, now_text: str | None = None
) -> int:
    """Compute a snapshot from current readings and freeze it in one tx.

    Raises ReconcileError (without writing anything) when the pair is invalid
    or both months have no readings.
    """
    validate_month_pair(early_month, late_month)
    early_readings, late_readings, meter_ids = load_two_month_readings(
        conn, early_month, late_month
    )
    snapshot = build_snapshot(
        early_month, late_month, early_readings, late_readings, meter_ids
    )
    if snapshot.source_reading_rows == 0:
        raise ReconcileError(
            f"{early_month} 与 {late_month} 都没有已提交读数，无法生成对账单；"
            "请先导入这两个自然月的抄表 CSV"
        )

    now_text = now_text or now_beijing_text()
    with conn:
        cur = conn.execute(
            _INSERT_HEADER,
            (
                early_month,
                late_month,
                now_text,
                len(snapshot.rows),
                len(snapshot.meters),
                snapshot.total_early_wh,
                snapshot.total_late_wh,
                snapshot.total_diff_wh,
                snapshot.category_sums[CATEGORY_COMPARABLE],
                snapshot.category_sums[CATEGORY_MISSING],
                snapshot.category_sums[CATEGORY_CALENDAR],
                snapshot.category_counts[CATEGORY_COMPARABLE],
                snapshot.category_counts[CATEGORY_MISSING],
                snapshot.category_counts[CATEGORY_CALENDAR],
                snapshot.source_reading_rows,
            ),
        )
        recon_id = int(cur.lastrowid)
        conn.executemany(
            _INSERT_ROW,
            [
                (
                    recon_id,
                    row.meter_id,
                    row.weekday,
                    row.occurrence,
                    row.hour,
                    row.category,
                    row.early_time,
                    row.late_time,
                    row.early_wh,
                    row.late_wh,
                    row.diff_wh,
                    order,
                )
                for order, row in enumerate(snapshot.rows)
            ],
        )
    return recon_id


def _row_from_db(row: sqlite3.Row) -> ReconRow:
    return ReconRow(
        meter_id=row["meter_id"],
        weekday=int(row["weekday"]),
        occurrence=int(row["occurrence"]),
        hour=int(row["hour"]),
        category=row["category"],
        early_time=row["early_time"],
        late_time=row["late_time"],
        early_wh=row["early_wh"],
        late_wh=row["late_wh"],
        diff_wh=int(row["diff_wh"]),
        sort_ts=row["early_time"] or row["late_time"] or "",
    )


def summarize_stored_rows(rows: list[ReconRow]) -> list[MeterReconSummary]:
    """Recompute per-meter aggregates from a frozen row set."""
    summaries: dict[str, MeterReconSummary] = {}
    for row in rows:
        summary = summaries.get(row.meter_id)
        if summary is None:
            summary = MeterReconSummary(meter_id=row.meter_id)
            summaries[row.meter_id] = summary
        summary.row_count += 1
        summary.category_counts[row.category] += 1
        summary.category_sums[row.category] += row.diff_wh
        if row.early_wh is not None:
            summary.early_total_wh += row.early_wh
            summary.early_reported_hours += 1
        if row.late_wh is not None:
            summary.late_total_wh += row.late_wh
            summary.late_reported_hours += 1
    for summary in summaries.values():
        summary.diff_wh = summary.late_total_wh - summary.early_total_wh
    return [summaries[m] for m in sorted(summaries)]


def list_reconciliations(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM reconciliations ORDER BY id DESC"
    ).fetchall()


def get_reconciliation(conn: sqlite3.Connection, recon_id: int) -> dict[str, Any] | None:
    header = conn.execute(
        "SELECT * FROM reconciliations WHERE id = ?", (recon_id,)
    ).fetchone()
    if header is None:
        return None
    rows = [
        _row_from_db(r)
        for r in conn.execute(
            "SELECT * FROM recon_rows WHERE recon_id = ? ORDER BY sort_order, id",
            (recon_id,),
        )
    ]
    return {"header": header, "rows": rows, "meters": summarize_stored_rows(rows)}


# ---------------------------------------------------------------------------
# CSV download (always rendered from the frozen snapshot rows)
# ---------------------------------------------------------------------------

RECON_CSV_HEADER = [
    "表号",
    "配对规则",
    "配对星期",
    "当月第几次出现",
    "整点",
    "前月时刻",
    "前月读数(Wh)",
    "后月时刻",
    "后月读数(Wh)",
    "差额(后月-前月,Wh)",
    "差额归类",
]


def _csv_text(value: str) -> str:
    """Escape externally supplied text for safe opening in spreadsheets.

    Meter ids come from uploaded CSVs and the export is opened by meter
    readers in Excel; a leading ``= + - @`` (or tab/CR) could otherwise be
    interpreted as a formula.  System-generated columns never need this.
    """
    if value and value[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def render_recon_csv(rows: list[ReconRow]) -> str:
    """Render the hourly follow-up CSV. Missing readings are blank; an
    explicit reported zero is rendered as ``0``."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(RECON_CSV_HEADER)
    for row in rows:
        writer.writerow(
            [
                _csv_text(row.meter_id),
                row.rule_text,
                WEEKDAY_CN[row.weekday],
                row.occurrence,
                f"{row.hour:02d}:00",
                row.early_time or "",
                "" if row.early_wh is None else row.early_wh,
                row.late_time or "",
                "" if row.late_wh is None else row.late_wh,
                row.diff_wh,
                row.category_label,
            ]
        )
    return buf.getvalue()


def serialize_statement(data: dict[str, Any], row_offset: int = 0, row_limit: int | None = None) -> dict[str, Any]:
    header = data["header"]
    rows = data["rows"]
    if row_limit is not None:
        page_rows = rows[row_offset : row_offset + row_limit]
    else:
        page_rows = rows
    return {
        "id": header["id"],
        "month_early": header["month_early"],
        "month_late": header["month_late"],
        "created_at": header["created_at"],
        "status": header["status"],
        "row_count": header["row_count"],
        "meter_count": header["meter_count"],
        "totals_wh": {
            "early": header["total_early_wh"],
            "late": header["total_late_wh"],
            "diff_late_minus_early": header["total_diff_wh"],
        },
        "category_sums_wh": {
            CATEGORY_COMPARABLE: header["comparable_sum_wh"],
            CATEGORY_MISSING: header["missing_sum_wh"],
            CATEGORY_CALENDAR: header["calendar_sum_wh"],
        },
        "category_rows": {
            CATEGORY_COMPARABLE: header["comparable_rows"],
            CATEGORY_MISSING: header["missing_rows"],
            CATEGORY_CALENDAR: header["calendar_rows"],
        },
        "balance_gap_wh": (
            header["comparable_sum_wh"]
            + header["missing_sum_wh"]
            + header["calendar_sum_wh"]
            - header["total_diff_wh"]
        ),
        "source_reading_rows": header["source_reading_rows"],
        "meters": [m.to_dict() for m in data["meters"]],
        "rows_total": len(rows),
        "rows_offset": row_offset,
        "rows": [r.to_dict() for r in page_rows],
    }
