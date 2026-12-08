"""Фабрика Flask-приложения."""
from __future__ import annotations

import json
from datetime import date, datetime

from flask import Flask, flash, redirect, render_template, request, url_for
from flask_login import current_user

from .config import Config
from .extensions import csrf, db, login_manager
from .mongo import MongoStore


def create_app(config_class=Config, test_config: dict | None = None) -> Flask:
    app = Flask(__name__, instance_relative_config=False)
    app.config.from_object(config_class)
    if test_config:
        app.config.update(test_config)

    # Каталоги времени выполнения.
    for directory in (app.config["DATA_DIR"], app.config["UPLOAD_FOLDER"], app.config["BACKUP_DIR"]):
        directory.mkdir(parents=True, exist_ok=True)

    db.init_app(app)
    login_manager.init_app(app)
    csrf.init_app(app)

    # MongoDB: при недоступности приложение продолжает работать.
    mongo = None
    if app.config.get("MONGO_ENABLED", True):
        mongo = MongoStore(
            app.config["MONGO_URI"],
            app.config["MONGO_DB"],
            app.config.get("MONGO_TIMEOUT_MS", 1500),
        )
    app.extensions["mongo"] = mongo

    # Blueprint'ы.
    from .blueprints.admin import bp as admin_bp
    from .blueprints.analytics import bp as analytics_bp
    from .blueprints.assets import bp as assets_bp
    from .blueprints.auth import bp as auth_bp
    from .blueprints.backup import bp as backup_bp
    from .blueprints.dictionaries import bp as dictionaries_bp
    from .blueprints.imports import bp as imports_bp
    from .blueprints.main import bp as main_bp
    from .blueprints.maintenance import bp as maintenance_bp
    from .blueprints.retention import bp as retention_bp

    for blueprint in (
        auth_bp,
        main_bp,
        assets_bp,
        maintenance_bp,
        dictionaries_bp,
        imports_bp,
        analytics_bp,
        retention_bp,
        backup_bp,
        admin_bp,
    ):
        app.register_blueprint(blueprint)

    _register_template_helpers(app)
    _register_error_handlers(app)
    _register_security_headers(app)

    with app.app_context():
        from .models import AuditLog, DeletionRequest, StorageAsset, User  # noqa: F401
        from .services.retention import ensure_default_rules

        db.create_all()
        try:
            ensure_default_rules()
        except Exception:  # pragma: no cover - защита при гонке инициализации
            db.session.rollback()

    @app.teardown_appcontext
    def _remove_session(exception=None):
        db.session.remove()

    return app


# ---------------------------------------------------------------------------
# Шаблонные фильтры и контекст
# ---------------------------------------------------------------------------

def _fmt_dt(value, fmt: str = "%d.%m.%Y %H:%M"):
    if value is None:
        return "—"
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return value
    if isinstance(value, date) and not isinstance(value, datetime):
        return value.strftime("%d.%m.%Y")
    return value.strftime(fmt)


def _fmt_date(value):
    if value is None:
        return "—"
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return value
    return value.strftime("%d.%m.%Y")


def _fmt_money(value):
    try:
        number = float(value or 0)
    except (TypeError, ValueError):
        return "—"
    return f"{number:,.2f}".replace(",", " ").replace(".", ",") + " ₽"


def _fmt_tb(value, digits: int = 2):
    if value is None:
        return "—"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "—"
    text = f"{number:,.{digits}f}".replace(",", " ").replace(".", ",")
    return f"{text} ТБ"


def _fmt_pct(value, digits: int = 1):
    if value is None:
        return "—"
    try:
        return f"{float(value) * 100:.{digits}f}".replace(".", ",") + " %"
    except (TypeError, ValueError):
        return "—"


def _fmt_num(value, digits: int = 2):
    if value is None:
        return "—"
    try:
        return f"{float(value):,.{digits}f}".replace(",", " ").replace(".", ",")
    except (TypeError, ValueError):
        return str(value)


def _json_loads_filter(value, default=None):
    if not value:
        return default
    try:
        return json.loads(value)
    except (json.JSONDecodeError, TypeError):
        return default


def _register_template_helpers(app: Flask) -> None:
    app.jinja_env.filters["dt"] = _fmt_dt
    app.jinja_env.filters["d"] = _fmt_date
    app.jinja_env.filters["money"] = _fmt_money
    app.jinja_env.filters["tb"] = _fmt_tb
    app.jinja_env.filters["pct"] = _fmt_pct
    app.jinja_env.filters["num"] = _fmt_num
    app.jinja_env.filters["json_loads"] = _json_loads_filter

    from .security import mask_phone

    app.jinja_env.filters["mask_phone"] = mask_phone

    from .models import (
        ASSET_STATUSES,
        DELETE_STATUSES,
        EVENT_TYPES,
        MAINTENANCE_STATUSES,
        RETENTION_CATEGORIES,
        ROLES,
        SANITIZATION_METHODS,
        SERVICE_TYPES,
        TYPE_CATEGORIES,
    )

    enums = {
        "ROLES": ROLES,
        "ASSET_STATUSES": ASSET_STATUSES,
        "EVENT_TYPES": EVENT_TYPES,
        "SERVICE_TYPES": SERVICE_TYPES,
        "MAINTENANCE_STATUSES": MAINTENANCE_STATUSES,
        "RETENTION_CATEGORIES": RETENTION_CATEGORIES,
        "SANITIZATION_METHODS": SANITIZATION_METHODS,
        "TYPE_CATEGORIES": TYPE_CATEGORIES,
        "DELETE_STATUSES": DELETE_STATUSES,
    }

    @app.context_processor
    def inject_globals():
        mongo = app.extensions.get("mongo")
        mongo_available = bool(mongo and mongo.available())
        pending_requests = 0
        if current_user.is_authenticated and getattr(current_user, "is_admin", False):
            try:
                from .models import DeletionRequest

                pending_requests = DeletionRequest.query.filter_by(status="pending").count()
            except Exception:  # pragma: no cover
                pending_requests = 0
        return {
            "enums": enums,
            "mongo_available": mongo_available,
            "mongo_status": (mongo.status() if mongo and mongo_available else {"available": False}),
            "today": date.today(),
            "pending_deletions": pending_requests,
        }


def _register_error_handlers(app: Flask) -> None:
    @app.errorhandler(403)
    def forbidden(error):
        return render_template("errors/403.html", error=error), 403

    @app.errorhandler(404)
    def not_found(error):
        return render_template("errors/404.html", error=error), 404

    @app.errorhandler(413)
    def too_large(error):
        flash("Файл слишком большой: максимальный размер — 8 МБ.", "danger")
        return render_template("errors/413.html", error=error), 413

    @app.errorhandler(500)
    def server_error(error):
        db.session.rollback()
        app.logger.exception("Внутренняя ошибка: %s", error)
        return render_template("errors/500.html", error=error), 500

    @app.errorhandler(Exception)
    def unhandled_exception(error):
        from werkzeug.exceptions import HTTPException

        if isinstance(error, HTTPException):
            return error
        db.session.rollback()
        app.logger.exception("Необработанная ошибка")
        return render_template("errors/500.html", error=error), 500


def _register_security_headers(app: Flask) -> None:
    @app.after_request
    def _headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; font-src 'self'; connect-src 'self'",
        )
        return response
