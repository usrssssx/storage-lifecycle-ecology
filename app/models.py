"""Модели реляционной БД (SQLite).

Схема соответствует docs/КОНТРАКТ.md, §3. Все временные метки — UTC.
"""
from __future__ import annotations

from datetime import date, datetime, timezone

from flask_login import UserMixin
from sqlalchemy import CheckConstraint, ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.orm import relationship

from .extensions import db, login_manager

# ---------------------------------------------------------------------------
# Справочные константы предметной области
# ---------------------------------------------------------------------------

ROLES = {"admin": "Администратор", "storage_engineer": "Инженер СХД"}

ASSET_STATUSES = {
    "stock": "На складе",
    "active": "В эксплуатации",
    "repair": "В ремонте",
    "retired": "Списан",
}

EVENT_TYPES = {
    "purchase": "Закупка",
    "commissioning": "Ввод в эксплуатацию",
    "operation": "Эксплуатация",
    "modernization": "Модернизация",
    "failure": "Отказ",
    "disk_replacement": "Замена диска",
    "decommission": "Вывод из эксплуатации",
    "audit": "Диагностика",
}

SERVICE_TYPES = {
    "to": "Техническое обслуживание",
    "diagnostics": "Диагностика",
    "repair": "Ремонт",
    "disk_replacement": "Замена диска",
}

MAINTENANCE_STATUSES = {"planned": "Запланировано", "done": "Выполнено", "cancelled": "Отменено"}

RETENTION_CATEGORIES = {
    "registry": "Реестр оборудования",
    "telemetry": "Снимки диагностики",
    "lifecycle_events": "События жизненного цикла",
    "audit_log": "Журнал аудита",
    "backup": "Резервные копии",
}

SANITIZATION_METHODS = {
    "crypto_erase": "Криптографическая очистка (уничтожение ключа)",
    "degauss": "Размагничивание (degauss)",
    "physical_destroy": "Физическое уничтожение носителя",
}

TYPE_CATEGORIES = {"system": "Система хранения", "disk": "Накопитель", "component": "Компонент"}

DELETE_STATUSES = {
    "pending": "Ожидает подтверждения",
    "approved": "Подтверждена",
    "rejected": "Отклонена",
    "disposed": "Выполнена",
}


def utcnow() -> datetime:
    """Наивное UTC-время (SQLite не хранит tz)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def to_date(value) -> date | None:
    """Приводит значение к date (для форм)."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return datetime.fromisoformat(str(value)).date()
    except ValueError:
        return None


@login_manager.user_loader
def load_user(user_id: str) -> "User | None":
    try:
        return db.session.get(User, int(user_id))
    except (TypeError, ValueError):
        return None


class User(UserMixin, db.Model):
    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(255), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(30), nullable=False, default="storage_engineer")
    full_name = db.Column(db.String(100), nullable=False)
    phone_enc = db.Column(db.Text, nullable=True)
    is_active_flag = db.Column("is_active", db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    last_login_at = db.Column(db.DateTime, nullable=True)

    events = relationship("LifecycleEvent", back_populates="user")
    audit_entries = relationship("AuditLog", back_populates="user")

    @property
    def is_active(self) -> bool:  # Flask-Login
        return bool(self.is_active_flag)

    @property
    def role_title(self) -> str:
        return ROLES.get(self.role, self.role)

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    @property
    def is_engineer(self) -> bool:
        return self.role == "storage_engineer"

    def __repr__(self) -> str:  # pragma: no cover
        return f"<User {self.email} ({self.role})>"


class StorageLocation(db.Model):
    __tablename__ = "storage_locations"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(255), unique=True, nullable=False)
    rack_code = db.Column(db.String(50), nullable=True)
    address = db.Column(db.String(255), nullable=True)
    description = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)

    assets = relationship("StorageAsset", back_populates="location")

    @property
    def total_capacity_tb(self) -> float:
        return round(sum(a.capacity_tb or 0 for a in self.assets if not a.deleted_at), 2)

    @property
    def assets_count(self) -> int:
        return sum(1 for a in self.assets if not a.deleted_at)


