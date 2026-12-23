"""Профильная задача: метрики экологичности (токсичности) реестра данных.

Реализует четыре группы нормированных метрик в [0;1], интегральный индекс E,
анализ чувствительности весов, перечень кандидатов на архивирование/удаление
и рекомендации с прогнозом эффекта.

Формулы и обоснование — docs/КОНТРАКТ.md, §8; фактические числа — docs/РЕЗУЛЬТАТЫ.md.
Все компонентные метрики ориентированы так: 0 — экологично, 1 — максимально токсично.
"""
from __future__ import annotations

import math
import statistics
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

from flask import current_app
from sqlalchemy import func

from ..extensions import db
from ..models import (
    AppSetting,
    LifecycleEvent,
    MaintenanceRecord,
    StorageAsset,
    StorageType,
    compute_asset_risk,
    utcnow,
)

# ---------------------------------------------------------------------------
# Веса и профили чувствительности
# ---------------------------------------------------------------------------

BASE_WEIGHTS = {"volume": 0.15, "redundancy": 0.30, "relevance": 0.30, "quality": 0.25}

SENSITIVITY_PROFILES = [
    ("equal", "Равные веса", {"volume": 0.25, "redundancy": 0.25, "relevance": 0.25, "quality": 0.25}),
    ("redundancy_heavy", "Приоритет избыточности", {"volume": 0.15, "redundancy": 0.40, "relevance": 0.25, "quality": 0.20}),
    ("relevance_heavy", "Приоритет актуальности", {"volume": 0.15, "redundancy": 0.25, "relevance": 0.40, "quality": 0.20}),
    ("quality_heavy", "Приоритет качества", {"volume": 0.15, "redundancy": 0.20, "relevance": 0.20, "quality": 0.45}),
    ("volume_heavy", "Приоритет объёма", {"volume": 0.40, "redundancy": 0.20, "relevance": 0.20, "quality": 0.20}),
]

GROUP_TITLES = {
    "volume": "Объёмные метрики",
    "redundancy": "Метрики избыточности",
    "relevance": "Метрики актуальности",
    "quality": "Метрики качества",
}

DEFAULT_WEIGHTS = {"volume": 0.15, "redundancy": 0.30, "relevance": 0.30, "quality": 0.25}


def e_from_scores(scores: dict[str, float | None], weights: dict[str, float]) -> float | None:
    """E = Σ w_i·m_i c перераспределением весов отсутствующих групп."""
    available = {k: v for k, v in scores.items() if v is not None}
    if not available:
        return None
    total_w = sum(weights.get(k, 0.0) for k in available)
    if total_w <= 0:
        return None
    value = sum(weights[k] * available[k] for k in available) / total_w
    return round(max(0.0, min(1.0, value)), 4)


def grade_for(e: float | None) -> dict:
    """Качественная шкала индекса токсичности."""
    if e is None:
        return {"key": "none", "title": "Нет данных", "css": "secondary"}
    if e < 0.25:
        return {"key": "good", "title": "Экологично", "css": "success"}
    if e < 0.45:
        return {"key": "fair", "title": "Удовлетворительно", "css": "info"}
    if e < 0.65:
        return {"key": "high", "title": "Повышенная токсичность", "css": "warning"}
    return {"key": "critical", "title": "Критическая токсичность", "css": "danger"}


def _clamp(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def _mean(values) -> float | None:
    data = [v for v in values if v is not None]
    if not data:
        return None
    return round(statistics.fmean(data), 4)


def _setting_float(key: str, default: float) -> float:
    return AppSetting.get_float(key, default)


def _setting_int(key: str, default: int) -> int:
    return AppSetting.get_int(key, default)


def _to_datetime(value) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None) if value.tzinfo else value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.replace(tzinfo=None) if parsed.tzinfo else parsed
    except ValueError:
        return None


def _month_key(dt: datetime) -> str:
    return dt.strftime("%Y-%m")


