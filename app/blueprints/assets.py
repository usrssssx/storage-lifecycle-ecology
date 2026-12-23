"""Реестр активов, карточка, CRUD, события жизненного цикла, поиск и сортировка."""
from __future__ import annotations

import hashlib
import json
from datetime import timedelta

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)
from flask_login import current_user, login_required
from sqlalchemy import or_

from ..audit import diff, log_action, snapshot
from ..extensions import db
from ..models import (
    ASSET_STATUSES,
    EVENT_TYPES,
    AuditLog,
    LifecycleEvent,
    MaintenanceRecord,
    StorageAsset,
    StorageLocation,
    StorageType,
    compute_asset_risk,
    utcnow,
)
from ..security import admin_required, decrypt_text, encrypt_text
from ..services.metrics import build_context, last_seen_map
from ..services.retention import create_deletion_request
from ..utils import (
    ValidationError,
    form_date,
    form_float,
    form_int,
    form_str,
)

bp = Blueprint("assets", __name__)

SORT_COLUMNS = {
    "inventory": StorageAsset.inventory_number,
    "serial": StorageAsset.serial_number,
    "model": StorageAsset.vendor_model,
    "capacity": StorageAsset.capacity_tb,
    "used": StorageAsset.used_tb,
    "status": StorageAsset.status,
    "commissioned": StorageAsset.commissioned_at,
    "warranty": StorageAsset.warranty_until,
    "last_seen": StorageAsset.last_seen_at,
    "created": StorageAsset.created_at,
    "id": StorageAsset.id,
}

PAGE_SIZE = 20


def _would_create_cycle(asset: StorageAsset | None, parent: StorageAsset) -> bool:
    """Защита иерархии от циклов: родитель не может быть потомком актива.

    Обходим цепочку предков выбранного родителя; если встречаем сам актив —
    присвоение parent_id создало бы замкнутый цикл (и рекурсию в расчётах).
    """
    if asset is None:
        return False
    seen: set[int] = set()
    node: StorageAsset | None = parent
    while node is not None and node.id not in seen:
        if node.id == asset.id:
            return True
        seen.add(node.id)
        node = node.parent
    return False


def asset_checksum(asset: StorageAsset) -> str:
    payload = {
        "inventory_number": asset.inventory_number,
        "serial_number": asset.serial_number,
        "vendor_model": asset.vendor_model,
        "type_code": asset.type.code if asset.type else None,
        "location_name": asset.location.name if asset.location else None,
        "capacity_tb": asset.capacity_tb,
        "used_tb": asset.used_tb,
        "commissioned_at": asset.commissioned_at.isoformat() if asset.commissioned_at else None,
        "warranty_until": asset.warranty_until.isoformat() if asset.warranty_until else None,
        "purchase_cost_rub": asset.purchase_cost_rub,
        "status": asset.status,
        "owner": asset.owner,
        "parent_id": asset.parent.inventory_number if asset.parent else None,
    }
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _parse_sort(raw: str | None) -> list:
    clauses = []
    for chunk in (raw or "").split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        if ":" in chunk:
            field, direction = chunk.split(":", 1)
        else:
            field, direction = chunk, "asc"
        column = SORT_COLUMNS.get(field.strip())
        if column is None:
            continue
        clauses.append(column.desc() if direction.strip().lower() == "desc" else column.asc())
    return clauses or [StorageAsset.inventory_number.asc()]


