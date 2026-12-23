"""Работы и техническое обслуживание."""
from __future__ import annotations

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import case, or_

from ..audit import diff, log_action, snapshot
from ..extensions import db
from ..models import (
    MAINTENANCE_STATUSES,
    SERVICE_TYPES,
    MaintenanceRecord,
    StorageAsset,
    utcnow,
)
from ..security import decrypt_text, encrypt_text
from ..utils import ValidationError, form_date, form_float, form_int, form_str

bp = Blueprint("maintenance", __name__)


@bp.get("/maintenance")
@login_required
def index():
    query = MaintenanceRecord.query.join(
        StorageAsset, MaintenanceRecord.asset_id == StorageAsset.id
    ).filter(StorageAsset.deleted_at.is_(None))
    status = request.args.get("status") or ""
    if status in MAINTENANCE_STATUSES:
        query = query.filter(MaintenanceRecord.status == status)
    q = (request.args.get("q") or "").strip()
    if q:
        like = f"%{q}%"
        query = query.filter(
            or_(
                StorageAsset.inventory_number.ilike(like),
                StorageAsset.vendor_model.ilike(like),
                MaintenanceRecord.replaced_component.ilike(like),
            )
        )
    page = max(1, request.args.get("page", 1, type=int) or 1)
    pagination = query.order_by(
        # Запланированные работы — первыми (чтобы новая работа была видна сразу),
        # внутри группы — по дате плана от поздних к ранним; выполненные — следом.
        case((MaintenanceRecord.status == "planned", 0), else_=1),
        MaintenanceRecord.planned_at.desc(),
    ).paginate(page=page, per_page=25, error_out=False)
    return render_template("maintenance/list.html", pagination=pagination, filters=request.args)


def _asset_choices():
    return (
        StorageAsset.query.filter(StorageAsset.deleted_at.is_(None))
        .order_by(StorageAsset.inventory_number)
        .all()
    )


@bp.route("/maintenance/new", methods=["GET", "POST"])
@login_required
def create():
    if request.method == "POST":
        try:
            asset_id = form_int(request.form, "asset_id", required=True)
            asset = db.session.get(StorageAsset, asset_id)
            if asset is None or asset.deleted_at is not None:
                raise ValidationError("Актив не найден.")
            service_type = form_str(request.form, "service_type")
            if service_type not in SERVICE_TYPES:
                raise ValidationError("Недопустимый тип работы.")
            record = MaintenanceRecord(
                asset_id=asset.id,
                service_type=service_type,
                planned_at=form_date(request.form, "planned_at", required=True),
                status="planned",
                cost_rub=form_float(request.form, "cost_rub", default=0.0, min_value=0) or 0.0,
                replaced_component=form_str(request.form, "replaced_component") or None,
                created_by=current_user.id,
            )
            note = form_str(request.form, "vendor_note")
            if note:
                record.vendor_note_enc = encrypt_text(note)
            db.session.add(record)
            db.session.commit()
            log_action("create", "maintenance", record.id, new=snapshot(record),
                       details={"asset": asset.inventory_number}, user=current_user, commit=True)
            flash("Запланированная работа создана.", "success")
            return redirect(url_for("maintenance.index"))
        except ValidationError as exc:
            db.session.rollback()
            flash(str(exc), "danger")
    return render_template(
        "maintenance/form.html",
        record=None,
        assets=_asset_choices(),
        preset_asset_id=request.args.get("asset_id", type=int),
    )


def _record_payload(record: MaintenanceRecord) -> None:
    service_type = form_str(request.form, "service_type")
    if service_type not in SERVICE_TYPES:
        raise ValidationError("Недопустимый тип работы.")
    record.service_type = service_type
    record.planned_at = form_date(request.form, "planned_at", required=True)
    record.completed_at = form_date(request.form, "completed_at")
    record.cost_rub = form_float(request.form, "cost_rub", default=0.0, min_value=0) or 0.0
    status = form_str(request.form, "status", "planned")
    if status not in MAINTENANCE_STATUSES:
        raise ValidationError("Недопустимый статус работы.")
    if status == "done" and record.completed_at is None:
        raise ValidationError("Для выполненной работы укажите дату выполнения.")
    record.status = status
    record.replaced_component = form_str(request.form, "replaced_component") or None
    note = form_str(request.form, "vendor_note")
    if note:
        record.vendor_note_enc = encrypt_text(note)


@bp.get("/maintenance/<int:record_id>/edit")
@login_required
def edit(record_id: int):
    record = db.session.get(MaintenanceRecord, record_id)
    if record is None:
        abort(404)
    return render_template(
        "maintenance/form.html",
        record=record,
        assets=_asset_choices(),
        vendor_note=decrypt_text(record.vendor_note_enc) if record.vendor_note_enc else "",
    )


@bp.post("/maintenance/<int:record_id>/edit")
@login_required
def update(record_id: int):
    record = db.session.get(MaintenanceRecord, record_id)
    if record is None:
        abort(404)
    old = snapshot(record)
    try:
        _record_payload(record)
        db.session.commit()
        log_action("edit", "maintenance", record.id, old=old, new=snapshot(record),
                   details={"changed": diff(old, snapshot(record))}, user=current_user, commit=True)
        flash("Работа обновлена.", "success")
        return redirect(url_for("maintenance.index"))
    except ValidationError as exc:
        db.session.rollback()
        flash(str(exc), "danger")
        return redirect(url_for("maintenance.edit", record_id=record.id))


@bp.post("/maintenance/<int:record_id>/complete")
@login_required
def complete(record_id: int):
    record = db.session.get(MaintenanceRecord, record_id)
    if record is None:
        abort(404)
    old = snapshot(record)
    record.status = "done"
    record.completed_at = record.completed_at or utcnow().date()
    db.session.commit()
    log_action("edit", "maintenance", record.id, old=old, new=snapshot(record),
               details={"action": "выполнение работы"}, user=current_user, commit=True)
    flash("Работа отмечена как выполненная.", "success")
    return redirect(url_for("maintenance.index"))


@bp.post("/maintenance/<int:record_id>/delete")
@login_required
def delete(record_id: int):
    record = db.session.get(MaintenanceRecord, record_id)
    if record is None:
        abort(404)
    old = snapshot(record)
    db.session.delete(record)
    db.session.commit()
    log_action("delete", "maintenance", record_id, old=old, user=current_user, commit=True)
    flash("Запись обслуживания удалена.", "info")
    return redirect(url_for("maintenance.index"))
