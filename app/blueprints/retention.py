"""Retention: правила хранения, автоархив, заявки и подтверждение безопасного удаления."""
from __future__ import annotations

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from ..audit import log_action, snapshot
from ..extensions import db
from ..models import (
    SANITIZATION_METHODS,
    DeletionRequest,
    RetentionRule,
    StorageAsset,
)
from ..security import admin_required
from ..services.retention import (
    approve_deletion,
    ensure_default_rules,
    reject_deletion,
    retention_stats,
    run_auto_archive,
)
from ..utils import ValidationError, form_bool, form_int, form_str

bp = Blueprint("retention", __name__)


@bp.get("/retention")
@login_required
def index():
    ensure_default_rules()
    mongo = current_app.extensions.get("mongo")
    stats = retention_stats(mongo=mongo)
    requests = (
        DeletionRequest.query.order_by(DeletionRequest.requested_at.desc()).limit(100).all()
    )
    archived_assets = (
        StorageAsset.query.filter(
            StorageAsset.is_archived.is_(True), StorageAsset.deleted_at.is_(None)
        )
        .order_by(StorageAsset.archived_at.desc())
        .limit(50)
        .all()
    )
    return render_template(
        "retention/index.html",
        stats=stats,
        requests=requests,
        archived_assets=archived_assets,
        methods=SANITIZATION_METHODS,
        mongo_available=bool(mongo and mongo.available()),
    )


@bp.post("/retention/rules/<int:rule_id>")
@admin_required
def update_rule(rule_id: int):
    rule = db.session.get(RetentionRule, rule_id)
    if rule is None:
        abort(404)
    old = snapshot(rule)
    try:
        rule.retention_days = form_int(
            request.form, "retention_days", required=True, min_value=1, max_value=7300
        )
        rule.archive_after_days = form_int(
            request.form, "archive_after_days", required=True, min_value=1, max_value=7300
        )
        if rule.archive_after_days > rule.retention_days:
            raise ValidationError("Срок перевода в архив не может превышать срок хранения.")
        rule.auto_archive = form_bool(request.form, "auto_archive", rule.auto_archive)
        rule.enabled = form_bool(request.form, "enabled", rule.enabled)
        db.session.commit()
        log_action("edit", "retention_rule", rule.id, old=old, new=snapshot(rule),
                   user=current_user, commit=True)
        flash("Правило хранения обновлено.", "success")
    except ValidationError as exc:
        db.session.rollback()
        flash(str(exc), "danger")
    return redirect(url_for("retention.index"))


@bp.post("/retention/run")
@login_required
def run():
    mongo = current_app.extensions.get("mongo")
    result = run_auto_archive(user=current_user, mongo=mongo)
    flash(result["message"], "success" if result["archived"] or result["requested"] else "info")
    return redirect(url_for("retention.index"))


@bp.post("/retention/request/<int:asset_id>")
@login_required
def request_deletion(asset_id: int):
    asset = db.session.get(StorageAsset, asset_id)
    if asset is None or asset.deleted_at is not None:
        abort(404)
    from ..services.retention import create_deletion_request

    create_deletion_request(asset, current_user, form_str(request.form, "reason"))
    flash("Заявка на безопасное удаление создана.", "info")
    return redirect(url_for("retention.index"))


@bp.post("/retention/requests/<int:request_id>/approve")
@admin_required
def approve(request_id: int):
    method = form_str(request.form, "sanitization_method")
    note = form_str(request.form, "sanitization_note")
    if method not in SANITIZATION_METHODS:
        flash("Укажите метод безопасной очистки носителя.", "danger")
        return redirect(url_for("retention.index"))
    if not note:
        flash("Опишите акт очистки/уничтожения: подтверждение должно быть задокументировано.", "danger")
        return redirect(url_for("retention.index"))
    mongo = current_app.extensions.get("mongo")
    try:
        approve_deletion(request_id, current_user, method, note, mongo=mongo)
        flash(
            "Удаление подтверждено и зафиксировано в журнале. "
            "Система не стирает данные на носителе — сохранено подтверждение безопасной очистки.",
            "success",
        )
    except ValueError as exc:
        db.session.rollback()
        flash(str(exc), "danger")
    return redirect(url_for("retention.index"))


@bp.post("/retention/requests/<int:request_id>/reject")
@admin_required
def reject(request_id: int):
    try:
        reject_deletion(request_id, current_user, form_str(request.form, "rejection_reason"))
        flash("Заявка отклонена, решение записано в журнал.", "info")
    except ValueError as exc:
        db.session.rollback()
        flash(str(exc), "danger")
    return redirect(url_for("retention.index"))