def _asset_query():
    query = StorageAsset.query.filter(StorageAsset.deleted_at.is_(None))
    q = (request.args.get("q") or "").strip()
    if q:
        like = f"%{q}%"
        query = query.outerjoin(StorageLocation, StorageAsset.location_id == StorageLocation.id).outerjoin(
            StorageType, StorageAsset.type_id == StorageType.id
        ).filter(
            or_(
                StorageAsset.inventory_number.ilike(like),
                StorageAsset.serial_number.ilike(like),
                StorageAsset.vendor_model.ilike(like),
                StorageAsset.owner.ilike(like),
                StorageAsset.notes.ilike(like),
                StorageLocation.name.ilike(like),
                StorageType.name.ilike(like),
            )
        )
    status = request.args.get("status") or ""
    if status in ASSET_STATUSES:
        query = query.filter(StorageAsset.status == status)
    type_id = request.args.get("type_id", type=int)
    if type_id:
        query = query.filter(StorageAsset.type_id == type_id)
    location_id = request.args.get("location_id", type=int)
    if location_id:
        query = query.filter(StorageAsset.location_id == location_id)
    min_capacity = request.args.get("min_capacity", type=float)
    if min_capacity is not None:
        query = query.filter(StorageAsset.capacity_tb >= min_capacity)
    max_capacity = request.args.get("max_capacity", type=float)
    if max_capacity is not None:
        query = query.filter(StorageAsset.capacity_tb <= max_capacity)

    checksum = request.args.get("checksum") or ""
    if checksum == "yes":
        query = query.filter(StorageAsset.checksum_sha256.isnot(None))
    elif checksum == "no":
        query = query.filter(StorageAsset.checksum_sha256.is_(None))

    archived = request.args.get("archived") or "all"
    if archived == "no":
        query = query.filter(StorageAsset.is_archived.is_(False))
    elif archived == "only":
        query = query.filter(StorageAsset.is_archived.is_(True))

    seen_days = request.args.get("seen_days", type=int)
    if seen_days:
        cutoff = utcnow().replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=seen_days)
        query = query.filter(or_(StorageAsset.last_seen_at.is_(None), StorageAsset.last_seen_at < cutoff))
    return query


@bp.get("/assets")
@login_required
def list_assets():
    query = _asset_query()
    sort_raw = request.args.get("sort") or "inventory:asc"
    sort2 = request.args.get("sort2") or ""
    clauses = _parse_sort(sort_raw) + _parse_sort(sort2) if sort2 else _parse_sort(sort_raw)
    query = query.order_by(*clauses)
    page = max(1, request.args.get("page", 1, type=int) or 1)
    pagination = query.paginate(page=page, per_page=PAGE_SIZE, error_out=False)
    types = StorageType.query.order_by(StorageType.name).all()
    locations = StorageLocation.query.order_by(StorageLocation.name).all()
    return render_template(
        "assets/list.html",
        pagination=pagination,
        assets=pagination.items,
        types=types,
        locations=locations,
        sort_raw=sort_raw,
        sort2=sort2,
        filters=request.args,
    )


@bp.get("/assets/new")
@login_required
def new_asset():
    return render_template(
        "assets/form.html",
        asset=None,
        types=StorageType.query.order_by(StorageType.name).all(),
        locations=StorageLocation.query.order_by(StorageLocation.name).all(),
        parents=StorageAsset.query.filter(StorageAsset.deleted_at.is_(None)).order_by(StorageAsset.inventory_number).all(),
    )


