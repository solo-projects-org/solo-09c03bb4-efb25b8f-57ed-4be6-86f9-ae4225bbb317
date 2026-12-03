"""Routes for the two-month reconciliation statements (对账单).

Pages:
    GET  /reconcile                  generation form + history of statements
    POST /reconcile/generate         build + freeze a new statement (PRG)
    GET  /reconcile/<id>             frozen statement detail (filters/paging)
    GET  /reconcile/<id>/csv        frozen hourly CSV download

JSON API:
    GET  /api/reconciliations             list statements
    POST /api/reconcile                  generate a statement
    GET  /api/reconciliations/<id>       frozen snapshot (rows paginated)
"""
from __future__ import annotations

import math

from flask import (
    Blueprint,
    Response,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

from .db import get_db
from .pricing import month_overview
from .reconcile import (
    CATEGORY_LABELS,
    ReconcileError,
    create_reconciliation,
    get_reconciliation,
    list_reconciliations,
    render_recon_csv,
    serialize_statement,
    validate_month_pair,
)

bp = Blueprint("recon", __name__)

PAGE_SIZE = 100
API_DEFAULT_LIMIT = 1000
API_MAX_LIMIT = 20000


def _available_months(conn) -> list[str]:
    """All months that currently have readings, ascending."""
    return [item["month"] for item in reversed(month_overview(conn))]


@bp.get("/reconcile")
def index():
    conn = get_db()
    statements = list_reconciliations(conn)
    months = _available_months(conn)

    # Prefill from ?early=&late= (the "regenerate this pair" links), falling
    # back to the two most recent months with readings.
    form_early = request.args.get("early", "").strip()
    form_late = request.args.get("late", "").strip()
    if not form_early and len(months) >= 2:
        form_early = months[-2]
    if not form_late and months:
        form_late = months[-1]

    return render_template(
        "reconcile.html",
        statements=statements,
        months=months,
        form_early=form_early,
        form_late=form_late,
        category_labels=CATEGORY_LABELS,
    )


@bp.post("/reconcile/generate")
def generate():
    early = (request.form.get("month_early") or "").strip()
    late = (request.form.get("month_late") or "").strip()
    try:
        validate_month_pair(early, late)
        conn = get_db()
        # Computation + freeze happen inside create_reconciliation; on any
        # ReconcileError nothing is written and prior statements remain.
        recon_id = create_reconciliation(conn, early, late)
    except ReconcileError as exc:
        flash(f"对账单未生成：{exc}。上一张对账单仍可查看和下载。", "danger")
        return redirect(
            url_for("recon.index") + f"?early={early}&late={late}"
        )

    flash(
        f"对账单 #{recon_id} 已按当前已提交读数生成并冻结（{early} → {late}）；"
        "之后的补报/更正不会改变本单页面与下载内容。",
        "success",
    )
    return redirect(url_for("recon.detail", recon_id=recon_id))


def _filter_rows(data: dict):
    meter = request.args.get("meter", "").strip()
    category = request.args.get("category", "").strip()
    if category not in CATEGORY_LABELS:
        category = ""
    rows = data["rows"]
    if meter:
        rows = [r for r in rows if r.meter_id == meter]
    if category:
        rows = [r for r in rows if r.category == category]
    return meter, category, rows


@bp.get("/reconcile/<int:recon_id>")
def detail(recon_id: int):
    conn = get_db()
    data = get_reconciliation(conn, recon_id)
    if data is None:
        abort(404)

    meter_filter, category_filter, filtered = _filter_rows(data)
    total = len(filtered)
    try:
        page = int(request.args.get("page", "1"))
    except (TypeError, ValueError):
        page = 1
    pages = max(1, math.ceil(total / PAGE_SIZE))
    page = max(1, min(page, pages))
    start = (page - 1) * PAGE_SIZE
    page_rows = filtered[start : start + PAGE_SIZE]

    header = data["header"]
    balance_gap = (
        header["comparable_sum_wh"]
        + header["missing_sum_wh"]
        + header["calendar_sum_wh"]
        - header["total_diff_wh"]
    )

    # Meter filter options = meters present in the frozen snapshot.
    meter_options = [m.meter_id for m in data["meters"]]

    query_keep = {}
    if meter_filter:
        query_keep["meter"] = meter_filter
    if category_filter:
        query_keep["category"] = category_filter

    def page_url(page_no: int) -> str:
        args = dict(query_keep)
        if page_no > 1:
            args["page"] = page_no
        return url_for("recon.detail", recon_id=recon_id, **args)

    return render_template(
        "recon_detail.html",
        recon=header,
        rows=page_rows,
        meter_summaries=data["meters"],
        meter_options=meter_options,
        meter_filter=meter_filter,
        category_filter=category_filter,
        category_labels=CATEGORY_LABELS,
        page=page,
        pages=pages,
        total_rows=total,
        page_size=PAGE_SIZE,
        page_url=page_url,
        balance_gap=balance_gap,
    )


@bp.get("/reconcile/<int:recon_id>/csv")
def csv_download(recon_id: int):
    conn = get_db()
    data = get_reconciliation(conn, recon_id)
    if data is None:
        abort(404)
    header = data["header"]
    csv_text = render_recon_csv(data["rows"])
    filename = (
        f"reconcile_{header['month_early']}_{header['month_late']}_id{recon_id}.csv"
    )
    # UTF-8 BOM so Excel opens the Chinese headers correctly.
    return Response(
        "\ufeff" + csv_text,
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ---------------------------------------------------------------------------
# JSON API
# ---------------------------------------------------------------------------

@bp.get("/api/reconciliations")
def api_list():
    conn = get_db()
    return jsonify(
        reconciliations=[
            {
                "id": r["id"],
                "month_early": r["month_early"],
                "month_late": r["month_late"],
                "created_at": r["created_at"],
                "row_count": r["row_count"],
                "meter_count": r["meter_count"],
                "total_early_wh": r["total_early_wh"],
                "total_late_wh": r["total_late_wh"],
                "total_diff_wh": r["total_diff_wh"],
                "comparable_sum_wh": r["comparable_sum_wh"],
                "missing_sum_wh": r["missing_sum_wh"],
                "calendar_sum_wh": r["calendar_sum_wh"],
            }
            for r in list_reconciliations(conn)
        ]
    )


@bp.post("/api/reconcile")
def api_create():
    payload = request.get_json(silent=True) or {}
    early = str(payload.get("month_early") or payload.get("early") or "").strip()
    late = str(payload.get("month_late") or payload.get("late") or "").strip()
    try:
        validate_month_pair(early, late)
        conn = get_db()
        recon_id = create_reconciliation(conn, early, late)
        data = get_reconciliation(conn, recon_id)
    except ReconcileError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    return jsonify(ok=True, reconciliation=serialize_statement(data)), 201


@bp.get("/api/reconciliations/<int:recon_id>")
def api_detail(recon_id: int):
    conn = get_db()
    data = get_reconciliation(conn, recon_id)
    if data is None:
        return jsonify(error="对账单不存在"), 404

    try:
        limit = int(request.args.get("limit", API_DEFAULT_LIMIT))
        offset = max(0, int(request.args.get("offset", "0")))
    except (TypeError, ValueError):
        limit, offset = API_DEFAULT_LIMIT, 0
    limit = max(1, min(limit, API_MAX_LIMIT))

    meter = request.args.get("meter", "").strip()
    category = request.args.get("category", "").strip()
    view = data
    if meter or category:
        filtered = data["rows"]
        if meter:
            filtered = [r for r in filtered if r.meter_id == meter]
        if category in CATEGORY_LABELS:
            filtered = [r for r in filtered if r.category == category]
        view = {"header": data["header"], "rows": filtered, "meters": data["meters"]}

    return jsonify(serialize_statement(view, row_offset=offset, row_limit=limit))
