"""Воспроизводимый генератор тестового реестра (seed = 20261208).

Создаёт обоснованно смоделированные данные предметной области:
4 площадки, 9 типов, 72 актива (иерархия СХД → диски/компоненты), 340+ событий
жизненного цикла, 90+ записей ТО, 12 месяцев снимков диагностики в MongoDB.

Данные намеренно содержат дефекты, чтобы все четыре группы метрик давали
осмысленные значения: дубликаты и версии записей, «тёмные» активы, пустые
обязательные поля, нарушения правил и противоречия статусов.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import random
from datetime import date, datetime, time, timedelta

from ..audit import log_action
from ..extensions import db
from ..models import (
    AppSetting,
    AuditLog,
    DeletionRequest,
    ImportBatch,
    LifecycleEvent,
    MaintenanceRecord,
    RetentionRule,
    StorageAsset,
    StorageLocation,
    StorageType,
    User,
    compute_asset_risk,
    utcnow,
)
from ..security import encrypt_text, hash_password
from .metrics import compute_metrics

SEED = 20261208
TODAY = date.today()

LOCATIONS = [
    ("Москва, ЦОД-1 «Главный»", "A-01", "Москва, ул. Щепкина, 38", "Основной производственный ЦОД"),
    ("Москва, ЦОД-2 «Резервный»", "B-03", "Москва, ул. Щепкина, 38", "Резервный контур, холодный резерв"),
    ("Санкт-Петербург, ЦОД-3", "C-02", "Санкт-Петербург, Лиговский пр., 74", "Региональный узел хранения"),
    ("Казань, ЦОД-4", "D-01", "Казань, ул. Петербургская, 52", "Площадка резервного копирования"),
]

TYPES = [
    ("STORAGE_SYSTEM", "СХД корпоративная", "system", 84),
    ("NAS", "NAS-система", "system", 72),
    ("SERVER", "Сервер хранения", "system", 60),
    ("HDD", "Жёсткий диск HDD", "disk", 60),
    ("SSD", "Твердотельный накопитель SSD", "disk", 60),
    ("CONTROLLER", "Контроллер СХД", "component", 72),
    ("SAN_SWITCH", "SAN-коммутатор", "component", 84),
    ("PSU", "Блок питания", "component", 60),
    ("TAPE_LIBRARY", "Ленточная библиотека", "system", 96),
]

VENDORS = {
    "STORAGE_SYSTEM": ["NetApp FAS-9000", "Dell PowerStore 5000T", "Huawei OceanStor 6800", "IBM FlashSystem 5200"],
    "NAS": ["Synology RS4021xs+", "QNAP TS-1685", "Netgear ReadyNAS 4360"],
    "SERVER": ["Dell PowerEdge R750", "HPE ProLiant DL380", "Supermicro SSG-6049"],
    "HDD": ["Seagate Exos X18", "WD Ultrastar DC HC550", "Toshiba MG08ACA16TE"],
    "SSD": ["Samsung PM9A3", "Intel D7-P5510", "Micron 7450 PRO"],
    "CONTROLLER": ["NetApp FC-4P", "Dell SC Controller", "Huawei SmartController"],
    "SAN_SWITCH": ["Brocade G620", "Cisco MDS 9148S", "QLogic SN3600"],
    "PSU": ["Delta DPS-800AB", "Artesyn 7001494", "FSP FSP800-50AAG"],
    "TAPE_LIBRARY": ["IBM TS4500", "Quantum Scalar i6000"],
}

DEPARTMENTS = ["Департамент ИТ", "Бухгалтерия", "Аналитический центр", "Служба безопасности", "Производство"]
OWNER_CONTACTS = ["+7 (495) 123-45-67", "+7 (812) 765-43-21", "it-owner@company.ru", "storage-team@company.ru"]

EVENT_DETAILS = {
    "purchase": "Получено по договору поставки, счёт оплачен",
    "commissioning": "Введено в эксплуатацию, акт приёмки подписан",
    "operation": "Плановый мониторинг эксплуатации",
    "modernization": "Модернизация: расширение ёмкости, обновление прошивки",
    "failure": "Отказ компонента, инцидент зарегистрирован",
    "disk_replacement": "Заменён накопитель, данные восстановлены из RAID",
    "decommission": "Выведено из эксплуатации, данные перенесены",
    "audit": "Плановая диагностика состояния",
}


def _dt(value: date, hour: int = 10) -> datetime:
    return datetime.combine(value, time(hour=hour, minute=0))


def _compute_checksum(asset: StorageAsset) -> str:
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
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def reset_all(mongo=None) -> None:
    """Полностью очищает SQLite и коллекции MongoDB (идемпотентный засев)."""
    db.session.remove()
    db.drop_all()
    db.create_all()
    if mongo is not None and mongo.available():
        for collection in ("telemetry_results", "source_metadata", "backup_metadata", "metrics_history"):
            try:
                mongo.db[collection].delete_many({})
            except Exception:
                pass


def _seed_reference_data(rng: random.Random) -> dict:
    users = [
        User(
            email="admin@storage.local",
            password_hash=hash_password("Admin123!"),
            role="admin",
            full_name="Глущенко Даниил Витальевич",
            phone_enc=encrypt_text("+7 (999) 123-45-67"),
        ),
        User(
            email="engineer@storage.local",
            password_hash=hash_password("Engineer123!"),
            role="storage_engineer",
            full_name="Иванов Пётр Сергеевич",
            phone_enc=encrypt_text("+7 (916) 555-12-34"),
        ),
        User(
            email="engineer2@storage.local",
            password_hash=hash_password("Engineer123!"),
            role="storage_engineer",
            full_name="Смирнова Анна Олеговна",
            phone_enc=encrypt_text("+7 (903) 777-88-99"),
        ),
    ]
    db.session.add_all(users)

    locations = []
    for name, rack, address, description in LOCATIONS:
        location = StorageLocation(name=name, rack_code=rack, address=address, description=description)
        db.session.add(location)
        locations.append(location)

    types = {}
    for code, name, category, life in TYPES:
        storage_type = StorageType(code=code, name=name, category=category, normative_life_months=life)
        db.session.add(storage_type)
        types[code] = storage_type
    db.session.flush()

    settings = [
        ("cost_per_tb_month_rub", "120", "Стоимость хранения 1 ТБ в месяц, ₽"),
        ("kwh_per_tb_year", "20", "Удельное энергопотребление, кВт·ч на ТБ в год"),
        ("telemetry_doc_bytes", "900", "Средний размер документа телеметрии, байт"),
        ("dark_data_days", "180", "Порог «тёмных данных», дней"),
        ("default_retention_days", "730", "Срок хранения реестра по умолчанию, дней"),
        ("telemetry_retention_days", "365", "Срок хранения снимков диагностики, дней"),
        ("reference_volume_tb", "1000", "Эталонный объём для нормирования, ТБ"),
        ("currency", "RUB", "Валюта отчётов"),
    ]
    for key, value, description in settings:
        db.session.add(AppSetting(key=key, value=value, description=description))

    rules = [
        ("registry", "Реестр оборудования", 1095, 365, True),
        ("telemetry", "Снимки диагностики", 365, 180, True),
        ("lifecycle_events", "События жизненного цикла", 1825, 1095, True),
        ("audit_log", "Журнал аудита", 2555, 1825, False),
        ("backup", "Резервные копии", 180, 90, True),
    ]
    for category, name, retention, archive_after, auto in rules:
        db.session.add(
            RetentionRule(
                category=category,
                name=name,
                retention_days=retention,
                archive_after_days=archive_after,
                auto_archive=auto,
                enabled=True,
            )
        )
    db.session.flush()
    return {"users": users, "locations": locations, "types": types}


def _random_date(rng: random.Random, start: date, end: date) -> date:
    if end <= start:
        return start
    return start + timedelta(days=rng.randint(0, (end - start).days))


def _seed_assets(rng: random.Random, refs: dict) -> dict:
    locations = refs["locations"]
    types = refs["types"]
    vendors = VENDORS
    counter = [0]

    def next_inventory() -> str:
        counter[0] += 1
        return f"INV-{counter[0]:04d}"

    def make_asset(
        type_code: str,
        location: StorageLocation,
        parent: StorageAsset | None,
        commissioned: date,
        capacity: float,
        serial: str | None = None,
        status: str | None = None,
        inventory: str | None = None,
    ) -> StorageAsset:
        used_ratio = rng.uniform(0.35, 0.92)
        if type_code in ("CONTROLLER", "SAN_SWITCH", "PSU"):
            capacity = 0.0
            used_ratio = 0.0
        warranty_years = rng.choice([3, 5, 5, 7])
        warranty = commissioned + timedelta(days=365 * warranty_years)
        asset = StorageAsset(
            inventory_number=inventory or next_inventory(),
            serial_number=serial if serial is not None else f"SN{rng.randint(10_000_000, 99_999_999)}",
            vendor_model=rng.choice(vendors[type_code]),
            type_id=types[type_code].id,
            location_id=location.id,
            parent_id=parent.id if parent else None,
            capacity_tb=round(capacity, 2) if capacity else 0.0,
            used_tb=round(capacity * used_ratio, 2) if capacity else 0.0,
            commissioned_at=commissioned,
            warranty_until=warranty,
            purchase_cost_rub=round(capacity * rng.uniform(18_000, 45_000) + rng.uniform(80_000, 450_000), 2),
            status=status or ("active" if rng.random() > 0.12 else rng.choice(["active", "active", "repair", "stock"])),
            owner=rng.choice(DEPARTMENTS),
            owner_contact_enc=encrypt_text(rng.choice(OWNER_CONTACTS)),
            created_at=_dt(_random_date(rng, date(2025, 1, 1), TODAY - timedelta(days=30))),
        )
        db.session.add(asset)
        return asset

    parents: list[StorageAsset] = []
    parent_codes = ["STORAGE_SYSTEM"] * 5 + ["NAS"] * 3
    for index, code in enumerate(parent_codes):
        commissioned = _random_date(rng, date(2019, 1, 1), date(2024, 6, 1))
        capacity = rng.uniform(120, 520) if code == "STORAGE_SYSTEM" else rng.uniform(24, 120)
        parents.append(make_asset(code, locations[index % len(locations)], None, commissioned, capacity))
    db.session.flush()

    primary_children: list[StorageAsset] = []
    children_plan = (
        [("HDD", 31)] + [("SSD", 8)] + [("CONTROLLER", 6)] + [("SAN_SWITCH", 4)] + [("PSU", 4)]
    )
    for code, count in children_plan:
        for _ in range(count):
            parent = rng.choice(parents)
            commissioned = _random_date(rng, date(2020, 1, 1), date(2025, 9, 1))
            if code in ("HDD", "SSD"):
                capacity = rng.uniform(1.0, 22.0) if code == "HDD" else rng.uniform(0.96, 7.68)
            else:
                capacity = 0.0
            child = make_asset(code, parent.location, parent, commissioned, capacity)
            primary_children.append(child)
    db.session.flush()

    all_assets = parents + primary_children

    # --- Дубликаты записей: 6 копий с тем же serial и той же контрольной суммой ---
    duplicate_sources = rng.sample(primary_children, 6)
    duplicates: list[StorageAsset] = []
    for source in duplicate_sources:
        duplicate = make_asset(
            source.type.code,
            source.location,
            source.parent,
            source.commissioned_at or TODAY - timedelta(days=400),
            source.capacity_tb,
            serial=source.serial_number,
            status=source.status,
        )
        duplicate.vendor_model = source.vendor_model
        duplicate.used_tb = source.used_tb
        duplicate.owner = source.owner
        duplicate.notes = "Дубликат, возникший при повторном импорте реестра"
        duplicates.append(duplicate)
    db.session.flush()

    # --- Версии одного объекта: 5 записей с тем же serial, но другими реквизитами ---
    version_sources = rng.sample([a for a in primary_children if a not in duplicate_sources], 5)
    versions: list[StorageAsset] = []
    for source in version_sources:
        version = make_asset(
            source.type.code,
            source.location,
            source.parent,
            source.commissioned_at or TODAY - timedelta(days=400),
            source.capacity_tb,
            serial=source.serial_number,
            status=source.status,
        )
        version.vendor_model = source.vendor_model
        version.capacity_tb = round((source.capacity_tb or 1.0) * 1.1, 2)
        version.notes = "Версия записи: уточнена ёмкость после инвентаризации"
        versions.append(version)
    db.session.flush()

    all_assets = parents + primary_children + duplicates + versions

    # --- Дефекты качества ---
    # Источники дубликатов и версий исключаем из остальных аномалий, чтобы дефекты
    # метрик были независимыми и не «съедали» друг друга.
    anomaly_excluded = {a.id for a in duplicate_sources} | {a.id for a in version_sources}
    defect_pool = [a for a in primary_children if a.id not in anomaly_excluded]

    missing_sources = rng.sample(defect_pool, 5)
    missing_sources[0].serial_number = None
    missing_sources[1].serial_number = ""
    missing_sources[2].commissioned_at = None
    missing_sources[3].type_id = None
    missing_sources[4].location_id = None

    violation_sources = rng.sample([a for a in defect_pool if a not in missing_sources], 6)
    violation_sources[0].used_tb = round((violation_sources[0].capacity_tb or 1) * 1.25, 2)
    violation_sources[1].used_tb = round((violation_sources[1].capacity_tb or 1) * 1.40, 2)
    violation_sources[2].used_tb = round((violation_sources[2].capacity_tb or 1) * 1.15, 2)
    violation_sources[3].warranty_until = (violation_sources[3].commissioned_at or TODAY) - timedelta(days=200)
    violation_sources[4].warranty_until = (violation_sources[4].commissioned_at or TODAY) - timedelta(days=500)
    violation_sources[5].commissioned_at = TODAY + timedelta(days=120)

    # --- Истёкшие гарантии (для актуальности) ---
    expired_sources = rng.sample(
        [a for a in defect_pool if a not in missing_sources and a not in violation_sources], 12
    )
    for asset in expired_sources:
        if asset.commissioned_at:
            asset.warranty_until = asset.commissioned_at + timedelta(days=365)

    # --- «Тёмные» данные: 18 активов без обращений более 180 дней ---
    dark_candidates = [
        a for a in defect_pool if a not in missing_sources and a not in violation_sources
    ]
    dark_assets = rng.sample(dark_candidates, 18)
    dark_ids = {a.id for a in dark_assets}
    for asset in dark_assets:
        asset.last_seen_at = utcnow() - timedelta(days=rng.randint(200, 430))

    # --- Противоречия: списанные активы с запланированным ТО ---
    contradiction_assets = rng.sample(
        [a for a in defect_pool if a.id not in dark_ids and a not in missing_sources][:20], 4
    )
    for asset in contradiction_assets:
        asset.status = "retired"
        asset.warranty_until = (asset.commissioned_at or TODAY) + timedelta(days=365)

    # --- Архив и заявка на безопасное удаление (для демонстрации retention) ---
    archived_assets = rng.sample(
        [
            a
            for a in defect_pool
            if a.id not in dark_ids
            and a not in contradiction_assets
            and (a.capacity_tb or 0) > 0
        ],
        2,
    )
    for asset in archived_assets:
        asset.is_archived = True
        asset.archived_at = utcnow() - timedelta(days=820)
        asset.status = "retired"

    # --- Отсутствующие контрольные суммы ---
    no_checksum = rng.sample(
        [a for a in defect_pool if a.id not in dark_ids and a not in missing_sources], 6
    )
    for asset in no_checksum:
        asset.checksum_sha256 = None

    db.session.flush()

    # Контрольные суммы: считаем для всех, кроме намеренно пустых, затем
    # дубликатам присваиваем сумму исходной записи.
    for asset in all_assets:
        if asset in no_checksum:
            continue
        asset.checksum_sha256 = _compute_checksum(asset)
    for duplicate, source in zip(duplicates, duplicate_sources):
        duplicate.checksum_sha256 = source.checksum_sha256
    db.session.flush()

    return {
        "assets": all_assets,
        "parents": parents,
        "duplicates": duplicates,
        "versions": versions,
        "dark_ids": dark_ids,
        "contradiction_assets": contradiction_assets,
        "archived_assets": archived_assets,
        "missing_sources": missing_sources,
        "violation_sources": violation_sources,
    }


def _seed_events(rng: random.Random, refs: dict, data: dict) -> list[LifecycleEvent]:
    users = refs["users"]
    engineer = users[1]
    engineer2 = users[2]
    events: list[LifecycleEvent] = []
    dark_ids = data["dark_ids"]

    def add_event(asset, event_type, event_at, details=None, downtime=0.0, cost=0.0):
        event = LifecycleEvent(
            asset_id=asset.id,
            user_id=rng.choice([engineer.id, engineer2.id]),
            event_type=event_type,
            event_at=event_at,
            downtime_hours=downtime,
            cost_rub=cost,
            details=details or EVENT_DETAILS.get(event_type),
        )
        db.session.add(event)
        events.append(event)
        return event

    for asset in data["assets"]:
        commissioned = asset.commissioned_at or (TODAY - timedelta(days=900))
        add_event(asset, "purchase", _dt(commissioned - timedelta(days=rng.randint(20, 60))))
        add_event(asset, "commissioning", _dt(commissioned))
        is_dark = asset.id in dark_ids
        if is_dark:
            span_end = asset.last_seen_at.date() if asset.last_seen_at else commissioned + timedelta(days=30)
            moments = [commissioned + timedelta(days=offset) for offset in (30, 90, 180)]
            moments = [m for m in moments if m <= span_end]
        else:
            total_days = max(30, (TODAY - commissioned).days)
            moments = [
                commissioned + timedelta(days=int(total_days * fraction) + rng.randint(0, 20))
                for fraction in (0.2, 0.4, 0.62, 0.85, 0.97)
            ]
            moments = [m for m in moments if m <= TODAY]
        for moment in moments:
            add_event(asset, "operation", _dt(max(moment, commissioned + timedelta(days=1))))
        if rng.random() < 0.22 and not is_dark:
            failure_at = _random_date(rng, max(commissioned, TODAY - timedelta(days=300)), TODAY)
            add_event(asset, "failure", _dt(failure_at), downtime=rng.choice([2.0, 4.5, 8.0, 12.0]),
                      cost=rng.choice([0, 15000, 42000]))
            if asset.type and asset.type.code in ("HDD", "SSD") and rng.random() < 0.7:
                add_event(
                    asset,
                    "disk_replacement",
                    _dt(min(TODAY, failure_at + timedelta(days=rng.randint(1, 10)))),
                    downtime=rng.choice([1.0, 2.0, 3.5]),
                    cost=rng.choice([18000, 27000, 65000]),
                )
        if asset.type and asset.type.code in ("STORAGE_SYSTEM", "NAS") and rng.random() < 0.3 and not is_dark:
            add_event(
                asset,
                "modernization",
                _dt(_random_date(rng, max(commissioned, TODAY - timedelta(days=500)), TODAY)),
                cost=rng.choice([120000, 350000]),
            )
        if asset.status == "retired":
            add_event(
                asset,
                "decommission",
                _dt(_random_date(rng, max(commissioned, TODAY - timedelta(days=600)), TODAY)),
                details="Вывод из эксплуатации; данные перенесены на новую СХД",
            )

    db.session.flush()
    # last_seen = последнее событие, кроме «тёмных» (у них сохраняется старый last_seen)
    for asset in data["assets"]:
        if asset.id in dark_ids:
            if asset.last_seen_at is None:
                asset.last_seen_at = utcnow() - timedelta(days=rng.randint(200, 430))
            continue
        asset_events = [e for e in events if e.asset_id == asset.id]
        if asset_events:
            asset.last_seen_at = max(e.event_at for e in asset_events)
    db.session.flush()
    return events


def _seed_maintenance(rng: random.Random, refs: dict, data: dict) -> list[MaintenanceRecord]:
    engineer = refs["users"][1]
    records: list[MaintenanceRecord] = []
    contradiction_ids = {a.id for a in data["contradiction_assets"]}

    for asset in [a for a in data["assets"] if not a.is_archived]:
        if rng.random() < 0.8:
            planned = _random_date(rng, TODAY - timedelta(days=540), TODAY - timedelta(days=10))
            record = MaintenanceRecord(
                asset_id=asset.id,
                service_type=rng.choice(["to", "diagnostics", "repair"]),
                planned_at=planned,
                completed_at=planned + timedelta(days=rng.randint(0, 6)),
                cost_rub=round(rng.uniform(5_000, 180_000), 2),
                status="done",
                replaced_component="Накопитель" if rng.random() < 0.2 else None,
                vendor_note_enc=encrypt_text("Работы выполнены подрядчиком, замечаний нет"),
                created_by=engineer.id,
                created_at=_dt(planned - timedelta(days=7)),
            )
            db.session.add(record)
            records.append(record)
        if rng.random() < 0.22:
            planned = _random_date(rng, TODAY + timedelta(days=3), TODAY + timedelta(days=120))
            record = MaintenanceRecord(
                asset_id=asset.id,
                service_type=rng.choice(["to", "diagnostics"]),
                planned_at=planned,
                status="planned",
                cost_rub=round(rng.uniform(5_000, 90_000), 2),
                created_by=engineer.id,
                created_at=utcnow() - timedelta(days=rng.randint(1, 30)),
            )
            db.session.add(record)
            records.append(record)

    # Противоречия: списан, но ТО запланировано на будущее.
    for asset in data["contradiction_assets"]:
        record = MaintenanceRecord(
            asset_id=asset.id,
            service_type="to",
            planned_at=TODAY + timedelta(days=rng.randint(14, 60)),
            status="planned",
            cost_rub=25_000.0,
            created_by=engineer.id,
            created_at=utcnow() - timedelta(days=5),
        )
        db.session.add(record)
        records.append(record)
    db.session.flush()
    return records


def _seed_telemetry(rng: random.Random, data: dict, mongo) -> dict:
    """Снимки диагностики за 12 месяцев + повторные/производные снимки."""
    if mongo is None or not mongo.available():
        return {"saved": 0, "duplicates": 0}

    dark_ids = data["dark_ids"]
    telemetry_assets = [
        asset
        for asset in data["assets"]
        if asset.id not in dark_ids
        and asset.type is not None
        and asset.type.category in ("system", "disk", "component")
    ]

    today = TODAY
    months = []
    cursor = date(today.year, today.month, 1)
    for _ in range(12):
        months.append(cursor)
        cursor = date(cursor.year - 1, 12, 1) if cursor.month == 1 else date(cursor.year, cursor.month - 1, 1)
    months = list(reversed(months))

    docs: list[dict] = []
    for asset in telemetry_assets:
        base_fill = asset.fill_ratio or 0.6
        for index, month in enumerate(months):
            growth = 0.82 + 0.18 * (index / max(1, len(months) - 1))
            used = round(float(asset.capacity_tb or 0) * base_fill * growth, 2)
            usable = float(asset.capacity_tb or 0)
            smart = rng.choices([0, 0, 0, 1, 2, 3], weights=[55, 20, 10, 8, 5, 2])[0]
            wear = round(min(0.99, max(0.02, 0.15 + index * 0.045 + rng.uniform(-0.05, 0.05))), 4)
            downtime = round(rng.choice([0, 0, 0, 1.5, 3.0, 7.5, 14.0]), 2)
            last_day = month.replace(day=28)
            captured = _dt(min(last_day, today))
            payload = {
                "asset_id": asset.id,
                "inventory_number": asset.inventory_number,
                "captured_at": captured,
                "capacity": {"usable_tb": usable, "used_tb": used},
                "health": {"smart_alerts": smart, "wear_used": wear},
                "availability": {"downtime_hours": downtime, "period_hours": 720.0},
                "risk_index": compute_asset_risk(
                    asset,
                    {
                        "capacity": {"usable_tb": usable, "used_tb": used},
                        "health": {"smart_alerts": smart, "wear_used": wear},
                        "availability": {"downtime_hours": downtime, "period_hours": 720.0},
                    },
                ),
                "recommendations": (
                    ["Проверить SMART-предупреждения"] if smart else ["Плановое наблюдение"]
                ),
                "source_file": "telemetry_seed_12m.csv",
                "checksum_sha256": hashlib.sha256(
                    f"{asset.inventory_number}|{captured.isoformat()}|{usable}|{used}|{smart}|{wear}".encode()
                ).hexdigest(),
                "imported_at": utcnow(),
            }
            docs.append(payload)

    # Повторные снимки (тот же актив и та же дата) — 20 документов.
    duplicates = 0
    for doc in rng.sample(docs, 20):
        duplicate = {k: v for k, v in doc.items() if k != "_id"}
        docs.append(duplicate)
        duplicates += 1

    # Производные снимки (идентичные показатели в следующем месяце) — 15 документов.
    for doc in rng.sample(docs[: len(docs) // 2], 15):
        derived = {k: v for k, v in doc.items() if k != "_id"}
        captured = doc["captured_at"]
        if isinstance(captured, datetime):
            year, month = (captured.year + 1, 1) if captured.month == 12 else (captured.year, captured.month + 1)
            derived["captured_at"] = datetime(year, month, 28, 10, 0)
        docs.append(derived)
        duplicates += 1

    saved = mongo.insert_telemetry(docs)
    return {"saved": saved, "duplicates": duplicates, "assets": len(telemetry_assets), "months": len(months)}


def _seed_history(mongo, data: dict) -> int:
    """История индекса E: пересчёт метрик на конец последних 6 месяцев."""
    if mongo is None or not mongo.available():
        return 0
    snapshots = 0
    today = TODAY
    cursor = date(today.year, today.month, 1)
    month_ends = []
    for _ in range(6):
        last_day = cursor - timedelta(days=1)
        month_ends.append(last_day)
        cursor = date(cursor.year - 1, 12, 1) if cursor.month == 1 else date(cursor.year, cursor.month - 1, 1)
    for as_of in reversed(month_ends):
        metrics = compute_metrics(as_of=as_of, mongo=mongo, persist=False)
        if metrics.get("E") is None:
            continue
        mongo.add_metrics_snapshot(
            {
                "computed_at": _dt(as_of, 23),
                "as_of": as_of.isoformat(),
                "E": metrics["E"],
                "Q": metrics["Q"],
                "groups": metrics["scores"],
                "weights": metrics["weights"],
                "completeness": metrics["completeness"],
                "missing": metrics["missing"],
                "counts": metrics["counts"],
                "source": "seed_history",
            }
        )
        snapshots += 1
    return snapshots


def _seed_deletion_request(refs: dict, data: dict) -> DeletionRequest | None:
    if not data["archived_assets"]:
        return None
    asset = data["archived_assets"][0]
    request = DeletionRequest(
        asset_id=asset.id,
        requested_by=refs["users"][1].id,
        requested_at=utcnow() - timedelta(days=3),
        reason="Истёк срок хранения; оборудование физически утилизировано, требуется подтверждение очистки",
        status="pending",
        freed_tb=float(asset.capacity_tb or 0),
    )
    db.session.add(request)
    return request


def _seed_import_sources(refs: dict, data: dict, mongo, telemetry_info: dict) -> None:
    """Метаданные импортированных источников (MongoDB + зеркало SQLite)."""
    engineer = refs["users"][1]
    registry_rows = [
        {
            "inventory_number": a.inventory_number,
            "serial_number": a.serial_number,
            "type_code": a.type.code if a.type else None,
            "location_name": a.location.name if a.location else None,
            "capacity_tb": a.capacity_tb,
            "commissioned_at": a.commissioned_at.isoformat() if a.commissioned_at else None,
        }
        for a in data["assets"]
    ]
    buffer = io.StringIO()
    fieldnames = ["inventory_number", "serial_number", "type_code", "location_name", "capacity_tb", "commissioned_at"]
    writer = csv.DictWriter(buffer, fieldnames=fieldnames)
    writer.writeheader()
    writer.writerows(registry_rows)
    registry_bytes = buffer.getvalue().encode("utf-8")
    registry_checksum = hashlib.sha256(registry_bytes).hexdigest()

    telemetry_checksum = hashlib.sha256(
        f"telemetry_seed_{telemetry_info.get('saved', 0)}".encode()
    ).hexdigest()

    batches = [
        ImportBatch(
            kind="registry",
            file_name="storage_registry_seed.csv",
            file_size=len(registry_bytes),
            checksum_sha256=registry_checksum,
            records_count=len(data["assets"]),
            errors_count=0,
            uploaded_by=engineer.id,
            mongo_saved=False,
            details=json.dumps({"note": "исходный реестр, загруженный при засеве"}, ensure_ascii=False),
        ),
        ImportBatch(
            kind="telemetry",
            file_name="telemetry_seed_12m.csv",
            file_size=telemetry_info.get("saved", 0) * 900,
            checksum_sha256=telemetry_checksum,
            records_count=telemetry_info.get("saved", 0),
            errors_count=0,
            uploaded_by=engineer.id,
            mongo_saved=False,
        ),
    ]
    db.session.add_all(batches)
    db.session.flush()

    if mongo is not None and mongo.available():
        saved = mongo.add_source_metadata(
            {
                "kind": "registry",
                "uploaded_by": engineer.id,
                "file_name": "storage_registry_seed.csv",
                "file_size": len(registry_bytes),
                "checksum_sha256": registry_checksum,
                "records_count": len(data["assets"]),
                "errors_count": 0,
                "details": {"note": "исходный реестр, загруженный при засеве", "batch_id": batches[0].id},
            }
        )
        batches[0].mongo_saved = saved
        saved = mongo.add_source_metadata(
            {
                "kind": "telemetry",
                "uploaded_by": engineer.id,
                "file_name": "telemetry_seed_12m.csv",
                "file_size": telemetry_info.get("saved", 0) * 900,
                "checksum_sha256": telemetry_checksum,
                "records_count": telemetry_info.get("saved", 0),
                "errors_count": 0,
                "details": {"note": "снимки диагностики за 12 месяцев", "batch_id": batches[1].id},
            }
        )
        batches[1].mongo_saved = saved

    log_action(
        "import",
        "asset",
        None,
        details={"file": "storage_registry_seed.csv", "records": len(data["assets"]), "source": "seed"},
        user=engineer,
        commit=False,
    )
    log_action(
        "import",
        "telemetry",
        None,
        details={"file": "telemetry_seed_12m.csv", "records": telemetry_info.get("saved", 0), "source": "seed"},
        user=engineer,
        commit=False,
    )


def seed_database(app, mongo=None) -> dict:
    """Полный воспроизводимый засев. Вызывать внутри app.app_context()."""
    rng = random.Random(SEED)
    reset_all(mongo)
    refs = _seed_reference_data(rng)
    data = _seed_assets(rng, refs)
    db.session.flush()
    events = _seed_events(rng, refs, data)
    maintenance = _seed_maintenance(rng, refs, data)
    request = _seed_deletion_request(refs, data)
    db.session.commit()

    telemetry_info = _seed_telemetry(rng, data, mongo)
    _seed_import_sources(refs, data, mongo, telemetry_info)

    # Обновляем last_seen_at по телеметрии (для не «тёмных» активов).
    if mongo is not None and mongo.available():
        latest = mongo.latest_telemetry_map()
        for asset in data["assets"]:
            doc = latest.get(asset.id)
            if not doc:
                continue
            captured = doc.get("captured_at")
            if isinstance(captured, datetime):
                if asset.id in data["dark_ids"]:
                    continue
                if asset.last_seen_at is None or asset.last_seen_at < captured:
                    asset.last_seen_at = captured
        db.session.commit()

    history_count = _seed_history(mongo, data)
    db.session.commit()

    return {
        "users": db.session.query(User).count(),
        "locations": db.session.query(StorageLocation).count(),
        "types": db.session.query(StorageType).count(),
        "assets": db.session.query(StorageAsset).count(),
        "events": db.session.query(LifecycleEvent).count(),
        "maintenance": db.session.query(MaintenanceRecord).count(),
        "telemetry": telemetry_info.get("saved", 0),
        "telemetry_duplicates": telemetry_info.get("duplicates", 0),
        "history_snapshots": history_count,
        "deletion_requests": db.session.query(DeletionRequest).count(),
        "audit": db.session.query(AuditLog).count(),
        "checksum_registry": hashlib.sha256(
            json.dumps(
                [a.inventory_number for a in data["assets"]], ensure_ascii=False, sort_keys=True
            ).encode()
        ).hexdigest(),
    }