def _fill_asset_from_form(asset: StorageAsset | None) -> StorageAsset:
    inventory = form_str(request.form, "inventory_number")
    if not inventory:
        raise ValidationError("Инвентарный номер обязателен для заполнения.")
    duplicate = StorageAsset.query.filter(
        StorageAsset.inventory_number == inventory,
        StorageAsset.id != (asset.id if asset else 0),
    ).first()
    if duplicate:
        raise ValidationError(f"Инвентарный номер «{inventory}» уже используется.")
    serial = form_str(request.form, "serial_number")
    type_id = form_int(request.form, "type_id", required=True)
    location_id = form_int(request.form, "location_id", required=True)
    if db.session.get(StorageType, type_id) is None:
        raise ValidationError("Выбранный тип оборудования не найден.")
    if db.session.get(StorageLocation, location_id) is None:
        raise ValidationError("Выбранная площадка не найдена.")
    capacity = form_float(request.form, "capacity_tb", default=0.0, min_value=0) or 0.0
    used = form_float(request.form, "used_tb", default=0.0, min_value=0) or 0.0
    if used > capacity:
        raise ValidationError("Занятый объём не может превышать ёмкость актива.")
    commissioned = form_date(request.form, "commissioned_at")
    warranty = form_date(request.form, "warranty_until")
    if commissioned and warranty and commissioned > warranty:
        raise ValidationError("Дата ввода в эксплуатацию не может быть позже окончания гарантии.")
    cost = form_float(request.form, "purchase_cost_rub", default=0.0, min_value=0) or 0.0
    status = form_str(request.form, "status", "stock")
    if status not in ASSET_STATUSES:
        raise ValidationError("Недопустимый статус актива.")
    parent_id = form_int(request.form, "parent_id")
    if parent_id:
        if asset and parent_id == asset.id:
            raise ValidationError("Актив не может быть родителем сам для себя.")
        parent_candidate = db.session.get(StorageAsset, parent_id)
        if parent_candidate is None:
            raise ValidationError("Родительский актив не найден.")
        if _would_create_cycle(asset, parent_candidate):
            raise ValidationError("Родительский актив не может быть потомком этого актива: цикл в иерархии.")
    owner = form_str(request.form, "owner") or None
    contact_raw = form_str(request.form, "owner_contact")
    notes = form_str(request.form, "notes") or None

    if asset is None:
        asset = StorageAsset(created_at=utcnow())
        db.session.add(asset)
    asset.inventory_number = inventory
    asset.serial_number = serial or None
    asset.vendor_model = form_str(request.form, "vendor_model") or None
    asset.type_id = type_id
    asset.location_id = location_id
    asset.parent_id = parent_id
    asset.capacity_tb = capacity
    asset.used_tb = used
    asset.commissioned_at = commissioned
    asset.warranty_until = warranty
    asset.purchase_cost_rub = cost
    asset.status = status
    asset.owner = owner
    if contact_raw:
        asset.owner_contact_enc = encrypt_text(contact_raw)
    elif asset is not None and "owner_contact" in request.form:
        asset.owner_contact_enc = None
    asset.notes = notes
    asset.updated_at = utcnow()
    if commissioned and (asset.last_seen_at is None or asset.last_seen_at.date() < commissioned):
        asset.last_seen_at = asset.last_seen_at or utcnow()
    db.session.flush()
    asset.checksum_sha256 = asset_checksum(asset)
    return asset


@bp.post("/assets/new")
@login_required
def create_asset():
    try:
        asset = _fill_asset_from_form(None)
        db.session.commit()
        log_action("create", "asset", asset.id, new=snapshot(asset), user=current_user, commit=True)
        flash(f"Актив {asset.inventory_number} создан.", "success")
        return redirect(url_for("assets.asset_detail", asset_id=asset.id))
    except ValidationError as exc:
        db.session.rollback()
        flash(str(exc), "danger")
        return redirect(url_for("assets.new_asset"))


@bp.get("/assets/<int:asset_id>")
@login_required
def asset_detail(asset_id: int):
    asset = db.session.get(StorageAsset, asset_id)
    if asset is None or asset.deleted_at is not None:
        abort(404)
    mongo = current_app.extensions.get("mongo")
    telemetry_docs = mongo.telemetry_docs(asset.id, limit=24) if mongo is not None else []
    latest = telemetry_docs[0] if telemetry_docs else None
    risk = compute_asset_risk(asset, latest)
    pending_request = next((r for r in asset.deletion_requests if r.status == "pending"), None)
    audit_entries = (
        AuditLog.query.filter_by(entity_type="asset", entity_id=asset.id)
        .order_by(AuditLog.timestamp.desc())
        .limit(10)
        .all()
    )
    contact = decrypt_text(asset.owner_contact_enc) if asset.owner_contact_enc else ""
    if current_user.role not in ("admin",) and contact:
        contact = "••• (скрыто, доступно администратору)"
    return render_template(
        "assets/detail.html",
        asset=asset,
        telemetry=telemetry_docs,
        latest=latest,
        risk=risk,
        pending_request=pending_request,
        audit_entries=audit_entries,
        contact=contact,
    )


