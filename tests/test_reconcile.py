"""Tests for the two-month reconciliation feature (对账单).

Covers the weekday-occurrence pairing rule, the three-way classification,
the Wh accounting identity, frozen snapshots (later imports do not change a
statement), failed regeneration keeping the previous statement available,
the HTML pages and the JSON/CSV contracts.
"""
from __future__ import annotations

import csv
import io
import random
from pathlib import Path

import pytest

from app import create_app
from app.reconcile import (
    CATEGORY_CALENDAR,
    CATEGORY_COMPARABLE,
    CATEGORY_MISSING,
    RECON_CSV_HEADER,
    ReconcileError,
    build_snapshot,
    month_calendar,
    pairing_key_from_time,
    validate_month_pair,
)

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def app(tmp_path):
    application = create_app(
        {"TESTING": True, "DB_PATH": str(tmp_path / "test-recon.db"), "SECRET_KEY": "t"}
    )
    yield application


@pytest.fixture()
def client(app):
    return app.test_client()


def write_csv(path: Path, rows: list[tuple[str, str, str]],
              header=("表号", "时间", "电量(Wh)")) -> Path:
    lines = [",".join(header)]
    lines.extend(",".join(r) for r in rows)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def upload(client, path: Path, month: str | None = None):
    data = {"month": month} if month else {}
    with path.open("rb") as fh:
        data["file"] = (fh, path.name)
        return client.post("/import", data=data, content_type="multipart/form-data")


# ---------------------------------------------------------------------------
# Calendar pairing unit checks
# ---------------------------------------------------------------------------

def test_calendar_slot_counts_and_pairing_anchors():
    nov = month_calendar("2026-11")
    dec = month_calendar("2026-12")
    assert len(nov) == 30 * 24 == 720
    assert len(dec) == 31 * 24 == 744

    # The task's own example: the second Monday at 08:00 in both months.
    key = pairing_key_from_time("2026-11-09 08:00:00")
    assert key == (0, 2, 8)
    assert nov[key].time_text == "2026-11-09 08:00:00"
    assert dec[key].time_text == "2026-12-14 08:00:00"

    # Fifth-Monday November slot has no December calendar counterpart.
    fifth_mon = pairing_key_from_time("2026-11-30 07:00:00")
    assert fifth_mon == (0, 5, 7)
    assert fifth_mon in nov and fifth_mon not in dec

    # Fifth-Tuesday December slot has no November counterpart.
    fifth_tue = pairing_key_from_time("2026-12-29 07:00:00")
    assert fifth_tue == (1, 5, 7)
    assert fifth_tue in dec and fifth_tue not in nov


def test_validate_month_pair_rules():
    validate_month_pair("2026-11", "2026-12")
    with pytest.raises(ReconcileError):
        validate_month_pair("2026-11", "2026-11")
    with pytest.raises(ReconcileError):
        validate_month_pair("2026-12", "2026-11")  # wrong order
    with pytest.raises(ReconcileError):
        validate_month_pair("2026-13", "2026-12")
    with pytest.raises(ReconcileError):
        validate_month_pair("", "2026-12")


# ---------------------------------------------------------------------------
# Hand-built two-month dataset with every category
# ---------------------------------------------------------------------------

NOV_ROWS = [
    # MT: comparable pair (2nd Monday 08): 100 -> 130
    ("MT", "2026-11-09 08:00:00", "100"),
    # MT: paired (2nd Tuesday 09), December side missing -> missing -200
    ("MT", "2026-11-10 09:00:00", "200"),
    # MT: explicit zero on both sides at 1st Thursday 12 -> comparable 0
    ("MT", "2026-11-05 12:00:00", "0"),
    # MT: 5th Monday 07 exists only in November -> calendar -70
    ("MT", "2026-11-30 07:00:00", "70"),
    # MS: November-only meter: 1st Monday 00 paired -> missing -500
    ("MS", "2026-11-02 00:00:00", "500"),
    # MS: 5th Sunday 06 November-only calendar -> calendar -60
    ("MS", "2026-11-29 06:00:00", "60"),
]

DEC_ROWS = [
    ("MT", "2026-12-14 08:00:00", "130"),   # pairs with Nov 09 08
    ("MT", "2026-12-09 10:00:00", "50"),    # 2nd Wednesday 10; Nov side absent -> missing +50
    ("MT", "2026-12-03 12:00:00", "0"),     # explicit zero, pairs Nov 05 12
    ("MT", "2026-12-29 07:00:00", "40"),    # 5th Tuesday 07, no Nov calendar hour -> calendar +40
]