class StorageType(db.Model):
    __tablename__ = "storage_types"
    __table_args__ = (CheckConstraint("normative_life_months > 0", name="ck_type_life_positive"),)

    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(20), unique=True, nullable=False)
    name = db.Column(db.String(255), nullable=False)
    category = db.Column(db.String(30), nullable=False, default="system")
    normative_life_months = db.Column(db.Integer, nullable=False, default=60)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)

    assets = relationship("StorageAsset", back_populates="type")

    @property
    def category_title(self) -> str:
        return TYPE_CATEGORIES.get(self.category, self.category)


class StorageAsset(db.Model):
    __tablename__ = "storage_assets"
    __table_args__ = (
        CheckConstraint("capacity_tb >= 0", name="ck_asset_capacity_nonneg"),
        CheckConstraint("used_tb >= 0", name="ck_asset_used_nonneg"),
        CheckConstraint("purchase_cost_rub >= 0", name="ck_asset_cost_nonneg"),
        Index("ix_asset_serial", "serial_number"),
        Index("ix_asset_status", "status"),
    )

    id = db.Column(db.Integer, primary_key=True)
    inventory_number = db.Column(db.String(50), unique=True, nullable=False, index=True)
    serial_number = db.Column(db.String(100), nullable=True)
    vendor_model = db.Column(db.String(255), nullable=True)
    type_id = db.Column(db.Integer, ForeignKey("storage_types.id"), nullable=True)
    location_id = db.Column(db.Integer, ForeignKey("storage_locations.id"), nullable=True)
    parent_id = db.Column(db.Integer, ForeignKey("storage_assets.id"), nullable=True)
    capacity_tb = db.Column(db.Float, nullable=False, default=0)
    used_tb = db.Column(db.Float, nullable=False, default=0)
    commissioned_at = db.Column(db.Date, nullable=True)
    warranty_until = db.Column(db.Date, nullable=True)
    purchase_cost_rub = db.Column(db.Float, nullable=False, default=0)
    status = db.Column(db.String(20), nullable=False, default="stock")
    owner = db.Column(db.String(100), nullable=True)
    owner_contact_enc = db.Column(db.Text, nullable=True)
    checksum_sha256 = db.Column(db.String(64), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)
    last_seen_at = db.Column(db.DateTime, nullable=True)
    is_archived = db.Column(db.Boolean, nullable=False, default=False)
    archived_at = db.Column(db.DateTime, nullable=True)
    deleted_at = db.Column(db.DateTime, nullable=True)
    deletion_reason = db.Column(db.Text, nullable=True)
    notes = db.Column(db.Text, nullable=True)

    type = relationship("StorageType", back_populates="assets")
    location = relationship("StorageLocation", back_populates="assets")
    parent = relationship("StorageAsset", remote_side=[id], back_populates="children")
    children = relationship("StorageAsset", back_populates="parent", cascade="save-update")
    events = relationship(
        "LifecycleEvent", back_populates="asset", cascade="all, delete-orphan", order_by="LifecycleEvent.event_at.desc()"
    )
    maintenance = relationship(
        "MaintenanceRecord",
        back_populates="asset",
        cascade="all, delete-orphan",
        order_by="MaintenanceRecord.planned_at.desc()",
    )
    deletion_requests = relationship("DeletionRequest", back_populates="asset")

    # ------------------------------------------------------------------
    # Вычисляемые свойства (только чтение)
    # ------------------------------------------------------------------
    @property
    def status_title(self) -> str:
        return ASSET_STATUSES.get(self.status, self.status)

    @property
    def fill_ratio(self) -> float:
        if not self.capacity_tb or self.capacity_tb <= 0:
            return 0.0
        return max(0.0, min(1.0, float(self.used_tb or 0) / float(self.capacity_tb)))

    @property
    def age_days(self) -> int:
        if not self.commissioned_at:
            return 0
        base = self.commissioned_at
        if isinstance(base, datetime):
            base = base.date()
        return max(0, (date.today() - base).days)

    @property
    def age_months(self) -> float:
        return round(self.age_days / 30.44, 1)

    @property
    def warranty_expired(self) -> bool:
        if not self.warranty_until:
            return False
        base = self.warranty_until
        if isinstance(base, datetime):
            base = base.date()
        return base < date.today()

    @property
    def life_exhausted(self) -> bool:
        if not self.type or not self.type.normative_life_months:
            return False
        return self.age_months > self.type.normative_life_months

    def is_dark(self, days: int = 180, now: datetime | None = None) -> bool:
        now = now or utcnow()
        seen = self.last_seen_at or self.created_at
        if not seen:
            return True
        return (now - seen).days > days

    @property
    def risk_index(self) -> float | None:
        """Индекс риска R по последней телеметрии (см. контракт §8.10).

        Возвращает None, если телеметрии нет — «неполные данные», а не ноль.
        """
        telemetry = getattr(self, "_latest_telemetry", None)
        return compute_asset_risk(self, telemetry)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "inventory_number": self.inventory_number,
            "serial_number": self.serial_number,
            "vendor_model": self.vendor_model,
            "type_code": self.type.code if self.type else None,
            "location_name": self.location.name if self.location else None,
            "parent_id": self.parent_id,
            "capacity_tb": self.capacity_tb,
            "used_tb": self.used_tb,
            "commissioned_at": self.commissioned_at.isoformat() if self.commissioned_at else None,
            "warranty_until": self.warranty_until.isoformat() if self.warranty_until else None,
            "purchase_cost_rub": self.purchase_cost_rub,
            "status": self.status,
            "owner": self.owner,
            "checksum_sha256": self.checksum_sha256,
            "last_seen_at": self.last_seen_at.isoformat() if self.last_seen_at else None,
            "is_archived": self.is_archived,
        }

    def __repr__(self) -> str:  # pragma: no cover
        return f"<StorageAsset {self.inventory_number}>"


