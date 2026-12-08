"""Вход и выход. Неавторизованный пользователь видит только страницу входа и описание системы."""
from __future__ import annotations

from urllib.parse import urlparse

from flask import Blueprint, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_user, logout_user

from ..audit import log_action
from ..extensions import db
from ..models import User, utcnow
from ..security import verify_password

bp = Blueprint("auth", __name__)


def _safe_next(target: str | None) -> str:
    if not target:
        return url_for("main.dashboard")
    parsed = urlparse(target)
    if parsed.netloc or not target.startswith("/") or target.startswith("//"):
        return url_for("main.dashboard")
    return target


@bp.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("main.dashboard"))

    if request.method == "POST":
        email = (request.form.get("email") or "").strip().lower()
        password = request.form.get("password") or ""
        remember = request.form.get("remember") == "on"

        if not email or not password:
            flash("Укажите электронную почту и пароль.", "warning")
            return render_template("auth/login.html", email=email), 400

        user = User.query.filter(db.func.lower(User.email) == email).first()
        if user is None or not verify_password(user.password_hash, password):
            log_action("login", "user", None, details={"email": email, "result": "failed"},
                       commit=True)
            flash("Неверная электронная почта или пароль.", "danger")
            return render_template("auth/login.html", email=email), 401
        if not user.is_active:
            flash("Учётная запись заблокирована. Обратитесь к администратору.", "danger")
            return render_template("auth/login.html", email=email), 403

        login_user(user, remember=remember)
        user.last_login_at = utcnow()
        log_action("login", "user", user.id, details={"email": user.email, "role": user.role},
                   user=user, commit=True)
        flash(f"Добро пожаловать, {user.full_name}!", "success")
        return redirect(_safe_next(request.args.get("next")))

    return render_template("auth/login.html", email="")


@bp.post("/logout")
def logout():
    if current_user.is_authenticated:
        log_action("logout", "user", current_user.id, user=current_user, commit=True)
        logout_user()
    flash("Вы вышли из системы.", "info")
    return redirect(url_for("auth.login"))