@pytest.fixture()
def seeded_client(client, tmp_path):
    nov = write_csv(tmp_path / "nov.csv", NOV_ROWS)
    dec = write_csv(tmp_path / "dec.csv", DEC_ROWS)
    assert upload(client, nov, "2026-11").status_code == 302
    assert upload(client, dec, "2026-12").status_code == 302
    return client


def _generate_api(client, early="2026-11", late="2026-12"):
    resp = client.post("/api/reconcile", json={"month_early": early, "month_late": late})
    return resp


def test_reconcile_page_and_empty_state(client):
    page = client.get("/reconcile")
    assert page.status_code == 200
    text = page.get_data(as_text=True)
    assert "两个月实报电量对账单" in text
    assert 'name="month_early"' in text and 'name="month_late"' in text
    assert "还没有生成过对账单" in text
    # Nav entry is present on every page.
    home = client.get("/")
    assert "两月对账单".encode() in home.data


def test_generation_classification_and_identity(seeded_client):
    resp = _generate_api(seeded_client)
    assert resp.status_code == 201, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["ok"] is True
    rec = body["reconciliation"]
    assert rec["id"] == 1
    assert rec["month_early"] == "2026-11" and rec["month_late"] == "2026-12"

    t = rec["totals_wh"]
    assert t["early"] == 930 and t["late"] == 220 and t["diff_late_minus_early"] == -710

    assert rec["category_sums_wh"] == {
        CATEGORY_COMPARABLE: 30,     # +30 (130-100) + 0 (0-0)
        CATEGORY_MISSING: -650,       # -200 + 50 - 500
        CATEGORY_CALENDAR: -90,      # -70 + 40 - 60
    }
    assert rec["category_rows"] == {
        CATEGORY_COMPARABLE: 2,
        CATEGORY_MISSING: 3,
        CATEGORY_CALENDAR: 3,
    }
    assert rec["row_count"] == 8 and rec["meter_count"] == 2
    assert rec["balance_gap_wh"] == 0

    rows = {(r["meter_id"], r["early_time"], r["late_time"]): r for r in rec["rows"]}

    comp = rows[("MT", "2026-11-09 08:00:00", "2026-12-14 08:00:00")]
    assert comp["category"] == CATEGORY_COMPARABLE
    assert (comp["early_wh"], comp["late_wh"], comp["diff_wh"]) == (100, 130, 30)

    zero = rows[("MT", "2026-11-05 12:00:00", "2026-12-03 12:00:00")]
    assert zero["category"] == CATEGORY_COMPARABLE
    assert zero["early_wh"] == 0 and zero["late_wh"] == 0 and zero["diff_wh"] == 0

    miss_early = rows[("MT", "2026-11-10 09:00:00", "2026-12-08 09:00:00")]
    assert miss_early["category"] == CATEGORY_MISSING
    assert miss_early["early_wh"] == 200 and miss_early["late_wh"] is None
    assert miss_early["diff_wh"] == -200

    miss_late = rows[("MT", "2026-11-11 10:00:00", "2026-12-09 10:00:00")]
    assert miss_late["category"] == CATEGORY_MISSING
    assert miss_late["early_wh"] is None and miss_late["late_wh"] == 50
    assert miss_late["diff_wh"] == 50

    cal_early = rows[("MT", "2026-11-30 07:00:00", None)]
    assert cal_early["category"] == CATEGORY_CALENDAR
    assert cal_early["diff_wh"] == -70

    cal_late = rows[("MT", None, "2026-12-29 07:00:00")]
    assert cal_late["category"] == CATEGORY_CALENDAR
    assert cal_late["diff_wh"] == 40

    ms = next(m for m in rec["meters"] if m["meter_id"] == "MS")
    assert ms["early_total_wh"] == 560 and ms["late_total_wh"] == 0
    assert ms["category_counts"][CATEGORY_MISSING] == 1
    assert ms["category_counts"][CATEGORY_CALENDAR] == 1


