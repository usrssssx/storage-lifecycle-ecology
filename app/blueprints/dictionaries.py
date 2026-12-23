"""Справочники площадок и типов оборудования (CRUD — только администратор)."""
from __future__ import annotations

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy.exc import IntegrityError

from ..audit import diff, log_action, snapshot
from ..extensions import db
from ..models import StorageLocation, StorageType
from ..security import admin_required
from ..utils import ValidationError, form_int, form_str

bp = Blueprint("dictionaries", __name__)


def _location_name_taken(name: str, exclude_id: int | None = None) -> bool:
    """Проверка дубля названия площадки без учёта регистра (в том числе для кириллицы).

    SQLite-функция lower() не понижает регистр кириллицы, поэтому сравнение выполняется
    в Python через casefold(); это же защищает от IntegrityError при гонке.
    """
    target = name.strip().casefold()
    for location in StorageLocation.query.all():
        if exclude_id is not None and location.id == exclude_id:
            continue
        if (location.name or "").strip().casefold() == target:
            return True
    return False


@bp.post("/locations/new")
@admin_required
def create_location():
    try:
        name = form_str(request.form, "name")
        if not name:
            raise ValidationError("Название площадки обязательно.")
        if _location_name_taken(name):
            raise ValidationError("Площадка с таким названием уже существует.")
        location = StorageLocation(
            name=name,
            rack_code=form_str(request.form, "rack_code") or None,
            address=form_str(request.form, "address") or None,
            description=form_str(request.form, "description") or None,
        )
        db.session.add(location)
        db.session.commit()
        log_action("create", "location", location.id, new=snapshot(location), user=current_user, commit=True)
        flash("Площадка добавлена.", "success")
    except ValidationError as exc:
        db.session.rollback()
        flash(str(exc), "danger")
    except IntegrityError:
        db.session.rollback()
        flash("Площадка с таким названием уже существует.", "danger")
    return redirect(url_for("dictionaries.locations"))


@bp.post("/locations/<int:location_id>/edit")
@admin_required
def update_location(location_id: int):
    location = db.session.get(StorageLocation, location_id)
    if location is None:
        abort(404)
    old = snapshot(location)
    try:
        name = form_str(request.form, "name")
        if not name:
            raise ValidationError("Название площадки обязательно.")
        if _location_name_taken(name, exclude_id=location.id):
            raise ValidationError("Площадка с таким названием уже существует.")
        location.name = name
        location.rack_code = form_str(request.form, "rack_code") or None
        location.address = form_str(request.form, "address") or None
        location.description = form_str(request.form, "description") or None
        db.session.commit()
        log_action("edit", "location", location.id, old=old, new=snapshot(location),
                   details={"changed": diff(old, snapshot(location))}, user=current_user, commit=True)
        flash("Площадка обновлена.", "success")
    except ValidationError as exc:
        db.session.rollback()
        flash(str(exc), "danger")
    except IntegrityError:
        db.session.rollback()
        flash("Площадка с таким названием уже существует.", "danger")
    return redirect(url_for("dictionaries.locations"))


@bp.post("/locations/<int:location_id>/delete")
@admin_required
def delete_location(location_id: int):
    location = db.session.get(StorageLocation, location_id)
    if location is None:
        abort(404)
    if location.assets:
        flash("Нельзя удалить площадку: к ней привязаны активы.", "danger")
        return redirect(url_for("dictionaries.locations"))
    old = snapshot(location)
    db.session.delete(location)
    db.session.commit()
    log_action("delete", "location", location_id, old=old, user=current_user, commit=True)
    flash("Площадка удалена.", "info")
    return redirect(url_for("dictionaries.locations"))


@bp.get("/locations")
@login_required
def locations():
    items = StorageLocation.query.order_by(StorageLocation.name).all()
    return render_template("dictionaries/locations.html", items=items)


@bp.post("/types/new")
@admin_required
def create_type():
    try:
        code = form_str(request.form, "code").upper()
        name = form_str(request.form, "name")
        if not code or not name:
            raise ValidationError("Код и название типа обязательны.")
        if StorageType.query.filter_by(code=code).first():
            raise ValidationError("Тип с таким кодом уже существует.")
        storage_type = StorageType(
            code=code,
            name=name,
            category=form_str(request.form, "category", "system"),
            normative_life_months=form_int(
                request.form, "normative_life_months", required=True, min_value=1, max_value=600
            ),
        )
        db.session.add(storage_type)
        db.session.commit()
        log_action("create", "type", storage_type.id, new=snapshot(storage_type), user=current_user, commit=True)
        flash("Тип оборудования добавлен.", "success")
    except ValidationError as exc:
        db.session.rollback()
        flash(str(exc), "danger")
    except IntegrityError:
        db.session.rollback()
        flash("Тип с таким кодом уже существует.", "danger")
    return redirect(url_for("dictionaries.types"))


@bp.post("/types/<int:type_id>/edit")
@admin_required
def update_type(type_id: int):
    storage_type = db.session.get(StorageType, type_id)
    if storage_type is None:
        abort(404)
    old = snapshot(storage_type)
    try:
        storage_type.name = form_str(request.form, "name") or storage_type.name
        storage_type.category = form_str(request.form, "category", storage_type.category)
        storage_type.normative_life_months = form_int(
            request.form, "normative_life_months", required=True, min_value=1, max_value=600
        )
        db.session.commit()
        log_action("edit", "type", storage_type.id, old=old, new=snapshot(storage_type),
                   details={"changed": diff(old, snapshot(storage_type))}, user=current_user, commit=True)
        flash("Тип оборудования обновлён.", "success")
    except ValidationError as exc:
        db.session.rollback()
        flash(str(exc), "danger")
    return redirect(url_for("dictionaries.types"))


@bp.post("/types/<int:type_id>/delete")
@admin_required
def delete_type(type_id: int):
    storage_type = db.session.get(StorageType, type_id)
    if storage_type is None:
        abort(404)
    if storage_type.assets:
        flash("Нельзя удалить тип: к нему привязаны активы.", "danger")
        return redirect(url_for("dictionaries.types"))
    old = snapshot(storage_type)
    db.session.delete(storage_type)
    db.session.commit()
    log_action("delete", "type", type_id, old=old, user=current_user, commit=True)
    flash("Тип оборудования удалён.", "info")
    return redirect(url_for("dictionaries.types"))


@bp.get("/types")
@login_required
def types():
    items = StorageType.query.order_by(StorageType.name).all()
    return render_template("dictionaries/types.html", items=items)
