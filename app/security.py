"""Безопасность: пароли, шифрование чувствительных полей, ролевые декораторы."""
from __future__ import annotations

from functools import wraps

from cryptography.fernet import Fernet, InvalidToken
from flask import abort, current_app, flash, redirect, url_for
from flask_login import current_user
from werkzeug.security import check_password_hash, generate_password_hash


# ---------------------------------------------------------------------------
# Пароли
# ---------------------------------------------------------------------------

def hash_password(password: str) -> str:
    """PBKDF2-SHA256 с солью; открытый пароль нигде не сохраняется."""
    return generate_password_hash(password, method="pbkdf2:sha256:260000")


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return check_password_hash(password_hash, password)
    except (ValueError, TypeError):
        return False


# ---------------------------------------------------------------------------
# Шифрование (Fernet)
# ---------------------------------------------------------------------------

def _fernet() -> Fernet:
    key = current_app.config["FERNET_KEY"]
    if isinstance(key, str):
        key = key.encode("utf-8")
    return Fernet(key)


def encrypt_text(value: str | None) -> str | None:
    """Шифрует строку. Пустые значения остаются пустыми."""
    if value is None or str(value).strip() == "":
        return None
    return _fernet().encrypt(str(value).encode("utf-8")).decode("ascii")


def decrypt_text(token: str | None) -> str:
    """Расшифровывает строку. При повреждении ключа возвращает заглушку, не падает."""
    if not token:
        return ""
    try:
        return _fernet().decrypt(token.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, TypeError):
        return "«данные недоступны: неверный ключ шифрования»"


def mask_secret(value: str | None, visible: bool = False) -> str:
    if not value:
        return "—"
    if visible:
        return decrypt_text(value)
    return "••••••"


def mask_phone(value: str | None) -> str:
    phone = decrypt_text(value) if value else ""
    if not phone:
        return "—"
    digits = "".join(ch for ch in phone if ch.isdigit())
    if len(digits) < 6:
        return "••••••"
    return f"+{digits[0]} ({digits[1:4]}) •••-{digits[-2:]}"


# ---------------------------------------------------------------------------
# Ролевые декораторы
# ---------------------------------------------------------------------------

def _deny(message: str):
    flash(message, "danger")
    return redirect(url_for("main.dashboard"))


def admin_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if not current_user.is_authenticated:
            return current_app.login_manager.unauthorized()
        if not current_user.is_admin:
            return _deny("Недостаточно прав: действие доступно только администратору.")
        return view(*args, **kwargs)

    return wrapper


def engineer_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if not current_user.is_authenticated:
            return current_app.login_manager.unauthorized()
        if current_user.role not in ("admin", "storage_engineer"):
            abort(403)
        return view(*args, **kwargs)

    return wrapper