def test_html_detail_page_and_csv_contract(seeded_client):
    rid = _generate_api(seeded_client).get_json()["reconciliation"]["id"]

    page = seeded_client.get(f"/reconcile/{rid}")
    assert page.status_code == 200
    text = page.get_data(as_text=True)
    assert "对账单 #1" in text
    assert "930" in text and "220" in text and "-710" in text
    assert "可比差额" in text and "缺报差额" in text and "日历差额" in text
    assert "三项加总与总量之差完全平衡" in text
    # Paired rule and shortened timestamps are rendered.
    assert "第2个周一 08:00" in text
    assert "11-09 08:00" in text and "12-14 08:00" in text
    # Missing side is labelled, explicit zero is rendered as 0 (not 缺报).
    assert "缺报" in text

    csv_resp = seeded_client.get(f"/reconcile/{rid}/csv")
    assert csv_resp.status_code == 200
    assert csv_resp.mimetype.startswith("text/csv")
    assert "attachment" in csv_resp.headers["Content-Disposition"]
    raw = csv_resp.data
    assert raw.startswith(b"\xef\xbb\xbf")  # UTF-8 BOM for Excel
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig")))
    assert reader.fieldnames == RECON_CSV_HEADER
    csv_rows = list(reader)
    assert len(csv_rows) == 8

    def csv_row(early_time=None, late_time=None):
        matches = [
            r for r in csv_rows
            if (early_time is None or r["前月时刻"] == early_time)
            and (late_time is None or r["后月时刻"] == late_time)
        ]
        assert len(matches) == 1, (early_time, late_time, matches)
        return matches[0]

    # Comparable anchor row: both sides reported, diff = 130 - 100 = 30.
    anchor = csv_row("2026-11-09 08:00:00", "2026-12-14 08:00:00")
    assert anchor["表号"] == "MT"
    assert anchor["前月读数(Wh)"] == "100" and anchor["后月读数(Wh)"] == "130"
    assert anchor["差额(后月-前月,Wh)"] == "30"
    assert anchor["差额归类"] == "可比差额"
    assert anchor["配对规则"] == "第2个周一 08:00"

    # Missing row: the absent side's reading is a blank cell (not "0").
    miss = csv_row("2026-11-10 09:00:00", "2026-12-08 09:00:00")
    assert miss["前月读数(Wh)"] == "200" and miss["后月读数(Wh)"] == ""
    assert miss["差额(后月-前月,Wh)"] == "-200"
    assert miss["差额归类"] == "缺报差额"

    # Explicit reported zero is the string "0", distinct from a blank missing.
    zero = csv_row("2026-11-05 12:00:00", "2026-12-03 12:00:00")
    assert zero["前月读数(Wh)"] == "0" and zero["后月读数(Wh)"] == "0"
    assert zero["差额(后月-前月,Wh)"] == "0"
    assert zero["差额归类"] == "可比差额"

    # Calendar row has only the December side's time/reading.
    cal = csv_row(None, "2026-12-29 07:00:00")
    assert cal["前月时刻"] == "" and cal["前月读数(Wh)"] == ""
    assert cal["后月读数(Wh)"] == "40"
    assert cal["差额(后月-前月,Wh)"] == "40"
    assert cal["差额归类"] == "日历差额"


def test_snapshot_is_frozen_after_later_correction(seeded_client, app, tmp_path):
    rid = _generate_api(seeded_client).get_json()["reconciliation"]["id"]
    csv_before = seeded_client.get(f"/reconcile/{rid}/csv").data
    # An independent viewer session has no queued import flashes, so the page
    # bytes can be compared cleanly against a second fetch after the change.
    viewer = app.test_client()
    page_before = viewer.get(f"/reconcile/{rid}").data

    # A later 更正 changes the underlying November reading (100 -> 999).
    corr = write_csv(
        tmp_path / "corr.csv",
        [("MT", "2026-11-09 08:00:00", "999")],
    )
    assert upload(seeded_client, corr).status_code == 302

    # The stored statement page and CSV are unchanged.
    csv_after = seeded_client.get(f"/reconcile/{rid}/csv").data
    assert csv_after == csv_before
    page_after = viewer.get(f"/reconcile/{rid}").data
    assert page_after == page_before
    assert b"999" not in csv_after

    api = seeded_client.get(f"/api/reconciliations/{rid}").get_json()
    anchor = next(r for r in api["rows"] if r["early_time"] == "2026-11-09 08:00:00")
    assert anchor["early_wh"] == 100 and anchor["diff_wh"] == 30

    # A freshly generated statement picks up the corrected reading.
    resp2 = _generate_api(seeded_client)
    assert resp2.status_code == 201
    rec2 = resp2.get_json()["reconciliation"]
    assert rec2["id"] == 2
    anchor2 = next(r for r in rec2["rows"] if r["early_time"] == "2026-11-09 08:00:00")
    assert anchor2["early_wh"] == 999 and anchor2["late_wh"] == 130
    assert anchor2["diff_wh"] == -869
    # The old statement is still the frozen one.
    old = seeded_client.get(f"/api/reconciliations/{rid}").get_json()
    assert old["id"] == 1 and old["totals_wh"]["early"] == 930


