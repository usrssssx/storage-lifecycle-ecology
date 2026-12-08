"""Журнал аудита: фиксация пользователя, времени, характера изменения, старых/новых значений."""
from __future__ import annotations

import json
from typing import Any

from flask import current_app, request
from flask_login import current_user
from sqlalchemy import inspect as sa_inspect

from .extensions import db
from .models import AuditLog


def _json_safe(value: Any):
    """Приводит значения к JSON-сериализуемому виду."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(v) for v in value]
    return str(value)


def snapshot(obj) -> dict:
    """Словарь «поле → значение» для сущности SQLAlchemy (без служебных полей)."""
    if obj is None:
        return {}
    mapper = sa_inspect(obj).mapper
    data: dict[str, Any] = {}
    for column in mapper.columns:
        key = column.key
        if key in {"password_hash"}:
            continue
        try:
            data[key] = _json_safe(getattr(obj, key))
        except Exception:  # pragma: no cover - защитный код
            data[key] = "«недоступно»"
    return data


def log_action(
    action: str,
    entity_type: str | None = None,
    entity_id: int | None = None,
    old: dict | None = None,
    new: dict | None = None,
    details: dict | None = None,
    user=None,
    commit: bool = False,
) -> AuditLog:
    """Пишет запись в журнал аудита.

    old/new — снимки сущности до и после изменения; details — произвольный контекст.
    """
    actor = user if user is not None else (current_user if getattr(current_user, "is_authenticated", False) else None)
    payload: dict[str, Any] = {}
    if old is not None:
        payload["old"] = _json_safe(old)
    if new is not None:
        payload["new"] = _json_safe(new)
    if details:
        payload["details"] = _json_safe(details)
    ip = None
    try:
        ip = request.headers.get("X-Forwarded-For", request.remote_addr)
        if ip and "," in ip:
            ip = ip.split(",")[0].strip()
    except RuntimeError:  # вне контекста запроса (скрипты)
        ip = None

    try:
        actor_id = getattr(actor, "id", None)
    except Exception:  # объект мог быть отсоединён от сессии (например, после восстановления БД)
        actor_id = None

    entry = AuditLog(
        user_id=actor_id,
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        details=json.dumps(payload, ensure_ascii=False) if payload else None,
        ip_address=ip,
    )
    db.session.add(entry)
    if commit:
        try:
            db.session.commit()
        except Exception:  # pragma: no cover
            db.session.rollback()
            current_app.logger.exception("Не удалось записать журнал аудита")
    return entry


def diff(old: dict, new: dict) -> dict:
    """Возвращает только изменившиеся поля."""
    changed = {}
    for key, value in new.items():
        if old.get(key) != value:
            changed[key] = {"old": old.get(key), "new": value}
    return changed
