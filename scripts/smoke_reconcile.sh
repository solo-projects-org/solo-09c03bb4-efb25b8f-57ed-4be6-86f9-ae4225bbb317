#!/usr/bin/env bash
# End-to-end smoke test for the two-month reconciliation feature against a
# RUNNING server (same app as the Docker Compose service).
#
# Usage: BASE_URL=http://127.0.0.1:8000 bash scripts/smoke_reconcile.sh
#
# It imports the shipped 2026-11/2026-12 demo samples (including the normal
# correction + supplement flow), generates a frozen statement, verifies the
# three-category accounting identity from the downloaded CSV, proves the
# snapshot stays fixed after a later correction, proves a failed regeneration
# leaves the previous statement available, and checks regeneration creates a
# new snapshot.
set -u

BASE="${BASE_URL:-http://127.0.0.1:8000}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SAMPLES="$ROOT/samples"
TMP="$(mktemp -d)"
FAIL=0

ok()  { echo "  PASS: $*"; }
bad() { echo "  FAIL: $*"; FAIL=1; }
section() { echo; echo "=================================================="; echo "== $*"; echo "=================================================="; }

curl() { command curl -sS "$@"; }

section "1. healthz + reconciliation page (fresh DB)"
code=$(command curl -s -o "$TMP/health.json" -w "%{http_code}" "$BASE/healthz")
[ "$code" = "200" ] && ok "healthz 200" || bad "healthz HTTP $code"

code=$(command curl -s -o "$TMP/recon0.html" -w "%{http_code}" "$BASE/reconcile")
[ "$code" = "200" ] && ok "/reconcile 200" || bad "/reconcile HTTP $code"
grep -q "两个月实报电量对账单" "$TMP/recon0.html" && ok "generation form rendered" || bad "form missing"
grep -q 'name="month_early"' "$TMP/recon0.html" && grep -q 'name="month_late"' "$TMP/recon0.html" \
  && ok "two month pickers present" || bad "month inputs missing"

section "2. download the new demo samples through the whitelisted route"
code=$(command curl -s -D "$TMP/dec.hdr" -o "$TMP/dec.csv" -w "%{http_code}" \
  "$BASE/samples/sample_readings_2026-12.csv")
[ "$code" = "200" ] && [ "$(wc -l < "$TMP/dec.csv")" -eq 5950 ] \
  && ok "December sample 200 with 5949 data rows" || bad "December sample HTTP $code lines=$(wc -l < "$TMP/dec.csv" 2>/dev/null)"
code=$(command curl -s -o "$TMP/m008.csv" -w "%{http_code}" \
  "$BASE/samples/extra_meter_m008_2026-11.csv")
[ "$code" = "200" ] && [ "$(wc -l < "$TMP/m008.csv")" -eq 721 ] \
  && ok "M008 sample 200 with 720 data rows" || bad "M008 sample HTTP $code"

section "3. import November main + correction + supplement + M008 + December"
import_ok=1
for spec in \
  "sample_readings_2026-11.csv|2026-11" \
  "correction_2026-11.csv|" \
  "supplement_2026-11.csv|" \
  "extra_meter_m008_2026-11.csv|2026-11" \
  "sample_readings_2026-12.csv|2026-12"; do
  file="${spec%%|*}"; month="${spec##*|}"
  if [ -n "$month" ]; then
    code=$(command curl -s -o /dev/null -w "%{http_code}" \
      -F "file=@$SAMPLES/$file" -F "month=$month" "$BASE/import")
  else
    code=$(command curl -s -o /dev/null -w "%{http_code}" \
      -F "file=@$SAMPLES/$file" "$BASE/import")
  fi
  echo "  import $file -> HTTP $code"
  [ "$code" = "302" ] || import_ok=0
done
[ "$import_ok" = "1" ] && ok "all five demo imports redirect (PRG)" || bad "one or more imports failed"

section "4. generate statement #1 via the HTML form"
loc=$(command curl -s -o /dev/null -w "%{redirect_url}" \
  --data "month_early=2026-11&month_late=2026-12" "$BASE/reconcile/generate")