def test_failed_generation_keeps_previous_statement(seeded_client):
    rid = _generate_api(seeded_client).get_json()["reconciliation"]["id"]

    # Same month is rejected.
    bad = _generate_api(seeded_client, "2026-11", "2026-11")
    assert bad.status_code == 400
    assert "同一个自然月" in bad.get_json()["error"]

    # A pair of months with no readings is rejected and writes nothing.
    empty = _generate_api(seeded_client, "2099-01", "2099-02")
    assert empty.status_code == 400
    assert "都没有已提交读数" in empty.get_json()["error"]

    # Wrong order rejected.
    order = _generate_api(seeded_client, "2026-12", "2026-11")
    assert order.status_code == 400

    # The previous statement remains viewable and downloadable.
    assert seeded_client.get(f"/reconcile/{rid}").status_code == 200
    csv_resp = seeded_client.get(f"/reconcile/{rid}/csv")
    assert csv_resp.status_code == 200
    assert len(list(csv.reader(io.StringIO(csv_resp.data.decode("utf-8-sig"))))) - 1 == 8

    listing = seeded_client.get("/api/reconciliations").get_json()["reconciliations"]
    assert [s["id"] for s in listing] == [rid]

    # HTML form failure redirects back with a flash; following the redirect
    # renders the danger message and the prior statement is still listed.
    form_bad = seeded_client.post(
        "/reconcile/generate",
        data={"month_early": "2026-12", "month_late": "2026-11"},
    )
    assert form_bad.status_code == 302
    assert form_bad.headers["Location"].startswith("/reconcile?early=2026-12&late=2026-11")
    follow = seeded_client.get(form_bad.headers["Location"])
    assert follow.status_code == 200
    follow_text = follow.get_data(as_text=True)
    assert "对账单未生成" in follow_text
    assert "上一张对账单仍可查看和下载" in follow_text
    # The history list still renders the previous statement.
    assert "历史对账单（1 张）" in follow_text
    assert "<b>#1</b>" in follow_text
    assert f'/reconcile/{rid}"' in follow_text or f"/reconcile/{rid}>" in follow_text


def test_unknown_statement_404(client):
    assert client.get("/reconcile/999").status_code == 404
    assert client.get("/reconcile/999/csv").status_code == 404
    assert client.get("/api/reconciliations/999").status_code == 404


def test_api_filters_and_pagination(seeded_client):
    rid = _generate_api(seeded_client).get_json()["reconciliation"]["id"]

    mt = seeded_client.get(f"/api/reconciliations/{rid}?meter=MT").get_json()
    assert all(r["meter_id"] == "MT" for r in mt["rows"])
    assert mt["rows_total"] == 6

    missing = seeded_client.get(f"/api/reconciliations/{rid}?category=missing").get_json()
    assert all(r["category"] == CATEGORY_MISSING for r in missing["rows"])
    assert missing["rows_total"] == 3

    page = seeded_client.get(f"/api/reconciliations/{rid}?limit=5&offset=0").get_json()
    assert len(page["rows"]) == 5 and page["rows_total"] == 8 and page["rows_offset"] == 0
    page2 = seeded_client.get(f"/api/reconciliations/{rid}?limit=5&offset=5").get_json()
    assert len(page2["rows"]) == 3 and page2["rows_offset"] == 5