@bp.get("/assets/<int:asset_id>/edit")
@login_required
def edit_asset(asset_id: int):
    asset = db.session.get(StorageAsset, asset_id)
    if asset is None or asset.deleted_at is not None:
        abort(404)
    return render_template(
        "assets/form.html",
        asset=asset,
        types=StorageType.query.order_by(StorageType.name).all(),
        locations=StorageLocation.query.order_by(StorageLocation.name).all(),
        parents=StorageAsset.query.filter(
            StorageAsset.deleted_at.is_(None), StorageAsset.id != asset.id
        ).order_by(StorageAsset.inventory_number).all(),
        contact=decrypt_text(asset.owner_contact_enc) if asset.owner_contact_enc else "",
    )


@bp.post("/assets/<int:asset_id>/edit")
@login_required
def update_asset(asset_id: int):
    asset = db.session.get(StorageAsset, asset_id)
    if asset is None or asset.deleted_at is not None:
        abort(404)
    old = snapshot(asset)
    try:
        _fill_asset_from_form(asset)
        db.session.commit()
        log_action("edit", "asset", asset.id, old=old, new=snapshot(asset),
                   details={"changed": diff(old, snapshot(asset))}, user=current_user, commit=True)
        flash("Изменения актива сохранены.", "success")
        return redirect(url_for("assets.asset_detail", asset_id=asset.id))
    except ValidationError as exc:
        db.session.rollback()
        flash(str(exc), "danger")
        return redirect(url_for("assets.edit_asset", asset_id=asset.id))


@bp.post("/assets/<int:asset_id>/archive")
@login_required
def archive_asset(asset_id: int):
    asset = db.session.get(StorageAsset, asset_id)
    if asset is None or asset.deleted_at is not None:
        abort(404)
    old = snapshot(asset)
    asset.is_archived = not asset.is_archived
    asset.archived_at = utcnow() if asset.is_archived else None
    db.session.commit()
    log_action(
        "archive" if asset.is_archived else "unarchive",
        "asset",
        asset.id,
        old=old,
        new=snapshot(asset),
        user=current_user,
        commit=True,
    )
    flash("Актив переведён в архив." if asset.is_archived else "Актив возвращён из архива.", "success")
    return redirect(request.referrer or url_for("assets.asset_detail", asset_id=asset.id))


@bp.post("/assets/<int:asset_id>/delete")
@admin_required
def delete_asset(asset_id: int):
    asset = db.session.get(StorageAsset, asset_id)
    if asset is None or asset.deleted_at is not None:
        abort(404)
    old = snapshot(asset)
    asset.deleted_at = utcnow()
    asset.deletion_reason = (request.form.get("reason") or "Удаление администратором").strip()
    asset.is_archived = True
    asset.archived_at = asset.archived_at or utcnow()
    db.session.commit()
    mongo = current_app.extensions.get("mongo")
    removed = mongo.delete_telemetry_for_asset(asset.id) if mongo is not None else 0
    log_action(
        "delete",
        "asset",
        asset.id,
        old=old,
        new=snapshot(asset),
        details={"reason": asset.deletion_reason, "telemetry_removed": removed},
        user=current_user,
        commit=True,
    )
    flash("Актив помечен как удалённый (tombstone); действие зафиксировано в журнале.", "warning")
    return redirect(url_for("assets.list_assets"))


@bp.post("/assets/<int:asset_id>/events/new")
@login_required
def create_event(asset_id: int):
    asset = db.session.get(StorageAsset, asset_id)
    if asset is None or asset.deleted_at is not None:
        abort(404)
    try:
        event_type = form_str(request.form, "event_type")
        if event_type not in EVENT_TYPES:
            raise ValidationError("Недопустимый тип события.")
        event_at = form_date(request.form, "event_at", required=True)
        from datetime import datetime, time

        event_at_dt = datetime.combine(event_at, time(hour=request.form.get("hour", type=int) or 10))
        downtime = form_float(request.form, "downtime_hours", default=0.0, min_value=0) or 0.0
        cost = form_float(request.form, "cost_rub", default=0.0, min_value=0) or 0.0
        details = form_str(request.form, "details") or None
        event = LifecycleEvent(
            asset_id=asset.id,
            user_id=current_user.id,
            event_type=event_type,
            event_at=event_at_dt,
            downtime_hours=downtime,
            cost_rub=cost,
            details=details,
        )
        db.session.add(event)
        if asset.last_seen_at is None or asset.last_seen_at < event_at_dt:
            asset.last_seen_at = event_at_dt
        db.session.commit()
        log_action("create", "event", event.id, new=snapshot(event),
                   details={"asset": asset.inventory_number}, user=current_user, commit=True)
        flash("Событие жизненного цикла добавлено.", "success")
    except ValidationError as exc:
        db.session.rollback()
        flash(str(exc), "danger")
    return redirect(url_for("assets.asset_detail", asset_id=asset.id))


