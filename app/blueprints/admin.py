"""Администрирование: пользователи и роли, журнал аудита, экспорт журнала."""
from __future__ import annotations

import csv
import io
from datetime import date, datetime

from flask import Blueprint, Response, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user

from ..audit import log_action, snapshot
from ..extensions import db
from ..models import ROLES, AuditLog, User, utcnow
from ..security import admin_required, encrypt_text, hash_password
from ..utils import ValidationError, form_str

bp = Blueprint("admin", __name__)


@bp.get("/admin/users")
@admin_required
def users():
    items = User.query.order_by(User.created_at).all()
    return render_template("admin/users.html", users=items, roles=ROLES)


@bp.post("/admin/users/new")
@admin_required
def create_user():
    try:
        email = form_str(request.form, "email").lower()
        full_name = form_str(request.form, "full_name")
        password = request.form.get("password") or ""
        role = form_str(request.form, "role", "storage_engineer")
        if not email or "@" not in email:
            raise ValidationError("Укажите корректную электронную почту.")
        if not full_name:
            raise ValidationError("Укажите ФИО пользователя.")
        if len(password) < 8:
            raise ValidationError("Пароль должен содержать не менее 8 символов.")
        if role not in ROLES:
            raise ValidationError("Недопустимая роль.")
        if User.query.filter(db.func.lower(User.email) == email).first():
            raise ValidationError("Пользователь с такой почтой уже существует.")
        user = User(
            email=email,
            full_name=full_name,
            password_hash=hash_password(password),
            role=role,
        )
        phone = form_str(request.form, "phone")
        if phone:
            user.phone_enc = encrypt_text(phone)
        db.session.add(user)
        db.session.commit()
        log_action("create", "user", user.id, new=snapshot(user), user=current_user, commit=True)
        flash(f"Пользователь {user.email} создан с ролью «{ROLES[role]}».", "success")
    except ValidationError as exc:
        db.session.rollback()
        flash(str(exc), "danger")
    return redirect(url_for("admin.users"))


@bp.post("/admin/users/<int:user_id>/role")
@admin_required
def change_role(user_id: int):
    user = db.session.get(User, user_id)
    if user is None:
        abort(404)
    new_role = form_str(request.form, "role")
    if new_role not in ROLES:
        flash("Недопустимая роль.", "danger")
        return redirect(url_for("admin.users"))
    if user.role == "admin" and new_role != "admin":
        admins = User.query.filter_by(role="admin", is_active_flag=True).count()
        if admins <= 1:
            flash("Нельзя понизить роль последнего активного администратора.", "danger")
            return redirect(url_for("admin.users"))
    old = snapshot(user)
    user.role = new_role
    db.session.commit()
    log_action(
        "role_change",
        "user",
        user.id,
        old={"role": old.get("role")},
        new={"role": new_role},
        details={"user_email": user.email},
        user=current_user,
        commit=True,
    )
    flash(f"Роль пользователя {user.email} изменена на «{ROLES[new_role]}».", "success")
    return redirect(url_for("admin.users"))


@bp.post("/admin/users/<int:user_id>/toggle")
@admin_required
def toggle_user(user_id: int):
    user = db.session.get(User, user_id)
    if user is None:
        abort(404)
    if user.id == current_user.id:
        flash("Нельзя заблокировать собственную учётную запись.", "danger")
        return redirect(url_for("admin.users"))
    if user.role == "admin" and user.is_active:
        admins = User.query.filter_by(role="admin", is_active_flag=True).count()
        if admins <= 1:
            flash("Нельзя заблокировать последнего активного администратора.", "danger")
            return redirect(url_for("admin.users"))
    old = snapshot(user)
    user.is_active_flag = not user.is_active_flag
    db.session.commit()
    log_action(
        "edit",
        "user",
        user.id,
        old={"is_active": old.get("is_active_flag")},
        new={"is_active": user.is_active_flag},
        details={"user_email": user.email},
        user=current_user,
        commit=True,
    )
    flash(
        f"Учётная запись {user.email} {'разблокирована' if user.is_active_flag else 'заблокирована'}.",
        "success",
    )
    return redirect(url_for("admin.users"))


def _audit_query():
    query = AuditLog.query.outerjoin(User, AuditLog.user_id == User.id)
    action = request.args.get("action") or ""
    if action:
        query = query.filter(AuditLog.action == action)
    entity = request.args.get("entity_type") or ""
    if entity:
        query = query.filter(AuditLog.entity_type == entity)
    user_id = request.args.get("user_id", type=int)
    if user_id:
        query = query.filter(AuditLog.user_id == user_id)
    date_from = request.args.get("date_from") or ""
    if date_from:
        try:
            query = query.filter(AuditLog.timestamp >= datetime.fromisoformat(date_from))
        except ValueError:
            pass
    date_to = request.args.get("date_to") or ""
    if date_to:
        try:
            query = query.filter(AuditLog.timestamp <= datetime.fromisoformat(date_to + "T23:59:59"))
        except ValueError:
            pass
    q = (request.args.get("q") or "").strip()
    if q:
        query = query.filter(db.or_(AuditLog.details.ilike(f"%{q}%"), User.email.ilike(f"%{q}%")))
    return query


@bp.get("/admin/audit")
@admin_required
def audit():
    query = _audit_query()
    page = max(1, request.args.get("page", 1, type=int) or 1)
    pagination = query.order_by(AuditLog.timestamp.desc()).paginate(
        page=page, per_page=40, error_out=False
    )
    actions = [row[0] for row in db.session.query(AuditLog.action).distinct().order_by(AuditLog.action)]
    users = User.query.order_by(User.full_name).all()
    return render_template(
        "admin/audit.html",
        pagination=pagination,
        filters=request.args,
        actions=actions,
        users=users,
    )


@bp.get("/admin/audit/export.csv")
@admin_required
def export_audit():
    query = _audit_query().order_by(AuditLog.timestamp.desc()).limit(5000)
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(["id", "timestamp", "user", "action", "entity_type", "entity_id", "ip", "details"])
    for entry in query.all():
        writer.writerow(
            [
                entry.id,
                entry.timestamp.strftime("%Y-%m-%d %H:%M:%S") if entry.timestamp else "",
                entry.user.email if entry.user else "",
                entry.action,
                entry.entity_type or "",
                entry.entity_id or "",
                entry.ip_address or "",
                entry.details or "",
            ]
        )
    log_action("export", "audit_log", None, details={"rows": query.count()}, user=current_user, commit=True)
    return Response(
        "\ufeff" + buffer.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=audit_log.csv"},
    )