echo "  redirect -> $loc"
RID=$(printf '%s' "$loc" | grep -oE '/reconcile/[0-9]+' | head -1 | grep -oE '[0-9]+')
[ -n "$RID" ] && ok "created statement id=$RID" || bad "no statement id in redirect: $loc"

code=$(command curl -s -o "$TMP/detail1.html" -w "%{http_code}" "$BASE/reconcile/$RID")
[ "$code" = "200" ] && ok "detail page 200" || bad "detail HTTP $code"
grep -q "对账单 #$RID" "$TMP/detail1.html" && ok "detail shows statement number" || bad "statement number missing"
grep -q "三项加总与总量之差完全平衡" "$TMP/detail1.html" && ok "balance identity shown as balanced" || bad "balance badge missing"
# The default page only shows the first 100 rows; open the single M002 missing
# anchor row via the meter+category filter to check the pairing rule rendering.
command curl -s "$BASE/reconcile/$RID?meter=M002&category=missing" -o "$TMP/detail_m002.html"
grep -q "第2个周一 08:00" "$TMP/detail_m002.html" \
  && grep -q "11-09 08:00" "$TMP/detail_m002.html" && grep -q "12-14 08:00" "$TMP/detail_m002.html" \
  && ok "pairing rule + both paired times rendered" || bad "pairing rule/times missing"
grep -q "🔒 本单已冻结" "$TMP/detail1.html" && ok "frozen-snapshot badge shown" || bad "freeze badge missing"
grep -q "第 1 / 71 页" "$TMP/detail1.html" && ok "hourly table paginated (7008 rows / 100 per page)" || bad "pagination meta missing"

section "5. API snapshot contract + category totals"
command curl -s "$BASE/api/reconciliations/$RID" -o "$TMP/api1.json"
python3 - "$TMP/api1.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
assert d["id"] == 1 or d["id"] > 0
t = d["totals_wh"]; cs = d["category_sums_wh"]; cr = d["category_rows"]
print(f"  early={t['early']} late={t['late']} diff={t['diff_late_minus_early']} gap={d['balance_gap_wh']}")
print(f"  category sums={cs} rows={cr} row_count={d['row_count']} meters={d['meter_count']}")
assert d["balance_gap_wh"] == 0
assert cs["comparable"] + cs["missing"] + cs["calendar"] == t["diff_late_minus_early"]
assert cr == {"comparable": 4701, "missing": 1347, "calendar": 960}, cr
assert d["row_count"] == 7008 and d["meter_count"] == 9
print("  PASS: API totals, three-way identity and demo category counts")
PY
[ $? -eq 0 ] && ok "API identity + counts" || bad "API contract"

section "6. download the hourly CSV and verify contents"
code=$(command curl -s -D "$TMP/csv1.hdr" -o "$TMP/recon1.csv" -w "%{http_code}" \
  "$BASE/reconcile/$RID/csv")
[ "$code" = "200" ] && ok "CSV download 200" || bad "CSV HTTP $code"
grep -qi "content-disposition: attachment" "$TMP/csv1.hdr" && ok "attachment header" || bad "download header"
python3 - "$TMP/recon1.csv" "$TMP/api1.json" <<'PY'
import csv, io, json, sys
raw = open(sys.argv[1], "rb").read()
assert raw.startswith(b"\xef\xbb\xbf"), "missing UTF-8 BOM"
rows = list(csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))))
api = json.load(open(sys.argv[2], encoding="utf-8"))
expected_header = [
    "表号","配对规则","配对星期","当月第几次出现","整点","前月时刻","前月读数(Wh)",
    "后月时刻","后月读数(Wh)","差额(后月-前月,Wh)","差额归类"]
assert list(rows[0].keys()) == expected_header, list(rows[0].keys())
assert len(rows) == 7008, len(rows)
from collections import Counter
cats = Counter(r["差额归类"] for r in rows)
print("  CSV category counts:", dict(cats))
assert cats["可比差额"] == 4701 and cats["缺报差额"] == 1347 and cats["日历差额"] == 960
sums = {"可比差额": 0, "缺报差额": 0, "日历差额": 0}
for r in rows:
    sums[r["差额归类"]] += int(r["差额(后月-前月,Wh)"])
