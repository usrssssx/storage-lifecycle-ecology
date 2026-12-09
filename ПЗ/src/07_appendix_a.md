@@STRUCT ПРИЛОЖЕНИЕ А
@@ATITLE Исходный код ключевых модулей системы
В приложении приведены фрагменты исходного кода, иллюстрирующие реализацию модели данных, расчёт интегрального индекса и анализ чувствительности, средства безопасности и проверку целостности резервных копий. Полный код, история коммитов и инструкция по запуску размещены в репозитории: https://github.com/usrssssx/storage-lifecycle-ecology.
@@CODEHEAD Файл app/models.py — модель актива и вычисляемые свойства
@@CODE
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
# ... (фрагмент сокращён)
@@END
@@CODEHEAD Файл app/services/metrics.py — веса и расчёт интегрального индекса
@@CODE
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
# ... (фрагмент сокращён)
@@END
@@CODEHEAD Файл app/services/metrics.py — анализ чувствительности
@@CODE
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
# ... (фрагмент сокращён)
@@END
@@CODEHEAD Файл app/security.py — хеширование паролей, шифрование и проверка ролей
@@CODE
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


# ... (фрагмент сокращён)
@@END
