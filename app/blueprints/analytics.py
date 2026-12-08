"""Аналитика: метрики экологичности, чувствительность, избыточность, телеметрия."""
from __future__ import annotations

from flask import Blueprint, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from ..audit import log_action
from ..models import StorageAsset, utcnow
from ..services.cost import compute_costs
from ..services.metrics import build_context, compute_metrics, last_seen_map

bp = Blueprint("analytics", __name__)


def _compute(persist: bool = False):
    mongo = current_app.extensions.get("mongo")
    metrics = compute_metrics(mongo=mongo, persist=persist)
    telemetry_count = mongo.count_telemetry() if mongo is not None else 0
    costs = compute_costs(metrics, telemetry_docs=telemetry_count)
    history = mongo.metrics_history(12) if mongo is not None else []
    return metrics, costs, history


@bp.get("/analytics")
@login_required
def metrics():
    metrics, costs, history = _compute()
    return render_template(
        "analytics/metrics.html",
        metrics=metrics,
        costs=costs,
        history=history,
    )


@bp.post("/analytics/refresh")
@login_required
def refresh():
    metrics, costs, _ = _compute(persist=True)
    log_action(
        "edit",
        "metrics",
        None,
        details={"E": metrics["E"], "completeness": metrics["completeness"]},
        user=current_user,
        commit=True,
    )
    flash(
        f"Срез метрик зафиксирован: E = {metrics['E']} (записан в MongoDB)." if metrics["E"] is not None
        else "Срез не сохранён: недостаточно данных для расчёта.",
        "success" if metrics["E"] is not None else "warning",
    )
    return redirect(url_for("analytics.metrics"))


@bp.get("/redundancy")
@login_required
def redundancy():
    metrics, costs, _ = _compute()
    mongo = current_app.extensions.get("mongo")
    context = metrics.get("_context")
    dup_analysis = metrics.get("_dup_analysis") or {}
    seen = last_seen_map(context) if context else {}
    duplication_groups = dup_analysis.get("duplicate_groups", [])
    version_ids = dup_analysis.get("version_ids", set())
    version_assets = [a for a in (context["assets"] if context else []) if a.id in version_ids]
    dark_ids = set(metrics["groups"]["relevance"]["facts"]["dark_ids"])
    dark_assets = []
    if context:
        for asset in context["assets"]:
            if asset.id in dark_ids:
                dark_assets.append({"asset": asset, "last_seen": seen.get(asset.id)})
    dark_assets.sort(key=lambda row: row["last_seen"] or utcnow())

    candidates = metrics.get("candidates", [])
    return render_template(
        "analytics/redundancy.html",
        metrics=metrics,
        costs=costs,
        duplicate_groups=duplication_groups,
        version_assets=version_assets,
        dark_assets=dark_assets,
        candidates=candidates,
        mongo_available=bool(mongo and mongo.available()),
    )


@bp.get("/telemetry")
@login_required
def telemetry():
    mongo = current_app.extensions.get("mongo")
    available = bool(mongo and mongo.available())
    rows = []
    warnings: list[dict] = []
    if available:
        latest = mongo.latest_telemetry_map()
        assets = {
            a.id: a
            for a in StorageAsset.query.filter(StorageAsset.deleted_at.is_(None)).all()
        }
        for asset_id, doc in latest.items():
            asset = assets.get(asset_id)
            if asset is None:
                continue
            health = doc.get("health") or {}
            availability = doc.get("availability") or {}
            risk = doc.get("risk_index")
            rows.append(
                {
                    "asset": asset,
                    "doc": doc,
                    "smart": int(health.get("smart_alerts") or 0),
                    "wear": float(health.get("wear_used") or 0),
                    "downtime": float(availability.get("downtime_hours") or 0),
                    "risk": risk,
                }
            )
        rows.sort(key=lambda row: (row["smart"], row["wear"]), reverse=True)
        warnings = [row for row in rows if row["smart"] >= 2 or row["wear"] >= 0.8 or (row["risk"] or 0) >= 0.6]
        without = [a for a in assets.values() if a.id not in latest]
    else:
        without = []

    page = max(1, request.args.get("page", 1, type=int) or 1)
    per_page = 25
    total = len(rows)
    pages = max(1, (total + per_page - 1) // per_page)
    page = min(page, pages)
    page_rows = rows[(page - 1) * per_page: page * per_page]
    return render_template(
        "analytics/telemetry.html",
        rows=page_rows,
        warnings=warnings[:20],
        total=total,
        page=page,
        pages=pages,
        without_telemetry=without if available else [],
        mongo_available=available,
    )