print("  CSV category sums:", sums)
assert sums["可比差额"] == api["category_sums_wh"]["comparable"]
assert sums["缺报差额"] == api["category_sums_wh"]["missing"]
assert sums["日历差额"] == api["category_sums_wh"]["calendar"]
assert sum(int(r["差额(后月-前月,Wh)"]) for r in rows) == api["totals_wh"]["diff_late_minus_early"]

def one(**kw):
    m = [r for r in rows if all(r[k] == v for k, v in kw.items())]
    assert len(m) == 1, (kw, len(m))
    return m[0]
# Deliberate December gap: M002 second-Monday 08, late side blank -> 缺报
r = one(表号="M002", **{"前月时刻": "2026-11-09 08:00:00", "后月时刻": "2026-12-14 08:00:00"})
assert r["前月读数(Wh)"] == "3123" and r["后月读数(Wh)"] == "" and r["差额(后月-前月,Wh)"] == "-3123"
assert r["差额归类"] == "缺报差额"
# Explicit zero on the December side stays a comparable row with 0.
r = one(表号="M006", **{"前月时刻": "2026-11-07 03:00:00", "后月时刻": "2026-12-05 03:00:00"})
assert r["前月读数(Wh)"] == "5062" and r["后月读数(Wh)"] == "0" and r["差额(后月-前月,Wh)"] == "-5062"
assert r["差额归类"] == "可比差额"
# November-only M008: 720 rows, all missing/calendar; December-only M009: 744.
m8 = [r for r in rows if r["表号"] == "M008"]; m9 = [r for r in rows if r["表号"] == "M009"]
assert len(m8) == 720 and Counter(r["差额归类"] for r in m8) == {"缺报差额": 672, "日历差额": 48}
assert len(m9) == 744 and Counter(r["差额归类"] for r in m9) == {"缺报差额": 672, "日历差额": 72}
print("  PASS: CSV columns, identity, anchors, zero-vs-blank, one-sided meters")
PY
[ $? -eq 0 ] && ok "CSV content + accounting identity" || bad "CSV verification"

CSV_HASH_1=$(sha256sum "$TMP/recon1.csv" | awk '{print $1}')
echo "  recon1 csv sha256=$CSV_HASH_1"

section "7. page filters (meter + category)"
code=$(command curl -s -o "$TMP/filter.html" -w "%{http_code}" \
  "$BASE/reconcile/$RID?meter=M008&category=missing")
[ "$code" = "200" ] && grep -q "当前筛选共 <b>672</b>" "$TMP/filter.html" \
  && ok "M008+缺报 filter shows 672 rows" || bad "filter page"

section "8. later correction must NOT change statement #$RID"
cat > "$TMP/corr_after.csv" <<'CSV'
表号,时间,电量(Wh)
M001,2026-11-03 09:00:00,7777
CSV
code=$(command curl -s -o /dev/null -w "%{http_code}" \
  -F "file=@$TMP/corr_after.csv" "$BASE/import")
[ "$code" = "302" ] && ok "post-statement correction imported (302)" || bad "correction import $code"

command curl -s "$BASE/reconcile/$RID/csv" -o "$TMP/recon1b.csv"
CSV_HASH_1B=$(sha256sum "$TMP/recon1b.csv" | awk '{print $1}')
[ "$CSV_HASH_1" = "$CSV_HASH_1B" ] && ok "download CSV byte-identical after later correction" \
  || bad "CSV changed after reading update ($CSV_HASH_1 vs $CSV_HASH_1B)"
grep -q "7777" "$TMP/recon1b.csv" && bad "frozen CSV leaked the new correction value" || ok "frozen CSV still has old value (no 7777)"
command curl -s "$BASE/reconcile/$RID" -o "$TMP/detail1b.html"
grep -q "7,777" "$TMP/detail1b.html" && bad "frozen detail page leaked 7777" || ok "frozen detail page unchanged by correction"

section "9. failed regeneration keeps the previous statement"
code=$(command curl -s -o "$TMP/bad_form.html" -w "%{http_code}" \
  --data "month_early=2026-11&month_late=2026-11" "$BASE/reconcile/generate")