def _month_label(key: str) -> str:
    months = ["янв", "фев", "мар", "апр", "май", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"]
    try:
        year, month = key.split("-")
        return f"{months[int(month) - 1]} {year[2:]}"
    except (ValueError, IndexError):
        return key


# ---------------------------------------------------------------------------
# Сбор контекста
# ---------------------------------------------------------------------------

def build_context(as_of: date | None = None, mongo=None) -> dict:
    """Собирает данные для расчёта метрик (с учётом среза as_of)."""
    as_of = as_of or date.today()
    as_of_end = datetime.combine(as_of, datetime.max.time())

    assets = (
        db.session.query(StorageAsset)
        .filter(StorageAsset.deleted_at.is_(None))
        .order_by(StorageAsset.id)
        .all()
    )
    # Исторический срез: активы, ещё не введённые в эксплуатацию на дату as_of, не учитываются.
    # Для текущего среза включаются все активы, в том числе с ошибочной будущей датой ввода
    # (это нарушение правил предметной области, оно должно попадать в метрику качества).
    is_current = as_of >= date.today()
    scoped = [
        a
        for a in assets
        if is_current
        or a.commissioned_at is None
        or datetime.combine(a.commissioned_at, datetime.min.time()) <= as_of_end
    ]

    events = (
        db.session.query(LifecycleEvent)
        .filter(LifecycleEvent.event_at <= as_of_end)
        .order_by(LifecycleEvent.event_at)
        .all()
    )
    events_by_asset: dict[int, list[LifecycleEvent]] = defaultdict(list)
    for event in events:
        events_by_asset[event.asset_id].append(event)

    maintenance = db.session.query(MaintenanceRecord).all()
    maintenance_by_asset: dict[int, list[MaintenanceRecord]] = defaultdict(list)
    for record in maintenance:
        maintenance_by_asset[record.asset_id].append(record)

    telemetry: list[dict] = []
    if mongo is not None:
        telemetry = [
            doc
            for doc in mongo.telemetry_for_metrics()
            if (_to_datetime(doc.get("captured_at")) or datetime.min) <= as_of_end
        ]
    latest_map: dict[int, dict] = {}
    telemetry_by_asset: dict[int, list[dict]] = defaultdict(list)
    for doc in sorted(telemetry, key=lambda d: _to_datetime(d.get("captured_at")) or datetime.min):
        asset_id = doc.get("asset_id")
        if asset_id is None:
            continue
        telemetry_by_asset[int(asset_id)].append(doc)
        latest_map[int(asset_id)] = doc

    return {
        "as_of": as_of,
        "assets": scoped,
        "all_assets_count": len(assets),
        "events": events,
        "events_by_asset": events_by_asset,
        "maintenance": maintenance,
        "maintenance_by_asset": maintenance_by_asset,
        "telemetry": telemetry,
        "telemetry_by_asset": telemetry_by_asset,
        "latest_map": latest_map,
        "mongo_available": mongo is not None and mongo.available(),
        "dark_days": _setting_int("dark_data_days", 180),
    }


def last_seen_map(context: dict) -> dict[int, datetime]:
    """Последнее обращение: max(asset.last_seen_at, событие, снимок телеметрии)."""
    result: dict[int, datetime] = {}
    for asset in context["assets"]:
        candidates = [
            _to_datetime(asset.last_seen_at),
        ]
        for event in context["events_by_asset"].get(asset.id, []):
            candidates.append(_to_datetime(event.event_at))
        for doc in context["telemetry_by_asset"].get(asset.id, []):
            candidates.append(_to_datetime(doc.get("captured_at")))
        valid = [c for c in candidates if c is not None]
        result[asset.id] = max(valid) if valid else _to_datetime(asset.created_at) or datetime.min
    return result


# ---------------------------------------------------------------------------
# Группы метрик
# ---------------------------------------------------------------------------

def _volume_group(context: dict) -> dict:
    assets = context["assets"]
    leaves = [a for a in assets if not any(child.deleted_at is None for child in a.children)]
    capacity = sum(float(a.capacity_tb or 0) for a in leaves)
    used = sum(float(a.used_tb or 0) for a in leaves)

    # Наблюдаемая заполненность по телеметрии (последний снимок каждого актива).
    usable_t = used_t = 0.0
    for asset_id, doc in context["latest_map"].items():
        cap = (doc.get("capacity") or {})
        usable_t += float(cap.get("usable_tb") or 0)
        used_t += float(cap.get("used_tb") or 0)
    if usable_t > 0:
        fill_ratio = _clamp(used_t / usable_t)
        fill_source = "телеметрия"
    elif capacity > 0:
        fill_ratio = _clamp(used / capacity)
        fill_source = "реестр (used_tb)"
    else:
        fill_ratio = None
        fill_source = "нет данных"

    v1 = _clamp(1.0 - fill_ratio) if fill_ratio is not None else None

    # V2: средний месячный прирост занятого объёма за последние 6 месяцев.
    monthly_used: dict[str, float] = {}
    for asset_id, docs in context["telemetry_by_asset"].items():
        for doc in docs:
            dt = _to_datetime(doc.get("captured_at"))
            cap = doc.get("capacity") or {}
            if dt is None:
                continue
            key = _month_key(dt)
            monthly_used[key] = monthly_used.get(key, 0.0) + float(cap.get("used_tb") or 0)
    growth = None
    keys = sorted(monthly_used)[-7:]
    if len(keys) >= 2:
        rates = []
        for prev, cur in zip(keys, keys[1:]):
            if monthly_used[prev] > 0:
                rates.append((monthly_used[cur] - monthly_used[prev]) / monthly_used[prev])
        if rates:
            avg_growth = statistics.fmean(rates)
            growth = round(avg_growth, 4)
    v2 = _clamp(max(0.0, growth) / 0.05) if growth is not None else None

    # V3: концентрация ёмкости по типам (нормированная HHI).
    capacity_by_type: dict[str, float] = defaultdict(float)
    for asset in leaves:
        code = asset.type.code if asset.type else "UNKNOWN"
        capacity_by_type[code] += float(asset.capacity_tb or 0)
    total_cap = sum(capacity_by_type.values())
    shares = [value / total_cap for value in capacity_by_type.values() if value > 0] if total_cap > 0 else []
    v3 = None
    hhi = None
    if len(shares) >= 2:
        hhi = sum(s * s for s in shares)
        n = len(shares)
        v3 = _clamp((hhi - 1 / n) / (1 - 1 / n))

    metrics = [
        _metric("V1", "Избыточное резервирование ёмкости", v1, "1 − U/C: доля выделенной, но не занятой ёмкости", fill_ratio),
        _metric("V2", "Темп роста объёма", v2, "min(1, g/0,05): средний месячный прирост занятого объёма", growth),
        _metric("V3", "Концентрация объёма по типам", v3, "(HHI−1/n)/(1−1/n): риск монокультуры хранения", hhi),
    ]
    return {
        "key": "volume",
        "title": GROUP_TITLES["volume"],
        "metrics": metrics,
        "score": _mean([m["value"] for m in metrics]),
        "facts": {
            "capacity_tb": round(capacity, 2),
            "used_tb": round(used, 2),
            "fill_ratio": round(fill_ratio, 4) if fill_ratio is not None else None,
            "fill_source": fill_source,
            "avg_monthly_growth": growth,
            "hhi": round(hhi, 4) if hhi is not None else None,
        },
    }


def _duplicate_analysis(assets: list[StorageAsset]) -> dict:
    """Дубликаты (serial + checksum) и версии (тот же serial, другая версия)."""
    by_serial: dict[str, list[StorageAsset]] = defaultdict(list)
    for asset in assets:
        serial = (asset.serial_number or "").strip()
        if serial:
            by_serial[serial].append(asset)

    duplicate_ids: set[int] = set()
    duplicate_groups: list[dict] = []
    for serial, group in by_serial.items():
        if len(group) < 2:
            continue
        by_checksum: dict[str, list[StorageAsset]] = defaultdict(list)
        for asset in group:
            checksum = (asset.checksum_sha256 or "").strip()
            if checksum:
                by_checksum[checksum].append(asset)
        for checksum, exact in by_checksum.items():
            if len(exact) > 1:
                extras = exact[1:]
                duplicate_ids.update(a.id for a in extras)
                duplicate_groups.append(
                    {
                        "serial_number": serial,
                        "checksum_sha256": checksum,
                        "count": len(exact),
                        "inventory_numbers": [a.inventory_number for a in exact],
                        "primary": exact[0].inventory_number,
                    }
                )

    version_ids: set[int] = set()
    for serial, group in by_serial.items():
        checksums = {(a.checksum_sha256 or "").strip() for a in group if (a.checksum_sha256 or "").strip()}
        # Группа только из полных дубликатов (одинаковая контрольная сумма) не даёт версий.
        if len(group) > 1 and len(checksums) > 1:
            for asset in group:
                if asset.id not in duplicate_ids:
                    version_ids.add(asset.id)

    return {
        "duplicate_ids": duplicate_ids,
        "duplicate_groups": duplicate_groups,
        "version_ids": version_ids,
    }


def _telemetry_redundancy(context: dict) -> dict:
    """Повторные/производные снимки телеметрии."""
    seen_keys: set[tuple] = set()
    fingerprints: dict[int, set[tuple]] = defaultdict(set)
    duplicates = 0
    total = 0
    for doc in context["telemetry"]:
        asset_id = doc.get("asset_id")
        if asset_id is None:
            continue
        total += 1
        captured = _to_datetime(doc.get("captured_at"))
        key = (int(asset_id), captured.isoformat() if captured else None)
        cap = doc.get("capacity") or {}
        health = doc.get("health") or {}
        fingerprint = (
            round(float(cap.get("usable_tb") or 0), 3),
            round(float(cap.get("used_tb") or 0), 3),
            int(health.get("smart_alerts") or 0),
            round(float(health.get("wear_used") or 0), 3),
        )
        is_duplicate = key in seen_keys or fingerprint in fingerprints[int(asset_id)]
        seen_keys.add(key)
        fingerprints[int(asset_id)].add(fingerprint)
        if is_duplicate:
            duplicates += 1
    return {"duplicates": duplicates, "total": total, "share": (duplicates / total) if total else None}


def _redundancy_group(context: dict, dup_analysis: dict, telemetry_info: dict) -> dict:
    assets = context["assets"]
    total = len(assets) or 1
    r1 = len(dup_analysis["duplicate_ids"]) / total if assets else None
    r2 = len(dup_analysis["version_ids"]) / total if assets else None
    r3 = telemetry_info["share"]

    metrics = [
        _metric("R1", "Доля дубликатов записей", r1, "|D|/|A|: совпадение serial_number и checksum_sha256", len(dup_analysis["duplicate_ids"])),
        _metric("R2", "Доля записей-версий", r2, "|V|/|A|: тот же объект в другой версии записи", len(dup_analysis["version_ids"])),
        _metric("R3", "Доля производных снимков", r3, "|T_dup|/|T|: повторы (asset_id, captured_at) или идентичные показатели", telemetry_info["duplicates"]),
    ]
    if not context["mongo_available"]:
        metrics[2]["note"] = "MongoDB недоступна — неполные данные"
    return {
        "key": "redundancy",
        "title": GROUP_TITLES["redundancy"],
        "metrics": metrics,
        "score": _mean([m["value"] for m in metrics]),
        "facts": {
            "duplicates": len(dup_analysis["duplicate_ids"]),
            "duplicate_groups": len(dup_analysis["duplicate_groups"]),
            "versions": len(dup_analysis["version_ids"]),
            "telemetry_total": telemetry_info["total"],
            "telemetry_duplicates": telemetry_info["duplicates"],
        },
    }


def _relevance_group(context: dict, seen: dict[int, datetime]) -> dict:
    assets = context["assets"]
    now = datetime.combine(context["as_of"], datetime.max.time())
    dark_days = context["dark_days"]
    total = len(assets)

    dark_ids = [a.id for a in assets if (now - seen.get(a.id, datetime.min)).days > dark_days]
    a1 = len(dark_ids) / total if total else None

    ages = [a.age_days for a in assets]
    mean_age = statistics.fmean(ages) if ages else None
    max_age = max(ages) if ages else None
    a2 = _clamp(mean_age / (365 * 5)) if mean_age is not None else None
    a3 = _clamp(max_age / (365 * 10)) if max_age is not None else None

    expired_ids = [a.id for a in assets if a.warranty_expired or a.life_exhausted]
    a4 = len(expired_ids) / total if total else None

    metrics = [
        _metric("A1", "Доля «тёмных» данных", a1, f"доля активов без обращений более {dark_days} дней", len(dark_ids)),
        _metric("A2", "Средний возраст записи", a2, "mean(age)/(365·5 лет)", round(mean_age, 1) if mean_age is not None else None),
        _metric("A3", "Максимальный возраст записи", a3, "max(age)/(365·10 лет)", max_age),
        _metric("A4", "Истёкшая гарантия/ресурс", a4, "доля активов с истёкшей гарантией или выработанным нормативом", len(expired_ids)),
    ]
    return {
        "key": "relevance",
        "title": GROUP_TITLES["relevance"],
        "metrics": metrics,
        "score": _mean([m["value"] for m in metrics]),
        "facts": {
            "dark_count": len(dark_ids),
            "dark_ids": dark_ids,
            "mean_age_days": round(mean_age, 1) if mean_age is not None else None,
            "max_age_days": max_age,
            "expired_count": len(expired_ids),
            "expired_ids": expired_ids,
            "retention_expired_ids": [
                a.id
                for a in assets
                if a.archived_at
                and (now - _to_datetime(a.archived_at)).days > _setting_int("default_retention_days", 730)
            ],
        },
    }


def _quality_group(context: dict) -> dict:
    assets = context["assets"]
    maintenance_by_asset = context["maintenance_by_asset"]
    total = len(assets)
    today = context["as_of"]

    missing = []
    violations = []
    contradictions = []
    no_checksum = 0
    for asset in assets:
        required_empty = (
            not (asset.inventory_number or "").strip()
            or not (asset.serial_number or "").strip()
            or asset.commissioned_at is None
            or asset.type_id is None
            or asset.location_id is None
        )
        if required_empty:
            missing.append(asset.id)
        if not (asset.checksum_sha256 or "").strip():
            no_checksum += 1

        rules_broken = False
        if asset.commissioned_at and asset.warranty_until:
            if asset.commissioned_at > asset.warranty_until:
                rules_broken = True
        if (asset.capacity_tb or 0) > 0 and (asset.used_tb or 0) > (asset.capacity_tb or 0):
            rules_broken = True
        if (asset.capacity_tb or 0) < 0 or (asset.used_tb or 0) < 0 or (asset.purchase_cost_rub or 0) < 0:
            rules_broken = True
        if asset.commissioned_at and asset.commissioned_at > today:
            rules_broken = True
        if rules_broken:
            violations.append(asset.id)

        if asset.status == "retired":
            planned = [
                r
                for r in maintenance_by_asset.get(asset.id, [])
                if r.status == "planned" and (r.completed_at is None)
            ]
            if planned:
                contradictions.append(asset.id)

    q1 = len(missing) / total if total else None
    q2 = len(violations) / total if total else None
    q3 = len(contradictions) / total if total else None
    q4 = no_checksum / total if total else None

    metrics = [
        _metric("Q1", "Пустые обязательные поля", q1, "доля записей с незаполненными обязательными полями", len(missing)),
        _metric("Q2", "Нарушения правил предметной области", q2, "дата ввода позже гарантии, занято больше доступного, отрицательные значения", len(violations)),
        _metric("Q3", "Противоречия статусов", q3, "статус «списан», но есть запланированное ТО", len(contradictions)),
        _metric("Q4", "Отсутствие контрольной суммы", q4, "доля записей без SHA-256", no_checksum),
    ]
    return {
        "key": "quality",
        "title": GROUP_TITLES["quality"],
        "metrics": metrics,
        "score": _mean([m["value"] for m in metrics]),
        "facts": {
            "missing_ids": missing,
            "violation_ids": violations,
            "contradiction_ids": contradictions,
            "no_checksum": no_checksum,
        },
    }


def _metric(code: str, title: str, value, description: str, raw=None) -> dict:
    return {
        "code": code,
        "title": title,
        "value": round(value, 4) if value is not None else None,
        "available": value is not None,
        "description": description,
        "raw": round(raw, 4) if isinstance(raw, float) else raw,
    }


# ---------------------------------------------------------------------------
# Распределения и динамика
# ---------------------------------------------------------------------------

def _distributions(context: dict) -> dict:
    assets = context["assets"]
    by_type: dict[str, dict] = {}
    by_location: dict[str, dict] = {}
    for asset in assets:
        type_name = asset.type.name if asset.type else "Без типа"
        loc_name = asset.location.name if asset.location else "Без площадки"
        for target, name in ((by_type, type_name), (by_location, loc_name)):
            row = target.setdefault(name, {"name": name, "assets": 0, "capacity_tb": 0.0, "used_tb": 0.0})
            row["assets"] += 1
            row["capacity_tb"] += float(asset.capacity_tb or 0)
            row["used_tb"] += float(asset.used_tb or 0)
    for rows in (by_type, by_location):
        for row in rows.values():
            row["capacity_tb"] = round(row["capacity_tb"], 2)
            row["used_tb"] = round(row["used_tb"], 2)
    return {
        "by_type": sorted(by_type.values(), key=lambda r: -r["capacity_tb"]),
        "by_location": sorted(by_location.values(), key=lambda r: -r["capacity_tb"]),
    }


def monthly_dynamics(context: dict) -> dict:
    """Динамика объёма: накопительная ёмкость реестра и занятость по телеметрии."""
    as_of = context["as_of"]
    months: list[str] = []
    cursor = date(as_of.year, as_of.month, 1)
    for _ in range(12):
        months.append(cursor.strftime("%Y-%m"))
        cursor = date(cursor.year - 1, 12, 1) if cursor.month == 1 else date(cursor.year, cursor.month - 1, 1)
    months = list(reversed(months))

    leaf_ids = {
        asset.id
        for asset in context["assets"]
        if not any(child.deleted_at is None for child in asset.children)
    }
    registry_capacity = []
    registry_assets = []
    for month in months:
        last_day = _month_end(month)
        cap = 0.0
        count = 0
        for asset in context["assets"]:
            if asset.commissioned_at is None or asset.commissioned_at <= last_day:
                count += 1
                if asset.id in leaf_ids:
                    cap += float(asset.capacity_tb or 0)
        registry_capacity.append(round(cap, 2))
        registry_assets.append(count)

    used_by_month = defaultdict(float)
    fill_by_month = defaultdict(list)
    for doc in context["telemetry"]:
        dt = _to_datetime(doc.get("captured_at"))
        if dt is None:
            continue
        key = _month_key(dt)
        cap = doc.get("capacity") or {}
        used_by_month[key] += float(cap.get("used_tb") or 0)
        usable = float(cap.get("usable_tb") or 0)
        if usable > 0:
            fill_by_month[key].append(float(cap.get("used_tb") or 0) / usable)

    return {
        "labels": [_month_label(m) for m in months],
        "months": months,
        "registry_capacity_tb": registry_capacity,
        "registry_assets": registry_assets,
        "telemetry_used_tb": [round(used_by_month.get(m, 0.0), 2) for m in months],
        "telemetry_fill": [
            round(statistics.fmean(fill_by_month[m]), 4) if fill_by_month.get(m) else None for m in months
        ],
    }


def _month_end(month: str) -> date:
    year, mon = int(month[:4]), int(month[5:7])
    if mon == 12:
        return date(year, 12, 31)
    return date(year, mon + 1, 1) - timedelta(days=1)


# ---------------------------------------------------------------------------
# Основной расчёт
# ---------------------------------------------------------------------------

def compute_metrics(as_of: date | None = None, mongo=None, persist: bool = False) -> dict:
    context = build_context(as_of=as_of, mongo=mongo)
    assets = context["assets"]
    seen = last_seen_map(context)
    dup_analysis = _duplicate_analysis(assets)
    telemetry_info = _telemetry_redundancy(context)

    groups = {
        "volume": _volume_group(context),
        "redundancy": _redundancy_group(context, dup_analysis, telemetry_info),
        "relevance": _relevance_group(context, seen),
        "quality": _quality_group(context),
    }
    scores = {key: group["score"] for key, group in groups.items()}
    weights = dict(DEFAULT_WEIGHTS)
    e = e_from_scores(scores, weights)
    grade = grade_for(e)

    missing = [
        f"{group['key']}.{metric['code']}"
        for group in groups.values()
        for metric in group["metrics"]
        if not metric["available"]
    ]
    completeness = "partial" if missing else "full"
    if not assets:
        completeness = "empty"

    sensitivity = _sensitivity(scores, e)
    distributions = _distributions(context)
    dynamics = monthly_dynamics(context)

    # Индекс риска эксплуатации по последней телеметрии.
    risks = []
    for asset in assets:
        r = compute_asset_risk(asset, context["latest_map"].get(asset.id))
        if r is not None:
            risks.append(r)

    asset_by_id = {a.id: a for a in assets}

    def capacity_of(ids) -> float:
        return round(sum(float(asset_by_id[i].capacity_tb or 0) for i in ids if i in asset_by_id), 2)

    result = {
        "as_of": context["as_of"].isoformat(),
        "computed_at": utcnow().isoformat(timespec="seconds"),
        "groups": groups,
        "scores": scores,
        "weights": weights,
        "E": e,
        "Q": round(1 - e, 4) if e is not None else None,
        "grade": grade,
        "completeness": completeness,
        "missing": missing,
        "sensitivity": sensitivity,
        "counts": {
            "assets": len(assets),
            "capacity_tb": sum(float(a.capacity_tb or 0) for a in assets),
            "duplicates": len(dup_analysis["duplicate_ids"]),
            "duplicate_groups": len(dup_analysis["duplicate_groups"]),
            "versions": len(dup_analysis["version_ids"]),
            "dark": len(groups["relevance"]["facts"]["dark_ids"]),
            "expired": len(groups["relevance"]["facts"]["expired_ids"]),
            "missing_required": len(groups["quality"]["facts"]["missing_ids"]),
            "violations": len(groups["quality"]["facts"]["violation_ids"]),
            "contradictions": len(groups["quality"]["facts"]["contradiction_ids"]),
            "telemetry_total": telemetry_info["total"],
            "telemetry_duplicates": telemetry_info["duplicates"],
            "telemetry_assets": len(context["telemetry_by_asset"]),
            "risk_avg": round(statistics.fmean(risks), 4) if risks else None,
            "risk_high": sum(1 for r in risks if r >= 0.6),
            "risk_incomplete": len(assets) - len(risks),
            "duplicate_capacity_tb": capacity_of(dup_analysis["duplicate_ids"]),
            "version_capacity_tb": capacity_of(dup_analysis["version_ids"]),
            "dark_capacity_tb": capacity_of(groups["relevance"]["facts"]["dark_ids"]),
            "dark_overlap_capacity_tb": capacity_of(
                set(groups["relevance"]["facts"]["dark_ids"])
                & (dup_analysis["duplicate_ids"] | dup_analysis["version_ids"])
            ),
            "expired_capacity_tb": capacity_of(groups["relevance"]["facts"]["expired_ids"]),
        },
        "distributions": distributions,
        "dynamics": dynamics,
        "mongo_available": context["mongo_available"],
        "dark_days": context["dark_days"],
    }
    result["candidates"] = build_candidates(context, result, dup_analysis)
    result["recommendations"] = build_recommendations(context, result, dup_analysis)
    result["_context"] = context
    result["_dup_analysis"] = dup_analysis

    if persist and mongo is not None:
        snapshot = {
            "as_of": result["as_of"],
            "E": e,
            "Q": result["Q"],
            "groups": scores,
            "weights": weights,
            "completeness": completeness,
            "missing": missing,
            "counts": result["counts"],
        }
        mongo.add_metrics_snapshot(snapshot)
    return result


def _sensitivity(scores: dict[str, float | None], base_e: float | None) -> dict:
    profiles = []
    for key, title, weights in SENSITIVITY_PROFILES:
        value = e_from_scores(scores, weights)
        profiles.append(
            {
                "key": key,
                "title": title,
                "weights": weights,
                "E": value,
                "delta": round(value - base_e, 4) if value is not None and base_e is not None else None,
            }
        )

    shifts = []
    for group_key in ("volume", "redundancy", "relevance", "quality"):
        results = {}
        for sign in (-1, 1):
            weights = dict(DEFAULT_WEIGHTS)
            new_value = weights[group_key] + sign * 0.10
            new_value = max(0.0, min(1.0, new_value))
            others = [k for k in weights if k != group_key]
            other_sum = sum(weights[k] for k in others)
            remaining = 1.0 - new_value
            for k in others:
                weights[k] = weights[k] / other_sum * remaining if other_sum else remaining / len(others)
            weights[group_key] = new_value
            results[sign] = e_from_scores(scores, weights)
        values = [v for v in results.values() if v is not None]
        shifts.append(
            {
                "group": group_key,
                "title": GROUP_TITLES[group_key],
                "low": results[-1],
                "high": results[1],
                "delta": round(max(values) - min(values), 4) if len(values) == 2 else None,
            }
        )
    values = [p["E"] for p in profiles if p["E"] is not None]
    return {
        "profiles": profiles,
        "shifts": shifts,
        "range": [min(values), max(values)] if values else [None, None],
        "max_profile_delta": round(max(abs(v - base_e) for v in values), 4) if values and base_e is not None else None,
    }


# ---------------------------------------------------------------------------
# Кандидаты на архивирование/удаление
# ---------------------------------------------------------------------------

def _depth(asset, level: int = 0, seen: set[int] | None = None) -> int:
    """Глубина актива в иерархии; устойчиво к повреждённым данным с циклом."""
    seen = set() if seen is None else seen
    if asset.id in seen or asset.parent is None:
        return level
    seen.add(asset.id)
    return _depth(asset.parent, level + 1, seen)


def build_candidates(context: dict, metrics: dict, dup_analysis: dict) -> list[dict]:
    assets = context["assets"]
    seen = last_seen_map(context)
    now = datetime.combine(context["as_of"], datetime.max.time())
    dark_days = context["dark_days"]
    expired_ids = set(metrics["groups"]["relevance"]["facts"]["expired_ids"])
    retention_days = _setting_int("default_retention_days", 730)

    candidates = []
    for asset in assets:
        reasons = []
        if asset.id in dup_analysis["duplicate_ids"]:
            reasons.append("дубликат записи (serial + SHA-256)")
        elif asset.id in dup_analysis["version_ids"]:
            reasons.append("версия того же объекта")
        last_seen = seen.get(asset.id)
        if last_seen and (now - last_seen).days > dark_days:
            reasons.append(f"нет обращений более {dark_days} дней")
        if asset.status == "retired":
            reasons.append("списан")
        # Истёкшая гарантия/ресурс само по себе не делает актив кандидатом на удаление:
        # действующее оборудование подлежит замене, а не архивированию. Причина добавляется
        # как уточнение, если актив уже кандидат (списан или «тёмный»).
        if asset.id in expired_ids and reasons:
            if asset.warranty_expired:
                reasons.append("истекла гарантия")
            if asset.life_exhausted:
                reasons.append("выработан нормативный срок")
        if asset.archived_at and (now - _to_datetime(asset.archived_at)).days > retention_days:
            reasons.append("архив старше срока хранения")
        if not reasons:
            continue
        candidates.append(
            {
                "asset": asset,
                "id": asset.id,
                "inventory_number": asset.inventory_number,
                "model": asset.vendor_model or "—",
                "location": asset.location.name if asset.location else "—",
                "status": asset.status_title,
                "capacity_tb": float(asset.capacity_tb or 0),
                "reasons": reasons,
                "is_duplicate": asset.id in dup_analysis["duplicate_ids"],
                "is_dark": bool(last_seen and (now - last_seen).days > dark_days),
            }
        )

    # Высвобождаемый объём без двойного счёта иерархии: если вся ветка попала
    # в кандидаты, учитывается объём верхнего узла; его потомки не суммируются.
    candidate_ids = {c["id"] for c in candidates}

    def _subtree_ids(asset, seen: set[int] | None = None) -> set[int]:
        seen = set() if seen is None else seen
        if asset.id in seen:
            return set()
        seen.add(asset.id)
        ids = {asset.id}
        for child in asset.children:
            if child.deleted_at is None:
                ids |= _subtree_ids(child, seen)
        return ids

    def _leaf_capacity(asset, seen: set[int] | None = None) -> float:
        """Физический объём ветки: сумма ёмкостей листовых активов."""
        seen = set() if seen is None else seen
        if asset.id in seen:
            return 0.0
        seen.add(asset.id)
        children = [child for child in asset.children if child.deleted_at is None]
        if not children:
            return float(asset.capacity_tb or 0)
        return sum(_leaf_capacity(child, seen) for child in children)

    freed = 0.0
    counted: set[int] = set()
    ordered = sorted(
        candidates, key=lambda c: _depth(c["asset"]),
    )
    for candidate in ordered:
        asset = candidate["asset"]
        if asset.id in counted:
            continue
        children = [child for child in asset.children if child.deleted_at is None]
        if not children:
            freed += float(asset.capacity_tb or 0)
            counted.add(asset.id)
            continue
        subtree = _subtree_ids(asset)
        if subtree <= candidate_ids:
            freed += _leaf_capacity(asset)
            counted |= subtree
        # иначе объём родителя не освобождается: дочерние данные остаются
    for candidate in candidates:
        candidate["freed_tb"] = round(float(candidate["asset"].capacity_tb or 0), 2)

    metrics["candidates_freed_tb"] = round(freed, 2)
    return candidates


# ---------------------------------------------------------------------------
# Рекомендации с прогнозом эффекта
# ---------------------------------------------------------------------------

def _e_after(scores: dict, updates: dict[str, float]) -> float | None:
    modified = dict(scores)
    modified.update(updates)
    return e_from_scores(modified, DEFAULT_WEIGHTS)


def _with_zero(values: list, index: int):
    """Возвращает копию списка компонент, где указанная компонента устранена (0)."""
    result = list(values)
    if 0 <= index < len(result):
        result[index] = 0.0
    return result


def build_recommendations(context: dict, metrics: dict, dup_analysis: dict) -> list[dict]:
    """Рекомендации с числовым прогнозом: ΔE, высвобождаемый объём, экономия."""
    assets = context["assets"]
    scores = metrics["scores"]
    base_e = metrics["E"]
    cost_per_tb = _setting_float("cost_per_tb_month_rub", 120.0)
    kwh_per_tb = _setting_float("kwh_per_tb_year", 20.0)
    asset_by_id = {a.id: a for a in assets}

    def capacity_of(ids) -> float:
        return round(sum(float(asset_by_id[i].capacity_tb or 0) for i in ids if i in asset_by_id), 2)

    recommendations = []

    duplicate_ids = dup_analysis["duplicate_ids"]
    if duplicate_ids:
        redundancy_values = [m["value"] for m in metrics["groups"]["redundancy"]["metrics"]]
        e_new = _e_after(scores, {"redundancy": _mean(_with_zero(redundancy_values, 0))})
        recommendations.append(
            _recommendation(
                key="dedupe",
                title="Удалить дубликаты записей реестра",
                text="Полные дубликаты (совпадение serial_number и SHA-256) не несут новой информации и увеличивают токсичность.",
                affected=len(duplicate_ids),
                freed_tb=capacity_of(duplicate_ids),
                delta_e=e_new,
                base_e=base_e,
                cost_per_tb=cost_per_tb,
                kwh_per_tb=kwh_per_tb,
                detail_ids=sorted(duplicate_ids),
            )
        )

    dark_ids = metrics["groups"]["relevance"]["facts"]["dark_ids"]
    if dark_ids:
        relevance_values = [m["value"] for m in metrics["groups"]["relevance"]["metrics"]]
        e_new = _e_after(scores, {"relevance": _mean(_with_zero(relevance_values, 0))})
        recommendations.append(
            _recommendation(
                key="archive_dark",
                title="Архивировать «тёмные данные»",
                text=f"Активы без обращений более {context['dark_days']} дней подлежат переводу в архив по правилам retention.",
                affected=len(dark_ids),
                freed_tb=capacity_of(dark_ids),
                delta_e=e_new,
                base_e=base_e,
                cost_per_tb=cost_per_tb,
                kwh_per_tb=kwh_per_tb,
                detail_ids=sorted(dark_ids),
            )
        )

    missing_ids = metrics["groups"]["quality"]["facts"]["missing_ids"]
    if missing_ids:
        quality_values = [m["value"] for m in metrics["groups"]["quality"]["metrics"]]
        e_new = _e_after(scores, {"quality": _mean(_with_zero(quality_values, 0))})
        recommendations.append(
            _recommendation(
                key="fill_required",
                title="Заполнить обязательные поля реестра",
                text="Пустые inventory_number, serial_number, дата ввода, тип или площадка делают запись непригодной для учёта.",
                affected=len(missing_ids),
                freed_tb=0.0,
                delta_e=e_new,
                base_e=base_e,
                cost_per_tb=cost_per_tb,
                kwh_per_tb=kwh_per_tb,
                detail_ids=sorted(missing_ids),
            )
        )

    violation_ids = metrics["groups"]["quality"]["facts"]["violation_ids"]
    if violation_ids:
        quality_values = [m["value"] for m in metrics["groups"]["quality"]["metrics"]]
        e_new = _e_after(scores, {"quality": _mean(_with_zero(quality_values, 1))})
        recommendations.append(
            _recommendation(
                key="fix_rules",
                title="Устранить нарушения правил предметной области",
                text="Исправить даты ввода/гарантии, объёмы заполнения и отрицательные значения.",
                affected=len(violation_ids),
                freed_tb=0.0,
                delta_e=e_new,
                base_e=base_e,
                cost_per_tb=cost_per_tb,
                kwh_per_tb=kwh_per_tb,
                detail_ids=sorted(violation_ids),
            )
        )

    contradiction_ids = metrics["groups"]["quality"]["facts"]["contradiction_ids"]
    if contradiction_ids:
        quality_values = [m["value"] for m in metrics["groups"]["quality"]["metrics"]]
        e_new = _e_after(scores, {"quality": _mean(_with_zero(quality_values, 2))})
        recommendations.append(
            _recommendation(
                key="fix_contradictions",
                title="Устранить противоречия статусов",
                text="Для списанных активов отменить запланированное ТО или скорректировать статус.",
                affected=len(contradiction_ids),
                freed_tb=0.0,
                delta_e=e_new,
                base_e=base_e,
                cost_per_tb=cost_per_tb,
                kwh_per_tb=kwh_per_tb,
                detail_ids=sorted(contradiction_ids),
            )
        )

    expired_ids = metrics["groups"]["relevance"]["facts"]["expired_ids"]
    if expired_ids:
        expired_candidates = [i for i in expired_ids if asset_by_id.get(i) and (asset_by_id[i].status == "retired" or asset_by_id[i].is_dark(context["dark_days"]))]
        relevance_values = [m["value"] for m in metrics["groups"]["relevance"]["metrics"]]
        e_new = _e_after(scores, {"relevance": _mean(_with_zero(relevance_values, 3))})
        recommendations.append(
            _recommendation(
                key="retire_expired",
                title="Утилизировать оборудование с истёкшим ресурсом",
                text="Гарантия истекла или нормативный срок выработан: дальнейшее хранение записей не создаёт ценности.",
                affected=len(expired_candidates) or len(expired_ids),
                freed_tb=capacity_of(expired_candidates),
                delta_e=e_new,
                base_e=base_e,
                cost_per_tb=cost_per_tb,
                kwh_per_tb=kwh_per_tb,
                detail_ids=sorted(expired_candidates)[:50],
            )
        )

    telemetry_dups = metrics["counts"]["telemetry_duplicates"]
    if telemetry_dups:
        redundancy_values = [m["value"] for m in metrics["groups"]["redundancy"]["metrics"]]
        e_new = _e_after(scores, {"redundancy": _mean(_with_zero(redundancy_values, 2))})
        avg_doc_tb = 900 / (1024 ** 4)  # ≈ 900 байт на снимок
        recommendations.append(
            _recommendation(
                key="dedupe_telemetry",
                title="Сократить повторные снимки телеметрии",
                text="Производные и повторные снимки диагностики дублируют данные и увеличивают объём нереляционного хранилища.",
                affected=telemetry_dups,
                freed_tb=round(telemetry_dups * avg_doc_tb, 8),
                delta_e=e_new,
                base_e=base_e,
                cost_per_tb=cost_per_tb,
                kwh_per_tb=kwh_per_tb,
                detail_ids=[],
            )
        )

    if not context["mongo_available"] or metrics["counts"]["risk_incomplete"] > 0:
        recommendations.append(
            {
                "key": "complete_diagnostics",
                "title": "Дополнить диагностику оборудования",
                "text": "Часть активов не имеет снимков телеметрии: показатели избыточности и риска помечены как «неполные данные».",
                "affected": metrics["counts"]["risk_incomplete"],
                "freed_tb": 0.0,
                "delta_e": None,
                "saved_rub_year": 0.0,
                "saved_kwh_year": 0.0,
                "detail_ids": [],
                "note": "неполные данные: прогноз ΔE не рассчитывается до сбора диагностики",
            }
        )

    recommendations.sort(key=lambda r: (r["delta_e"] is None, -(r["delta_e"] or 0)))
    return recommendations


def _recommendation(
    key: str,
    title: str,
    text: str,
    affected: int,
    freed_tb: float,
    delta_e: float | None,
    base_e: float | None,
    cost_per_tb: float,
    kwh_per_tb: float,
    detail_ids: list[int],
) -> dict:
    freed_tb = round(float(freed_tb or 0), 4)
    saved_rub = round(freed_tb * cost_per_tb * 12, 2)
    saved_kwh = round(freed_tb * kwh_per_tb, 2)
    improvement = round(base_e - delta_e, 4) if delta_e is not None and base_e is not None else None
    return {
        "key": key,
        "title": title,
        "text": text,
        "affected": affected,
        "freed_tb": freed_tb,
        "delta_e": improvement,
        "e_after": delta_e,
        "saved_rub_year": saved_rub,
        "saved_kwh_year": saved_kwh,
        "detail_ids": detail_ids,
    }
