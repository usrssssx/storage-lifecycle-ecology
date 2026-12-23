"""Импорт реестра оборудования и снимков диагностики.

Реестр: CSV/JSON с обязательными полями inventory_number, type_code, location_name,
serial_number, commissioned_at и опциональными capacity_tb, warranty_until, parent_id,
vendor_model, used_tb, purchase_cost_rub, status, owner.

Каждая строка валидируется независимо; ошибки собираются в отчёт (номер строки,
поле, сообщение), корректные строки импортируются. Контрольная сумма SHA-256
считается как по файлу, так и по каждой записи реестра.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from flask import current_app
from sqlalchemy.exc import IntegrityError

from ..audit import log_action, snapshot
from ..extensions import db
from ..models import ImportBatch, StorageAsset, StorageLocation, StorageType, compute_asset_risk, utcnow
from ..mongo import MongoStore

REQUIRED_FIELDS = ["inventory_number", "type_code", "location_name", "serial_number", "commissioned_at"]
OPTIONAL_FIELDS = [
    "capacity_tb",
    "used_tb",
    "warranty_until",
    "parent_id",
    "vendor_model",
    "purchase_cost_rub",
    "status",
    "owner",
    "notes",
]
VALID_STATUSES = {"stock", "active", "repair", "retired"}


# ---------------------------------------------------------------------------
# Разбор файлов
# ---------------------------------------------------------------------------

def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def checksum_record(record: dict) -> str:
    """SHA-256 канонического JSON записи реестра."""
    payload = json.dumps(record, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _decode(data: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "cp1251"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def parse_registry_file(filename: str, data: bytes) -> tuple[list[dict], list[dict]]:
    """Возвращает (строки, ошибки разбора файла)."""
    name = (filename or "").lower()
    text = _decode(data)
    if name.endswith(".json") or text.lstrip().startswith(("{", "[")):
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            return [], [{"row": 1, "field": "file", "message": f"Некорректный JSON: {exc.msg} (строка {exc.lineno})"}]
        if isinstance(payload, dict):
            payload = payload.get("records") or payload.get("assets") or payload.get("items") or []
        if not isinstance(payload, list):
            return [], [{"row": 1, "field": "file", "message": "JSON должен содержать массив записей или объект с ключом records"}]
        rows = []
        for index, item in enumerate(payload, start=1):
            if not isinstance(item, dict):
                rows.append({"_row": index, "_invalid": "элемент не является объектом"})
            else:
                rows.append({"_row": index, **item})
        return rows, []

    sample = text[:4096]
    delimiter = ";" if sample.count(";") > sample.count(",") else ","
    rows = []
    try:
        reader = csv.DictReader(io.StringIO(text, newline=""), delimiter=delimiter)
        if not reader.fieldnames:
            return [], [{"row": 1, "field": "file", "message": "CSV-файл пуст или не содержит заголовка"}]
        for index, row in enumerate(reader, start=2):
            clean = {str(k).strip(): (v.strip() if isinstance(v, str) else v) for k, v in row.items() if k is not None}
            clean["_row"] = index
            rows.append(clean)
    except csv.Error as exc:
        return [], [{"row": 1, "field": "file", "message": f"Некорректный формат CSV: {exc}"}]
    return rows, []


# ---------------------------------------------------------------------------
# Валидация строк
# ---------------------------------------------------------------------------

def _parse_date(value: Any) -> date | None:
    if value is None or str(value).strip() == "":
        return None
    text = str(value).strip()
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        raise ValueError(f"некорректная дата «{text}» (ожидается ГГГГ-ММ-ДД)")


def _parse_float(value: Any, field_name: str, allow_none: bool = True) -> float | None:
    if value is None or str(value).strip() == "":
        if allow_none:
            return None
        raise ValueError(f"поле {field_name} обязательно")
    try:
        number = float(str(value).replace(",", ".").replace(" ", ""))
    except ValueError:
        raise ValueError(f"поле {field_name}: «{value}» не является числом")
    if number < 0:
        raise ValueError(f"поле {field_name}: отрицательное значение недопустимо")
    return number


@dataclass
class ImportResult:
    total: int = 0
    created: int = 0
    updated: int = 0
    skipped: int = 0
    errors: list[dict] = field(default_factory=list)
    batch_id: int | None = None
    file_name: str = ""
    file_size: int = 0
    file_checksum: str = ""
    mongo_saved: bool = False

    @property
    def ok(self) -> int:
        return self.created + self.updated

    def as_dict(self) -> dict:
        return {
            "total": self.total,
            "created": self.created,
            "updated": self.updated,
            "skipped": self.skipped,
            "errors": self.errors,
            "batch_id": self.batch_id,
            "file_name": self.file_name,
            "file_size": self.file_size,
            "file_checksum": self.file_checksum,
            "mongo_saved": self.mongo_saved,
        }


def import_registry(
    filename: str,
    data: bytes,
    user,
    mongo: MongoStore | None,
    dry_run: bool = False,
) -> ImportResult:
    """Импортирует реестр; возвращает отчёт, включая ошибки по строкам."""
    result = ImportResult(file_name=filename or "registry.csv", file_size=len(data), file_checksum=sha256_bytes(data))
    rows, file_errors = parse_registry_file(filename, data)
    result.total = len(rows)
    result.errors.extend(file_errors)
    if file_errors:
        result.skipped = len(rows)
        return _finalize(result, user, mongo, dry_run)

    types = {t.code.upper(): t for t in db.session.query(StorageType).all()}
    locations = {loc.name.strip().lower(): loc for loc in db.session.query(StorageLocation).all()}
    assets_by_inventory = {a.inventory_number: a for a in db.session.query(StorageAsset).all()}
    assets_by_id = {a.id: a for a in assets_by_inventory.values()}

    seen_in_file: set[str] = set()
    for row in rows:
        line = row.get("_row")
        errors: list[dict] = []

        def add_error(field_name: str, message: str):
            errors.append({"row": line, "field": field_name, "message": message})

        if row.get("_invalid"):
            add_error("row", row["_invalid"])
            result.errors.extend(errors)
            result.skipped += 1
            continue

        values: dict[str, Any] = {}
        for field_name in REQUIRED_FIELDS:
            raw = row.get(field_name)
            if raw is None or str(raw).strip() == "":
                add_error(field_name, "обязательное поле не заполнено")
            else:
                values[field_name] = str(raw).strip()

        inventory = values.get("inventory_number", "")
        if inventory:
            if inventory in seen_in_file:
                add_error("inventory_number", "дубликат инвентарного номера внутри файла")
            seen_in_file.add(inventory)

        type_code = values.get("type_code", "")
        storage_type = types.get(type_code.upper()) if type_code else None
        if type_code and storage_type is None:
            add_error("type_code", f"неизвестный код типа «{type_code}»")

        location_name = values.get("location_name", "")
        location = locations.get(location_name.strip().lower()) if location_name else None
        if location_name and location is None:
            add_error("location_name", f"площадка «{location_name}» не найдена")

        commissioned = None
        if "commissioned_at" in values:
            try:
                commissioned = _parse_date(values["commissioned_at"])
            except ValueError as exc:
                add_error("commissioned_at", str(exc))

        capacity = used = None
        try:
            capacity = _parse_float(row.get("capacity_tb"), "capacity_tb")
            used = _parse_float(row.get("used_tb"), "used_tb")
        except ValueError as exc:
            add_error("capacity_tb", str(exc))
        try:
            warranty = _parse_date(row.get("warranty_until"))
        except ValueError as exc:
            warranty = None
            add_error("warranty_until", str(exc))
        try:
            cost = _parse_float(row.get("purchase_cost_rub"), "purchase_cost_rub") or 0.0
        except ValueError as exc:
            cost = 0.0
            add_error("purchase_cost_rub", str(exc))

        status = (str(row.get("status") or "stock")).strip().lower()
        if status not in VALID_STATUSES:
            add_error("status", f"недопустимый статус «{status}» (ожидается stock/active/repair/retired)")
            status = "stock"

        parent = None
        parent_raw = row.get("parent_id")
        if parent_raw is not None and str(parent_raw).strip() != "":
            parent_text = str(parent_raw).strip()
            if parent_text.isdigit() and int(parent_text) in assets_by_id:
                parent = assets_by_id[int(parent_text)]
            else:
                parent = assets_by_inventory.get(parent_text)
            if parent is None:
                add_error("parent_id", f"родительский актив «{parent_text}» не найден")

        if capacity is not None and used is not None and used > capacity:
            add_error("used_tb", "занятый объём превышает ёмкость (нарушение правила предметной области)")

        if errors:
            result.errors.extend(errors)
            result.skipped += 1
            continue

        payload = {
            "inventory_number": inventory,
            "serial_number": values.get("serial_number", ""),
            "vendor_model": str(row.get("vendor_model") or "").strip() or None,
            "type_code": type_code,
            "location_name": location_name,
            "capacity_tb": capacity or 0.0,
            "used_tb": used if used is not None else 0.0,
            "commissioned_at": commissioned.isoformat() if commissioned else None,
            "warranty_until": warranty.isoformat() if warranty else None,
            "purchase_cost_rub": cost,
            "status": status,
            "owner": str(row.get("owner") or "").strip() or None,
            "parent_id": parent.inventory_number if parent else None,
        }

        existing = assets_by_inventory.get(inventory)
        if dry_run:
            result.updated += 1 if existing else 0
            result.created += 0 if existing else 1
            continue

        if existing:
            old = snapshot(existing)
            existing.serial_number = payload["serial_number"]
            existing.vendor_model = payload["vendor_model"]
            existing.type_id = storage_type.id
            existing.location_id = location.id
            existing.capacity_tb = payload["capacity_tb"]
            existing.used_tb = payload["used_tb"]
            existing.commissioned_at = commissioned
            existing.warranty_until = warranty
            existing.purchase_cost_rub = cost
            existing.status = status
            existing.owner = payload["owner"]
            existing.parent_id = parent.id if parent else None
            existing.checksum_sha256 = checksum_record(payload)
            existing.updated_at = utcnow()
            log_action("edit", "asset", existing.id, old=old, new=snapshot(existing),
                       details={"source": "import", "file": result.file_name})
            result.updated += 1
        else:
            asset = StorageAsset(
                inventory_number=inventory,
                serial_number=payload["serial_number"],
                vendor_model=payload["vendor_model"],
                type_id=storage_type.id,
                location_id=location.id,
                parent_id=parent.id if parent else None,
                capacity_tb=payload["capacity_tb"],
                used_tb=payload["used_tb"],
                commissioned_at=commissioned,
                warranty_until=warranty,
                purchase_cost_rub=cost,
                status=status,
                owner=payload["owner"],
                checksum_sha256=checksum_record(payload),
                notes=str(row.get("notes") or "").strip() or None,
                last_seen_at=utcnow(),
            )
            db.session.add(asset)
            try:
                db.session.flush()
            except IntegrityError:
                db.session.rollback()
                result.errors.append({"row": line, "field": "inventory_number", "message": "нарушено ограничение уникальности"})
                result.skipped += 1
                continue
            assets_by_inventory[inventory] = asset
            assets_by_id[asset.id] = asset
            log_action("create", "asset", asset.id, new=snapshot(asset),
                       details={"source": "import", "file": result.file_name})
            result.created += 1

    if not dry_run:
        try:
            db.session.commit()
        except IntegrityError as exc:
            db.session.rollback()
            current_app.logger.exception("Импорт реестра: ошибка целостности")
            result.errors.append({"row": 0, "field": "db", "message": f"ошибка сохранения: {exc.orig}"})
    return _finalize(result, user, mongo, dry_run)


def _finalize(result: ImportResult, user, mongo: MongoStore | None, dry_run: bool) -> ImportResult:
    if dry_run:
        return result
    batch = ImportBatch(
        kind="registry",
        file_name=result.file_name,
        file_size=result.file_size,
        checksum_sha256=result.file_checksum,
        records_count=result.total,
        errors_count=len(result.errors),
        uploaded_by=getattr(user, "id", None),
        mongo_saved=False,
        details=json.dumps(result.errors[:50], ensure_ascii=False),
    )
    db.session.add(batch)
    db.session.commit()
    result.batch_id = batch.id

    if mongo is not None:
        saved = mongo.add_source_metadata(
            {
                "kind": "registry",
                "uploaded_by": getattr(user, "id", None),
                "file_name": result.file_name,
                "file_size": result.file_size,
                "checksum_sha256": result.file_checksum,
                "records_count": result.total,
                "errors_count": len(result.errors),
                "details": {"errors": result.errors[:50], "created": result.created, "updated": result.updated},
            }
        )
        batch.mongo_saved = saved
        result.mongo_saved = saved
        db.session.commit()
    return result


# ---------------------------------------------------------------------------
# Телеметрия
# ---------------------------------------------------------------------------

TELEMETRY_REQUIRED = ["captured_at"]
TELEMETRY_ALIASES = {
    "asset_id": ["asset_id", "asset", "id_актива"],
    "inventory_number": ["inventory_number", "inventory", "инвентарный_номер"],
    "usable_tb": ["usable_tb", "capacity_tb", "usable", "ёмкость_тб"],
    "used_tb": ["used_tb", "used", "занято_тб"],
    "smart_alerts": ["smart_alerts", "smart", "smart_предупреждения"],
    "wear_used": ["wear_used", "wear", "износ"],
    "downtime_hours": ["downtime_hours", "downtime", "простой_ч"],
    "period_hours": ["period_hours", "period", "период_ч"],
}


def _first(row: dict, keys: list[str]):
    for key in keys:
        if key in row and str(row[key]).strip() != "":
            return row[key]
    return None


def parse_telemetry_file(filename: str, data: bytes) -> tuple[list[dict], list[dict], str]:
    name = (filename or "").lower()
    text = _decode(data)
    file_checksum = sha256_bytes(data)
    if name.endswith(".json") or text.lstrip().startswith(("{", "[")):
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            return [], [{"row": 1, "field": "file", "message": f"Некорректный JSON: {exc.msg}"}], file_checksum
        if isinstance(payload, dict):
            payload = payload.get("records") or payload.get("telemetry") or []
        rows = []
        for index, item in enumerate(payload, start=1):
            if isinstance(item, dict):
                rows.append({"_row": index, **item})
        return rows, [], file_checksum

    sample = text[:4096]
    delimiter = ";" if sample.count(";") > sample.count(",") else ","
    rows = []
    try:
        reader = csv.DictReader(io.StringIO(text, newline=""), delimiter=delimiter)
        for index, row in enumerate(reader, start=2):
            clean = {str(k).strip(): (v.strip() if isinstance(v, str) else v) for k, v in row.items() if k is not None}
            clean["_row"] = index
            rows.append(clean)
    except csv.Error as exc:
        return [], [{"row": 1, "field": "file", "message": f"Некорректный формат CSV: {exc}"}], file_checksum
    return rows, [], file_checksum


def import_telemetry(filename: str, data: bytes, user, mongo: MongoStore | None) -> ImportResult:
    result = ImportResult(file_name=filename or "telemetry.csv", file_size=len(data), file_checksum=sha256_bytes(data))
    rows, file_errors, checksum = parse_telemetry_file(filename, data)
    result.file_checksum = checksum
    result.total = len(rows)
    result.errors.extend(file_errors)
    if file_errors:
        result.skipped = len(rows)
        return _finalize_telemetry(result, user, mongo, saved=0)

    assets = {a.id: a for a in db.session.query(StorageAsset).filter(StorageAsset.deleted_at.is_(None)).all()}
    by_inventory = {a.inventory_number: a for a in assets.values()}
    if mongo is not None and not mongo.available():
        result.errors.append({"row": 0, "field": "mongodb", "message": "MongoDB недоступна: снимки диагностики не сохранены. Проверьте, что сервер MongoDB запущен."})
        result.skipped = len(rows)
        return _finalize_telemetry(result, user, mongo, saved=0)

    docs: list[dict] = []
    for row in rows:
        line = row.get("_row")
        errors: list[dict] = []
        asset = None
        raw_asset_id = _first(row, TELEMETRY_ALIASES["asset_id"])
        raw_inventory = _first(row, TELEMETRY_ALIASES["inventory_number"])
        if raw_asset_id is not None:
            try:
                asset = assets.get(int(float(str(raw_asset_id))))
            except (TypeError, ValueError):
                asset = None
        if asset is None and raw_inventory:
            asset = by_inventory.get(str(raw_inventory).strip())
        if asset is None:
            errors.append({"row": line, "field": "asset_id", "message": "актив не найден по asset_id/inventory_number"})

        captured_raw = _first(row, ["captured_at", "date", "дата"])
        captured = None
        if captured_raw is None:
            errors.append({"row": line, "field": "captured_at", "message": "обязательное поле не заполнено"})
        else:
            try:
                captured = _parse_date(captured_raw)
            except ValueError as exc:
                errors.append({"row": line, "field": "captured_at", "message": str(exc)})

        numeric: dict[str, float] = {}
        for key in ("usable_tb", "used_tb", "smart_alerts", "wear_used", "downtime_hours", "period_hours"):
            raw = _first(row, TELEMETRY_ALIASES[key])
            try:
                numeric[key] = _parse_float(raw, key) or 0.0
            except ValueError as exc:
                errors.append({"row": line, "field": key, "message": str(exc)})

        if numeric.get("usable_tb") and numeric.get("used_tb", 0) > numeric["usable_tb"]:
            errors.append({"row": line, "field": "used_tb", "message": "занято больше доступного объёма"})
        if numeric.get("wear_used", 0) > 1:
            errors.append({"row": line, "field": "wear_used", "message": "износ должен быть в диапазоне 0…1"})

        if errors:
            result.errors.extend(errors)
            result.skipped += 1
            continue

        usable = numeric.get("usable_tb", 0.0)
        used = numeric.get("used_tb", 0.0)
        smart = int(numeric.get("smart_alerts", 0))
        wear = numeric.get("wear_used", 0.0)
        downtime = numeric.get("downtime_hours", 0.0)
        period = numeric.get("period_hours", 720.0) or 720.0
        recommendations = []
        if smart:
            recommendations.append("Проверить SMART-предупреждения")
        if wear >= 0.8:
            recommendations.append("Заменить накопитель: высокий износ")
        if downtime / period > 0.02:
            recommendations.append("Проверить доступность и журналы отказов")
        if not recommendations:
            recommendations.append("Плановое наблюдение")

        doc = {
            "asset_id": asset.id,
            "inventory_number": asset.inventory_number,
            "captured_at": datetime.combine(captured, datetime.min.time()),
            "capacity": {"usable_tb": usable, "used_tb": used},
            "health": {"smart_alerts": smart, "wear_used": round(wear, 4)},
            "availability": {"downtime_hours": downtime, "period_hours": period},
            "risk_index": compute_asset_risk(
                asset,
                {
                    "capacity": {"usable_tb": usable, "used_tb": used},
                    "health": {"smart_alerts": smart, "wear_used": wear},
                    "availability": {"downtime_hours": downtime, "period_hours": period},
                },
            ),
            "recommendations": recommendations,
            "source_file": result.file_name,
            "checksum_sha256": checksum_record(
                {"asset": asset.inventory_number, "captured_at": captured.isoformat(),
                 "usable": usable, "used": used, "smart": smart, "wear": wear, "downtime": downtime}
            ),
            "imported_at": utcnow(),
        }
        docs.append(doc)

    saved = mongo.insert_telemetry(docs) if mongo is not None else 0
    if saved:
        for asset_id in {doc["asset_id"] for doc in docs}:
            asset = assets.get(asset_id)
            if asset is not None:
                captured = max(d["captured_at"] for d in docs if d["asset_id"] == asset_id)
                if asset.last_seen_at is None or asset.last_seen_at < captured:
                    asset.last_seen_at = captured
        db.session.commit()
    result.created = saved if not mongo or mongo.available() else 0
    result.skipped = len(rows) - saved
    if mongo is None or not mongo.available():
        result.errors.append({"row": 0, "field": "mongodb", "message": "MongoDB недоступна: снимки не сохранены"})
    return _finalize_telemetry(result, user, mongo, saved=saved)


def _finalize_telemetry(result: ImportResult, user, mongo: MongoStore | None, saved: int) -> ImportResult:
    batch = ImportBatch(
        kind="telemetry",
        file_name=result.file_name,
        file_size=result.file_size,
        checksum_sha256=result.file_checksum,
        records_count=result.total,
        errors_count=len(result.errors),
        uploaded_by=getattr(user, "id", None),
        mongo_saved=bool(saved),
        details=json.dumps(result.errors[:50], ensure_ascii=False),
    )
    db.session.add(batch)
    db.session.commit()
    result.batch_id = batch.id
    if mongo is not None:
        saved_meta = mongo.add_source_metadata(
            {
                "kind": "telemetry",
                "uploaded_by": getattr(user, "id", None),
                "file_name": result.file_name,
                "file_size": result.file_size,
                "checksum_sha256": result.file_checksum,
                "records_count": result.total,
                "errors_count": len(result.errors),
                "details": {"errors": result.errors[:50], "saved": saved},
            }
        )
        batch.mongo_saved = saved_meta
        result.mongo_saved = saved_meta
        db.session.commit()
    log_action(
        "import",
        "telemetry" if result.file_name else "registry",
        batch.id,
        details={"file": result.file_name, "total": result.total, "saved": saved, "errors": len(result.errors)},
        commit=True,
    )
    return result
