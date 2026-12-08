"""Слой доступа к MongoDB.

Коллекции: telemetry_results, source_metadata, backup_metadata, metrics_history
(см. docs/КОНТРАКТ.md, §4).

Ключевое требование устойчивости: при недоступной MongoDB приложение продолжает работу.
Все методы ловят ошибки драйвера, журналируют их и возвращают безопасные значения
(None / [] / 0 / False). Наружу исключения не выбрасываются.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Any

from bson import json_util
from pymongo import ASCENDING, DESCENDING, MongoClient
from pymongo.errors import PyMongoError

logger = logging.getLogger(__name__)

COLLECTIONS = ("telemetry_results", "source_metadata", "backup_metadata", "metrics_history")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class MongoStore:
    def __init__(self, uri: str, dbname: str, timeout_ms: int = 1500):
        self.uri = uri
        self.dbname = dbname
        self.timeout_ms = timeout_ms
        self._client: MongoClient | None = None
        self._last_check = 0.0
        self._last_status = False
        self._connect()

    # ------------------------------------------------------------------
    # Подключение и доступность
    # ------------------------------------------------------------------
    def _connect(self) -> None:
        try:
            self._client = MongoClient(
                self.uri,
                serverSelectionTimeoutMS=self.timeout_ms,
                connectTimeoutMS=self.timeout_ms,
                socketTimeoutMS=self.timeout_ms * 2,
            )
            self._ensure_indexes()
        except Exception as exc:  # pragma: no cover - зависит от среды
            logger.warning("MongoDB: ошибка инициализации: %s", exc)
            self._client = None

    def _ensure_indexes(self) -> None:
        if self._client is None:
            return
        db = self._client[self.dbname]
        db.telemetry_results.create_index([("asset_id", ASCENDING), ("captured_at", DESCENDING)])
        db.telemetry_results.create_index([("captured_at", DESCENDING)])
        db.source_metadata.create_index([("uploaded_at", DESCENDING)])
        db.backup_metadata.create_index([("backup_id", ASCENDING)], unique=True)
        db.metrics_history.create_index([("computed_at", DESCENDING)])

    @property
    def client(self) -> MongoClient | None:
        return self._client

    @property
    def db(self):
        if self._client is None:
            return None
        return self._client[self.dbname]

    def available(self, force: bool = False, ttl: float = 5.0) -> bool:
        """Проверка доступности с кэшированием на 5 секунд."""
        now = time.monotonic()
        if not force and (now - self._last_check) < ttl:
            return self._last_status
        self._last_check = now
        try:
            if self._client is None:
                self._last_status = False
                return False
            self._client.admin.command("ping")
            self._last_status = True
        except Exception as exc:
            logger.warning("MongoDB недоступна: %s", exc)
            self._last_status = False
        return self._last_status

    def status(self) -> dict:
        ok = self.available()
        counts = {}
        if ok:
            for name in COLLECTIONS:
                try:
                    counts[name] = self.db[name].count_documents({})
                except PyMongoError:
                    counts[name] = None
        return {"available": ok, "uri": self.uri, "db": self.dbname, "counts": counts}

    # ------------------------------------------------------------------
    # Телеметрия
    # ------------------------------------------------------------------
    def insert_telemetry(self, docs: list[dict]) -> int:
        if not docs:
            return 0
        try:
            if not self.available():
                return 0
            result = self.db.telemetry_results.insert_many(docs)
            return len(result.inserted_ids)
        except PyMongoError as exc:
            logger.warning("MongoDB: не удалось сохранить телеметрию: %s", exc)
            return 0

    def telemetry_docs(self, asset_id: int | None = None, limit: int | None = None) -> list[dict]:
        try:
            if not self.available():
                return []
            query = {"asset_id": asset_id} if asset_id is not None else {}
            cursor = self.db.telemetry_results.find(query).sort("captured_at", DESCENDING)
            if limit:
                cursor = cursor.limit(limit)
            return list(cursor)
        except PyMongoError as exc:
            logger.warning("MongoDB: ошибка чтения телеметрии: %s", exc)
            return []

    def latest_telemetry(self, asset_id: int) -> dict | None:
        docs = self.telemetry_docs(asset_id, limit=1)
        return docs[0] if docs else None

    def latest_telemetry_map(self) -> dict[int, dict]:
        """Последний снимок по каждому активу."""
        result: dict[int, dict] = {}
        try:
            if not self.available():
                return result
            cursor = self.db.telemetry_results.find({}).sort(
                [("asset_id", ASCENDING), ("captured_at", DESCENDING)]
            )
            for doc in cursor:
                asset_id = doc.get("asset_id")
                if asset_id is not None and asset_id not in result:
                    result[int(asset_id)] = doc
        except PyMongoError as exc:
            logger.warning("MongoDB: ошибка чтения последней телеметрии: %s", exc)
        return result

    def telemetry_for_metrics(self) -> list[dict]:
        """Компактная выборка снимков для расчёта метрик избыточности/динамики."""
        try:
            if not self.available():
                return []
            projection = {
                "asset_id": 1,
                "captured_at": 1,
                "capacity": 1,
                "health": 1,
                "availability": 1,
                "checksum_sha256": 1,
            }
            return list(self.db.telemetry_results.find({}, projection).sort("captured_at", ASCENDING))
        except PyMongoError as exc:
            logger.warning("MongoDB: ошибка выборки телеметрии для метрик: %s", exc)
            return []

    def count_telemetry(self) -> int:
        try:
            if not self.available():
                return 0
            return self.db.telemetry_results.count_documents({})
        except PyMongoError:
            return 0

    def delete_telemetry_for_asset(self, asset_id: int) -> int:
        try:
            if not self.available():
                return 0
            return self.db.telemetry_results.delete_many({"asset_id": asset_id}).deleted_count
        except PyMongoError as exc:
            logger.warning("MongoDB: ошибка удаления телеметрии: %s", exc)
            return 0

    # ------------------------------------------------------------------
    # Метаданные источников
    # ------------------------------------------------------------------
    def add_source_metadata(self, doc: dict) -> bool:
        try:
            if not self.available():
                return False
            doc = dict(doc)
            doc.setdefault("uploaded_at", _utcnow())
            self.db.source_metadata.insert_one(doc)
            return True
        except PyMongoError as exc:
            logger.warning("MongoDB: не удалось сохранить метаданные источника: %s", exc)
            return False

    def source_metadata_list(self, limit: int = 50) -> list[dict]:
        try:
            if not self.available():
                return []
            return list(self.db.source_metadata.find({}).sort("uploaded_at", DESCENDING).limit(limit))
        except PyMongoError:
            return []

    # ------------------------------------------------------------------
    # Метаданные резервных копий
    # ------------------------------------------------------------------
    def add_backup_metadata(self, doc: dict) -> bool:
        try:
            if not self.available():
                return False
            doc = dict(doc)
            doc.setdefault("created_at", _utcnow())
            self.db.backup_metadata.update_one(
                {"backup_id": doc["backup_id"]}, {"$set": doc}, upsert=True
            )
            return True
        except PyMongoError as exc:
            logger.warning("MongoDB: не удалось сохранить метаданные копии: %s", exc)
            return False

    def update_backup_metadata(self, backup_id: str, fields: dict) -> bool:
        try:
            if not self.available():
                return False
            self.db.backup_metadata.update_one({"backup_id": backup_id}, {"$set": fields})
            return True
        except PyMongoError:
            return False

    def backup_metadata_list(self, limit: int = 100) -> list[dict]:
        try:
            if not self.available():
                return []
            return list(self.db.backup_metadata.find({}).sort("created_at", DESCENDING).limit(limit))
        except PyMongoError:
            return []

    # ------------------------------------------------------------------
    # История метрик
    # ------------------------------------------------------------------
    def add_metrics_snapshot(self, doc: dict) -> bool:
        try:
            if not self.available():
                return False
            doc = dict(doc)
            doc.setdefault("computed_at", _utcnow())
            self.db.metrics_history.insert_one(doc)
            return True
        except PyMongoError as exc:
            logger.warning("MongoDB: не удалось сохранить снимок метрик: %s", exc)
            return False

    def metrics_history(self, limit: int = 12) -> list[dict]:
        try:
            if not self.available():
                return []
            docs = list(self.db.metrics_history.find({}).sort("computed_at", DESCENDING).limit(limit))
            return list(reversed(docs))
        except PyMongoError:
            return []

    # ------------------------------------------------------------------
    # Экспорт/импорт для резервного копирования
    # ------------------------------------------------------------------
    def export_collections(self, names: tuple[str, ...] = COLLECTIONS) -> dict[str, list]:
        data: dict[str, list] = {}
        if not self.available():
            return data
        for name in names:
            try:
                data[name] = list(self.db[name].find({}))
            except PyMongoError:
                data[name] = []
        return data

    def import_collections(self, data: dict[str, list], replace: bool = True) -> dict[str, int]:
        """Восстанавливает коллекции. Возвращает число вставленных документов."""
        counts: dict[str, int] = {}
        if not self.available():
            return counts
        for name, docs in data.items():
            try:
                if replace:
                    self.db[name].delete_many({})
                if docs:
                    self.db[name].insert_many(docs)
                counts[name] = len(docs)
            except PyMongoError as exc:
                logger.warning("MongoDB: ошибка восстановления коллекции %s: %s", name, exc)
                counts[name] = 0
        return counts

    # ------------------------------------------------------------------
    # Утилиты
    # ------------------------------------------------------------------
    @staticmethod
    def to_json(docs: Any) -> str:
        return json_util.dumps(docs, ensure_ascii=False, default=str)

    @staticmethod
    def from_json(text: str) -> Any:
        return json_util.loads(text)