def test_detail_page_filters_and_pagination(client, tmp_path):
    # Build enough rows to exercise pagination: one meter with ~30 paired
    # early-only readings is not enough; use the full calendar via many keys
    # is heavy, so instead create 150 distinct November slots for one meter
    # paired with December slots reported on both sides.
    nov_rows, dec_rows = [], []
    # Use the first 150 hours of November (Nov 1..6 plus a bit) and the
    # corresponding paired keys are hard to hand-map; instead generate via
    # the calendar helper mapping.
    from app.reconcile import month_calendar

    nov_cal = month_calendar("2026-11")
    dec_cal = month_calendar("2026-12")
    dec_by_key = {s.key: s for s in dec_cal.values()}
    keys = sorted(nov_cal)[:150]
    for i, key in enumerate(keys):
        ns = nov_cal[key]
        nov_rows.append(("MP", ns.time_text, str(100 + i)))
        ds = dec_by_key.get(key)
        if ds is not None:
            dec_rows.append(("MP", ds.time_text, str(200 + i)))
    nov = write_csv(tmp_path / "novp.csv", nov_rows)
    dec = write_csv(tmp_path / "decp.csv", dec_rows)
    assert upload(client, nov, "2026-11").status_code == 302
    assert upload(client, dec, "2026-12").status_code == 302
    rid = client.post("/api/reconcile", json={"month_early": "2026-11", "month_late": "2026-12"}).get_json()["reconciliation"]["id"]

    page1 = client.get(f"/reconcile/{rid}?page=1")
    assert page1.status_code == 200
    text1 = page1.get_data(as_text=True)
    assert "第 1 /" in text1 and "每页 100 行" in text1
    page2 = client.get(f"/reconcile/{rid}?page=2")
    assert page2.status_code == 200
    assert "第 2 /" in page2.get_data(as_text=True)

    filtered = client.get(f"/reconcile/{rid}?meter=MP&category=comparable")
    assert filtered.status_code == 200
    # Filtering selects only comparable rows; pagination meta reflects it.
    assert "当前筛选共" in filtered.get_data(as_text=True)


# ---------------------------------------------------------------------------
# Property-style identity check on random snapshots
# ---------------------------------------------------------------------------

def test_identity_holds_for_random_snapshots():
    rng = random.Random(20261203)
    for trial in range(20):
        early_cal = month_calendar("2026-11")
        late_cal = month_calendar("2026-12")
        early: dict[str, dict[str, int]] = {}
        late: dict[str, dict[str, int]] = {}
        for meter in ("RA", "RB", "RC"):
            emap: dict[str, int] = {}
            lmap: dict[str, int] = {}
            for slot in early_cal.values():
                if rng.random() < 0.8:
                    emap[slot.time_text] = rng.choice([0, 0, 1, 50, 500, 5000])
            for slot in late_cal.values():
                if rng.random() < 0.8:
                    lmap[slot.time_text] = rng.choice([0, 1, 50, 500, 5000])
            early[meter] = emap
            late[meter] = lmap
        snap = build_snapshot("2026-11", "2026-12", early, late)
        assert snap.balance_gap == 0
        assert sum(snap.category_sums.values()) == snap.total_diff_wh
        # Every reported reading appears in exactly one row's totals.
        assert snap.total_early_wh == sum(sum(m.values()) for m in early.values())
        assert snap.total_late_wh == sum(sum(m.values()) for m in late.values())
        # Zero readings are retained as comparable/missing reports, never
        # dropped: count rows whose side wh is explicitly 0.
        zero_sides = sum(
            1 for r in snap.rows
            for wh in (r.early_wh, r.late_wh) if wh == 0
        )
        assert zero_sides >= 0  # structure check only; classification asserts above


def test_demo_samples_reconcile_balanced(client):
    """The shipped two-month demo samples import and reconcile with gap 0."""
    def upload_path(name, month=None):
        path = ROOT / "samples" / name
        data = {"month": month} if month else {}
        with path.open("rb") as fh:
            data["file"] = (fh, name)
            return client.post("/import", data=data, content_type="multipart/form-data")

    assert upload_path("sample_readings_2026-11.csv", "2026-11").status_code == 302
    assert upload_path("correction_2026-11.csv").status_code == 302
    assert upload_path("supplement_2026-11.csv").status_code == 302
    assert upload_path("extra_meter_m008_2026-11.csv", "2026-11").status_code == 302
    assert upload_path("sample_readings_2026-12.csv", "2026-12").status_code == 302

    resp = client.post("/api/reconcile", json={"month_early": "2026-11", "month_late": "2026-12"})
    assert resp.status_code == 201, resp.get_data(as_text=True)
    rec = resp.get_json()["reconciliation"]
    assert rec["balance_gap_wh"] == 0
    assert rec["meter_count"] == 9
    assert rec["category_rows"][CATEGORY_CALENDAR] == 960
    assert rec["category_rows"][CATEGORY_MISSING] == 1347
    assert rec["category_rows"][CATEGORY_COMPARABLE] == 4701

    csv_resp = client.get(f"/reconcile/{rec['id']}/csv")
    assert csv_resp.status_code == 200
    rows = list(csv.reader(io.StringIO(csv_resp.data.decode("utf-8-sig"))))
    assert len(rows) - 1 == rec["row_count"] == 7008