def compute_asset_risk(asset: StorageAsset, telemetry: dict | None) -> float | None:
    """Индекс риска эксплуатации R = 0.35U + 0.25A + 0.25F + 0.15D.

    При отсутствии телеметрии компоненты F и D неизвестны; R не считается нулевым:
    возвращается None, чтобы интерфейс показал «неполные данные».
    """
    if not telemetry:
        return None
    cap = telemetry.get("capacity") or {}
    health = telemetry.get("health") or {}
    avail = telemetry.get("availability") or {}
    usable = float(cap.get("usable_tb") or 0)
    used = float(cap.get("used_tb") or 0)
    u = min(1.0, max(0.0, used / usable)) if usable > 0 else 0.0
    life = float(asset.type.normative_life_months) if asset.type and asset.type.normative_life_months else 60.0
    a = min(1.0, asset.age_months / life) if life > 0 else 0.0
    f = min(1.0, float(health.get("smart_alerts") or 0) / 3.0)
    period = float(avail.get("period_hours") or 0)
    d = min(1.0, float(avail.get("downtime_hours") or 0) / period) if period > 0 else 0.0
    return round(0.35 * u + 0.25 * a + 0.25 * f + 0.15 * d, 4)


class LifecycleEvent(db.Model):
    __tablename__ = "lifecycle_events"
    __table_args__ = (
        CheckConstraint("downtime_hours >= 0", name="ck_event_downtime_nonneg"),
        CheckConstraint("cost_rub >= 0", name="ck_event_cost_nonneg"),
        Index("ix_event_asset_date", "asset_id", "event_at"),
    )

    id = db.Column(db.Integer, primary_key=True)
    asset_id = db.Column(db.Integer, ForeignKey("storage_assets.id"), nullable=False)
    user_id = db.Column(db.Integer, ForeignKey("users.id"), nullable=True)
    event_type = db.Column(db.String(30), nullable=False)
    event_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    downtime_hours = db.Column(db.Float, nullable=False, default=0)
    cost_rub = db.Column(db.Float, nullable=False, default=0)
    details = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    asset = relationship("StorageAsset", back_populates="events")
    user = relationship("User", back_populates="events")

    @property
    def type_title(self) -> str:
        return EVENT_TYPES.get(self.event_type, self.event_type)


