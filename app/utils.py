"""Вспомогательные функции валидации и форматирования."""
from __future__ import annotations

import json
from datetime import date, datetime


class ValidationError(ValueError):
    """Ошибка валидации пользовательского ввода (сообщение показывается пользователю)."""


def form_str(form, key: str, default: str = "") -> str:
    value = form.get(key, default)
    return str(value).strip() if value is not None else default


def form_int(form, key: str, default: int | None = None, required: bool = False,
             min_value: int | None = None, max_value: int | None = None) -> int | None:
    raw = form.get(key)
    if raw is None or str(raw).strip() == "":
        if required:
            raise ValidationError(f"Поле «{key}» обязательно для заполнения.")
        return default
    try:
        value = int(float(str(raw).replace(",", ".")))
    except (TypeError, ValueError):
        raise ValidationError(f"Поле «{key}» должно быть целым числом.")
    if min_value is not None and value < min_value:
        raise ValidationError(f"Поле «{key}» не может быть меньше {min_value}.")
    if max_value is not None and value > max_value:
        raise ValidationError(f"Поле «{key}» не может быть больше {max_value}.")
    return value


def form_float(form, key: str, default: float | None = None, required: bool = False,
               min_value: float | None = None, max_value: float | None = None) -> float | None:
    raw = form.get(key)
    if raw is None or str(raw).strip() == "":
        if required:
            raise ValidationError(f"Поле «{key}» обязательно для заполнения.")
        return default
    try:
        value = float(str(raw).replace(",", ".").replace(" ", ""))
    except (TypeError, ValueError):
        raise ValidationError(f"Поле «{key}» должно быть числом.")
    if min_value is not None and value < min_value:
        raise ValidationError(f"Поле «{key}» не может быть меньше {min_value}.")
    if max_value is not None and value > max_value:
        raise ValidationError(f"Поле «{key}» не может быть больше {max_value}.")
    return value


def form_date(form, key: str, required: bool = False) -> date | None:
    raw = form.get(key)
    if raw is None or str(raw).strip() == "":
        if required:
            raise ValidationError(f"Поле «{key}» обязательно для заполнения.")
        return None
    text = str(raw).strip()
    for fmt in ("%Y-%m-%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValidationError(f"Поле «{key}»: некорректная дата «{text}» (ожидается ГГГГ-ММ-ДД).")


def form_datetime(form, key: str, required: bool = False) -> datetime | None:
    raw = form.get(key)
    if raw is None or str(raw).strip() == "":
        if required:
            raise ValidationError(f"Поле «{key}» обязательно для заполнения.")
        return None
    text = str(raw).strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    raise ValidationError(f"Поле «{key}»: некорректные дата и время.")


def form_bool(form, key: str, default: bool = False) -> bool:
    raw = form.get(key)
    if raw is None:
        return default
    return str(raw).lower() in {"1", "true", "on", "yes", "да"}


def safe_json_loads(text: str | None, default=None):
    if not text:
        return default
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return default