[ "$code" = "302" ] && ok "same-month form POST redirects (failure handled)" || bad "bad form HTTP $code"
loc=$(command curl -s -c "$TMP/jar" -o /dev/null -w "%{redirect_url}" \
  --data "month_early=2026-12&month_late=2026-11" "$BASE/reconcile/generate")
# Reuse the session cookie so the flashed failure message is rendered.
command curl -s -b "$TMP/jar" -c "$TMP/jar" "$loc" -o "$TMP/bad_redirect.html"
grep -q "对账单未生成" "$TMP/bad_redirect.html" && grep -q "上一张对账单仍可查看和下载" "$TMP/bad_redirect.html" \
  && ok "failure flash explains previous statement remains" || bad "failure flash missing"

code=$(command curl -s -o "$TMP/api_bad.json" -w "%{http_code}" -X POST \
  -H "Content-Type: application/json" \
  -d '{"month_early":"2099-01","month_late":"2099-02"}' "$BASE/api/reconcile")
[ "$code" = "400" ] && ok "API rejects pair with no readings (400)" || bad "API empty-pair HTTP $code"

code=$(command curl -s -o "$TMP/old_detail.html" -w "%{http_code}" "$BASE/reconcile/$RID")
[ "$code" = "200" ] && ok "previous detail still 200" || bad "previous detail HTTP $code"
command curl -s "$BASE/reconcile/$RID/csv" -o "$TMP/recon1c.csv"
CSV_HASH_1C=$(sha256sum "$TMP/recon1c.csv" | awk '{print $1}')
[ "$CSV_HASH_1" = "$CSV_HASH_1C" ] && ok "previous CSV still downloadable and identical" || bad "previous CSV changed"

section "10. regenerate the same pair -> new frozen statement #2"
loc2=$(command curl -s -o /dev/null -w "%{redirect_url}" \
  --data "month_early=2026-11&month_late=2026-12" "$BASE/reconcile/generate")
RID2=$(printf '%s' "$loc2" | grep -oE '/reconcile/[0-9]+' | head -1 | grep -oE '[0-9]+')
echo "  regenerated redirect -> $loc2 (id=$RID2)"
[ -n "$RID2" ] && [ "$RID2" != "$RID" ] && ok "new statement id=$RID2 created alongside #$RID" \
  || bad "regeneration did not create a new id (RID=$RID RID2=$RID2)"
command curl -s "$BASE/reconcile/$RID2/csv" -o "$TMP/recon2.csv"
CSV_HASH_2=$(sha256sum "$TMP/recon2.csv" | awk '{print $1}')
[ "$CSV_HASH_2" != "$CSV_HASH_1" ] && ok "new snapshot reflects the post-generation correction" \
  || bad "new CSV identical to old despite correction"
grep -q "7777" "$TMP/recon2.csv" && ok "new statement CSV contains corrected 7777" || bad "new CSV missing corrected value"
command curl -s "$BASE/api/reconciliations" -o "$TMP/list.json"
n=$(jq '.reconciliations | length' "$TMP/list.json")
[ "$n" -ge 2 ] && ok "history API lists $n statements (old retained)" || bad "history count=$n"
command curl -s "$BASE/reconcile" -o "$TMP/recon_list.html"
grep -q "历史对账单（2 张）" "$TMP/recon_list.html" && ok "history page shows 2 statements" || bad "history count text missing"
command curl -s "$BASE/reconcile/$RID/csv" -o "$TMP/recon1d.csv"
CSV_HASH_1D=$(sha256sum "$TMP/recon1d.csv" | awk '{print $1}')
[ "$CSV_HASH_1" = "$CSV_HASH_1D" ] && ok "original statement #$RID still frozen after regeneration" || bad "original statement drifted"

echo
echo "=================================================="
if [ "$FAIL" -eq 0 ]; then echo "SMOKE RECON RESULT: ALL CHECKS PASSED"; else echo "SMOKE RECON RESULT: FAILURES PRESENT"; fi
echo "artifacts in $TMP"
exit "$FAIL"