@bp.get("/events")
@login_required
def list_events():
    query = LifecycleEvent.query.join(StorageAsset, LifecycleEvent.asset_id == StorageAsset.id).filter(
        StorageAsset.deleted_at.is_(None)
    )
    event_type = request.args.get("event_type") or ""
    if event_type in EVENT_TYPES:
        query = query.filter(LifecycleEvent.event_type == event_type)
    q = (request.args.get("q") or "").strip()
    if q:
        like = f"%{q}%"
        query = query.filter(
            or_(
                StorageAsset.inventory_number.ilike(like),
                StorageAsset.vendor_model.ilike(like),
                LifecycleEvent.details.ilike(like),
            )
        )
    page = max(1, request.args.get("page", 1, type=int) or 1)
    pagination = query.order_by(LifecycleEvent.event_at.desc()).paginate(
        page=page, per_page=30, error_out=False
    )
    return render_template("assets/events.html", pagination=pagination, filters=request.args)


@bp.get("/events/<int:event_id>/edit")
@login_required
def edit_event(event_id: int):
    event = db.session.get(LifecycleEvent, event_id)
    if event is None:
        abort(404)
    return render_template("assets/event_form.html", event=event)


@bp.post("/events/<int:event_id>/edit")
@login_required
def update_event(event_id: int):
    event = db.session.get(LifecycleEvent, event_id)
    if event is None:
        abort(404)
    old = snapshot(event)
    try:
        event_type = form_str(request.form, "event_type")
        if event_type not in EVENT_TYPES:
            raise ValidationError("Недопустимый тип события.")
        event.event_type = event_type
        dt_value = form_date(request.form, "event_at", required=True)
        from datetime import datetime, time

        event.event_at = datetime.combine(dt_value, time(hour=10))
        event.downtime_hours = form_float(request.form, "downtime_hours", default=0.0, min_value=0) or 0.0
        event.cost_rub = form_float(request.form, "cost_rub", default=0.0, min_value=0) or 0.0
        event.details = form_str(request.form, "details") or None
        db.session.commit()
        log_action("edit", "event", event.id, old=old, new=snapshot(event),
                   details={"changed": diff(old, snapshot(event))}, user=current_user, commit=True)
        flash("Событие обновлено.", "success")
    except ValidationError as exc:
        db.session.rollback()
        flash(str(exc), "danger")
    return redirect(url_for("assets.asset_detail", asset_id=event.asset_id))


@bp.post("/events/<int:event_id>/delete")
@login_required
def delete_event(event_id: int):
    event = db.session.get(LifecycleEvent, event_id)
    if event is None:
        abort(404)
    asset_id = event.asset_id
    old = snapshot(event)
    db.session.delete(event)
    db.session.commit()
    log_action("delete", "event", event_id, old=old, user=current_user, commit=True)
    flash("Событие удалено.", "info")
    return redirect(url_for("assets.asset_detail", asset_id=asset_id))


@bp.post("/assets/<int:asset_id>/request-deletion")
@login_required
def request_deletion(asset_id: int):
    asset = db.session.get(StorageAsset, asset_id)
    if asset is None or asset.deleted_at is not None:
        abort(404)
    reason = (request.form.get("reason") or "").strip()
    create_deletion_request(asset, current_user, reason)
    flash("Заявка на безопасное удаление создана. Требуется подтверждение администратора.", "info")
    return redirect(url_for("retention.index"))