class MaintenanceRecord(db.Model):
    __tablename__ = "maintenance_records"
    __table_args__ = (
        CheckConstraint("cost_rub >= 0", name="ck_maint_cost_nonneg"),
        Index("ix_maint_asset_planned", "asset_id", "planned_at"),
    )

    id = db.Column(db.Integer, primary_key=True)
    asset_id = db.Column(db.Integer, ForeignKey("storage_assets.id"), nullable=False)
    service_type = db.Column(db.String(30), nullable=False)
    planned_at = db.Column(db.Date, nullable=False)
    completed_at = db.Column(db.Date, nullable=True)
    cost_rub = db.Column(db.Float, nullable=False, default=0)
    status = db.Column(db.String(20), nullable=False, default="planned")
    replaced_component = db.Column(db.String(255), nullable=True)
    vendor_note_enc = db.Column(db.Text, nullable=True)
    created_by = db.Column(db.Integer, ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    asset = relationship("StorageAsset", back_populates="maintenance")

    @property
    def service_type_title(self) -> str:
        return SERVICE_TYPES.get(self.service_type, self.service_type)

    @property
    def status_title(self) -> str:
        return MAINTENANCE_STATUSES.get(self.status, self.status)


class AuditLog(db.Model):
    __tablename__ = "audit_log"
    __table_args__ = (Index("ix_audit_time", "timestamp"),)

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, ForeignKey("users.id"), nullable=True)
    action = db.Column(db.String(50), nullable=False)
    entity_type = db.Column(db.String(50), nullable=True)
    entity_id = db.Column(db.Integer, nullable=True)
    timestamp = db.Column(db.DateTime, nullable=False, default=utcnow)
    details = db.Column(db.Text, nullable=True)
    ip_address = db.Column(db.String(45), nullable=True)

    user = relationship("User", back_populates="audit_entries")

    ACTION_TITLES = {
        "login": "Вход",
        "logout": "Выход",
        "create": "Создание",
        "edit": "Изменение",
        "delete": "Удаление",
        "archive": "Архивирование",
        "unarchive": "Возврат из архива",
        "role_change": "Смена роли",
        "import": "Импорт",
        "retention_run": "Запуск retention",
        "delete_confirm": "Подтверждение удаления",
        "backup": "Резервная копия",
        "restore_db": "Восстановление БД",
        "verify": "Проверка целостности",
        "setting": "Настройка",
    }

    @property
    def action_title(self) -> str:
        return self.ACTION_TITLES.get(self.action, self.action)


class AppSetting(db.Model):
    __tablename__ = "app_settings"

    key = db.Column(db.String(60), primary_key=True)
    value = db.Column(db.String(255), nullable=False)
    description = db.Column(db.String(255), nullable=True)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)

    @staticmethod
    def get(key: str, default=None):
        row = db.session.get(AppSetting, key)
        return row.value if row else default

    @staticmethod
    def get_float(key: str, default: float = 0.0) -> float:
        try:
            return float(AppSetting.get(key, default))
        except (TypeError, ValueError):
            return default

    @staticmethod
    def get_int(key: str, default: int = 0) -> int:
        try:
            return int(float(AppSetting.get(key, default)))
        except (TypeError, ValueError):
            return default

    @staticmethod
    def set(key: str, value, description: str | None = None) -> "AppSetting":
        row = db.session.get(AppSetting, key)
        if row is None:
            row = AppSetting(key=key, value=str(value), description=description)
            db.session.add(row)
        else:
            row.value = str(value)
            if description:
                row.description = description
        return row


class RetentionRule(db.Model):
    __tablename__ = "retention_rules"

    id = db.Column(db.Integer, primary_key=True)
    category = db.Column(db.String(30), unique=True, nullable=False)
    name = db.Column(db.String(120), nullable=False)
    retention_days = db.Column(db.Integer, nullable=False, default=730)
    archive_after_days = db.Column(db.Integer, nullable=False, default=365)
    auto_archive = db.Column(db.Boolean, nullable=False, default=True)
    enabled = db.Column(db.Boolean, nullable=False, default=True)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)

    @property
    def category_title(self) -> str:
        return RETENTION_CATEGORIES.get(self.category, self.category)


class DeletionRequest(db.Model):
    __tablename__ = "deletion_requests"

    id = db.Column(db.Integer, primary_key=True)
    asset_id = db.Column(db.Integer, ForeignKey("storage_assets.id"), nullable=False)
    requested_by = db.Column(db.Integer, ForeignKey("users.id"), nullable=True)
    requested_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    reason = db.Column(db.Text, nullable=True)
    status = db.Column(db.String(20), nullable=False, default="pending")
    approved_by = db.Column(db.Integer, ForeignKey("users.id"), nullable=True)
    approved_at = db.Column(db.DateTime, nullable=True)
    sanitization_method = db.Column(db.String(30), nullable=True)
    sanitization_note = db.Column(db.Text, nullable=True)
    freed_tb = db.Column(db.Float, nullable=False, default=0)
    applied_at = db.Column(db.DateTime, nullable=True)
    rejection_reason = db.Column(db.Text, nullable=True)

    asset = relationship("StorageAsset", back_populates="deletion_requests")
    requester = relationship("User", foreign_keys=[requested_by])
    approver = relationship("User", foreign_keys=[approved_by])

    @property
    def status_title(self) -> str:
        return DELETE_STATUSES.get(self.status, self.status)

    @property
    def method_title(self) -> str:
        return SANITIZATION_METHODS.get(self.sanitization_method or "", "—")


class ImportBatch(db.Model):
    """Зеркало метаданных источников на случай недоступности MongoDB."""

    __tablename__ = "import_batches"

    id = db.Column(db.Integer, primary_key=True)
    kind = db.Column(db.String(20), nullable=False, default="registry")
    file_name = db.Column(db.String(255), nullable=False)
    file_size = db.Column(db.Integer, nullable=False, default=0)
    checksum_sha256 = db.Column(db.String(64), nullable=True)
    records_count = db.Column(db.Integer, nullable=False, default=0)
    errors_count = db.Column(db.Integer, nullable=False, default=0)
    uploaded_by = db.Column(db.Integer, ForeignKey("users.id"), nullable=True)
    uploaded_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    mongo_saved = db.Column(db.Boolean, nullable=False, default=False)
    details = db.Column(db.Text, nullable=True)

    user = relationship("User", foreign_keys=[uploaded_by])


__all__ = [
    "ROLES",
    "ASSET_STATUSES",
    "EVENT_TYPES",
    "SERVICE_TYPES",
    "MAINTENANCE_STATUSES",
    "RETENTION_CATEGORIES",
    "SANITIZATION_METHODS",
    "TYPE_CATEGORIES",
    "DELETE_STATUSES",
    "utcnow",
    "to_date",
    "User",
    "StorageLocation",
    "StorageType",
    "StorageAsset",
    "LifecycleEvent",
    "MaintenanceRecord",
    "AuditLog",
    "AppSetting",
    "RetentionRule",
    "DeletionRequest",
    "ImportBatch",
    "compute_asset_risk",
]
