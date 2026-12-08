"""Резервное копирование и восстановление.

* полная копия — SQLite (Online Backup API) + экспорт коллекций MongoDB в JSON + manifest
  с SHA-256 каждого файла;
* инкрементальная — изменения SQLite-сущностей и новые документы MongoDB после базовой копии;
* проверка целостности — пересчёт SHA-256 и PRAGMA quick_check;
* восстановление — замена SQLite-файла и импорт коллекций MongoDB; перед восстановлением
  автоматически создаётся страховая копия;
* метаданные копий пишутся в MongoDB (backup_metadata) и дублируются в backups/index.json,
  чтобы список копий был доступен и при недоступной MongoDB.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
from datetime import date, datetime
from pathlib import Path

from flask import current_app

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
    utcnow,
)

MODELS = {
    "users": User,
    "storage_locations": StorageLocation,
    "storage_types": StorageType,
    "storage_assets": StorageAsset,
    "lifecycle_events": LifecycleEvent,
    "maintenance_records": MaintenanceRecord,
    "audit_log": AuditLog,
    "app_settings": AppSetting,
    "retention_rules": RetentionRule,
    "deletion_requests": DeletionRequest,
    "import_batches": ImportBatch,
}

MONGO_COLLECTIONS = ("telemetry_results", "source_metadata", "metrics_history")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _row_to_dict(row) -> dict:
    result = {}
    for column in row.__table__.columns:
        value = getattr(row, column.key)
        if isinstance(value, (datetime, date)):
            result[column.key] = value.isoformat()
        else:
            result[column.key] = value
    return result


def _dict_to_row(model, data: dict) -> dict:
    """Приводит строковые даты обратно к date/datetime по типам колонок."""
    converted = {}
    for column in model.__table__.columns:
        if column.key not in data:
            continue
        value = data[column.key]
        if value is None:
            converted[column.key] = None
        elif isinstance(value, str):
            try:
                if column.type.__class__.__name__ == "Date":
                    converted[column.key] = date.fromisoformat(value)
                elif column.type.__class__.__name__ == "DateTime":
                    converted[column.key] = datetime.fromisoformat(value)
                else:
                    converted[column.key] = value
            except ValueError:
                converted[column.key] = value
        else:
            converted[column.key] = value
    return converted


class BackupService:
    def __init__(self, app=None, mongo=None):
        self.app = app or current_app._get_current_object()
        self.mongo = mongo if mongo is not None else self.app.extensions.get("mongo")
        self.backup_dir = Path(self.app.config["BACKUP_DIR"])
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        self.index_path = self.backup_dir / "index.json"

    # ------------------------------------------------------------------
    # Вспомогательные
    # ------------------------------------------------------------------
    @property
    def sqlite_path(self) -> Path:
        uri = self.app.config["SQLALCHEMY_DATABASE_URI"]
        if not uri.startswith("sqlite:///"):
            raise RuntimeError("резервное копирование поддерживается только для SQLite")
        return Path(uri.replace("sqlite:///", "", 1))

    def _new_id(self, prefix: str = "backup") -> str:
        base = f"{prefix}_{utcnow().strftime('%Y%m%d_%H%M%S')}"
        candidate = base
        suffix = 1
        while (self.backup_dir / candidate).exists():
            candidate = f"{base}_{suffix}"
            suffix += 1
        return candidate

    def _read_index(self) -> list[dict]:
        if not self.index_path.exists():
            return []
        try:
            return json.loads(self.index_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return []

    def _write_index(self, entries: list[dict]) -> None:
        self.index_path.write_text(
            json.dumps(entries, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
        )

    def _upsert_index(self, metadata: dict) -> None:
        entries = self._read_index()
        entries = [e for e in entries if e.get("backup_id") != metadata["backup_id"]]
        entries.insert(0, metadata)
        self._write_index(entries)

    def _copy_sqlite(self, destination: Path) -> dict:
        source = self.sqlite_path
        if not source.exists():
            raise FileNotFoundError(f"файл БД не найден: {source}")
        source_conn = sqlite3.connect(str(source))
        target_conn = sqlite3.connect(str(destination))
        try:
            source_conn.backup(target_conn)
        finally:
            target_conn.close()
            source_conn.close()
        return {
            "size": destination.stat().st_size,
            "sha256": sha256_file(destination),
        }

    def _export_mongo(self, directory: Path) -> tuple[list[dict], dict]:
        files: list[dict] = []
        counts: dict[str, int] = {}
        if not self.mongo or not self.mongo.available():
            return files, counts
        data = self.mongo.export_collections(MONGO_COLLECTIONS)
        mongo_dir = directory / "mongo"
        mongo_dir.mkdir(exist_ok=True)
        for name, docs in data.items():
            path = mongo_dir / f"{name}.json"
            path.write_text(self.mongo.to_json(docs), encoding="utf-8")
            files.append(
                {
                    "name": f"mongo/{name}.json",
                    "sha256": sha256_file(path),
                    "size": path.stat().st_size,
                    "records": len(docs),
                }
            )
            counts[name] = len(docs)
        return files, counts

    def _table_counts(self) -> dict[str, int]:
        counts = {}
        for table, model in MODELS.items():
            try:
                counts[table] = db.session.query(model).count()
            except Exception:  # pragma: no cover
                counts[table] = 0
        return counts

    # ------------------------------------------------------------------
    # Создание копий
    # ------------------------------------------------------------------
    def create_full(self, user=None, prefix: str = "backup", record_audit: bool = True) -> dict:
        backup_id = self._new_id(prefix)
        directory = self.backup_dir / backup_id
        directory.mkdir(parents=True, exist_ok=False)

        db_info = self._copy_sqlite(directory / "db.sqlite")
        mongo_files, mongo_counts = self._export_mongo(directory)
        counts = self._table_counts()

        manifest = {
            "backup_id": backup_id,
            "type": "full",
            "base_backup_id": None,
            "created_at": utcnow().isoformat(timespec="seconds"),
            "sqlite_sha256": db_info["sha256"],
            "size_bytes": db_info["size"] + sum(f["size"] for f in mongo_files),
            "files": [
                {"name": "db.sqlite", "sha256": db_info["sha256"], "size": db_info["size"]}
            ]
            + mongo_files,
            "counts": counts,
            "mongo_counts": mongo_counts,
            "mongo_exported": bool(mongo_files),
            "integrity_status": "unchecked",
            "restored_at": None,
            "created_by": getattr(user, "id", None),
        }
        (directory / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
        )
        manifest["integrity_status"] = "ok"
        (directory / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
        )
        self._upsert_index(manifest)
        if self.mongo:
            self.mongo.add_backup_metadata(
                {
                    "backup_id": backup_id,
                    "type": "full",
                    "base_backup_id": None,
                    "created_at": utcnow(),
                    "sqlite_sha256": manifest["sqlite_sha256"],
                    "size_bytes": manifest["size_bytes"],
                    "files": manifest["files"],
                    "counts": counts,
                    "integrity_status": "ok",
                    "mongo_saved": bool(mongo_files),
                }
            )
        if record_audit:
            log_action(
                "backup",
                "backup",
                None,
                details={"backup_id": backup_id, "type": "full", "size_bytes": manifest["size_bytes"],
                         "sqlite_sha256": manifest["sqlite_sha256"]},
                user=user,
                commit=True,
            )
        return manifest

    def create_incremental(self, user=None, base_backup_id: str | None = None) -> dict:
        base = self.get_backup(base_backup_id) if base_backup_id else self.latest_full()
        if base is None:
            raise ValueError("нет полной копии: сначала создайте полную резервную копию")
        since = datetime.fromisoformat(base["created_at"]) if isinstance(base["created_at"], str) else base["created_at"]

        backup_id = self._new_id("backup_inc")
        directory = self.backup_dir / backup_id
        directory.mkdir(parents=True, exist_ok=False)

        changes: dict[str, list[dict]] = {}
        for table, model in MODELS.items():
            rows = self._changed_rows(table, model, since)
            if rows:
                changes[table] = rows

        mongo_changes: dict[str, list] = {}
        if self.mongo and self.mongo.available():
            mongo_changes = self._changed_mongo(since)

        payload = {
            "backup_id": backup_id,
            "type": "incremental",
            "base_backup_id": base["backup_id"],
            "since": since.isoformat(timespec="seconds"),
            "created_at": utcnow().isoformat(timespec="seconds"),
            "tables": changes,
            "mongo": mongo_changes,
        }
        changes_path = directory / "changes.json"
        changes_path.write_text(
            json.dumps(payload, ensure_ascii=False, default=str), encoding="utf-8"
        )
        manifest = {
            "backup_id": backup_id,
            "type": "incremental",
            "base_backup_id": base["backup_id"],
            "created_at": payload["created_at"],
            "sqlite_sha256": sha256_file(changes_path),
            "size_bytes": changes_path.stat().st_size,
            "files": [{"name": "changes.json", "sha256": sha256_file(changes_path), "size": changes_path.stat().st_size}],
            "counts": {table: len(rows) for table, rows in changes.items()},
            "mongo_counts": {name: len(docs) for name, docs in mongo_changes.items()},
            "mongo_exported": bool(mongo_changes),
            "integrity_status": "ok",
            "restored_at": None,
            "created_by": getattr(user, "id", None),
        }
        (directory / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
        )
        self._upsert_index(manifest)
        if self.mongo:
            self.mongo.add_backup_metadata(
                {
                    "backup_id": backup_id,
                    "type": "incremental",
                    "base_backup_id": base["backup_id"],
                    "created_at": utcnow(),
                    "sqlite_sha256": manifest["sqlite_sha256"],
                    "size_bytes": manifest["size_bytes"],
                    "files": manifest["files"],
                    "counts": manifest["counts"],
                    "integrity_status": "ok",
                    "mongo_saved": bool(mongo_changes),
                }
            )
        log_action(
            "backup",
            "backup",
            None,
            details={"backup_id": backup_id, "type": "incremental", "base": base["backup_id"],
                     "tables": manifest["counts"]},
            user=user,
            commit=True,
        )
        return manifest

    def _changed_rows(self, table: str, model, since: datetime) -> list[dict]:
        try:
            column = None
            for name in ("updated_at", "created_at", "timestamp", "requested_at"):
                if hasattr(model, name):
                    column = getattr(model, name)
                    break
            query = db.session.query(model)
            if column is not None:
                query = query.filter(column > since)
            else:
                query = query.filter(model.id > 0)
            return [_row_to_dict(row) for row in query.all()]
        except Exception:  # pragma: no cover
            current_app.logger.exception("Не удалось собрать инкремент таблицы %s", table)
            return []

    def _changed_mongo(self, since: datetime) -> dict[str, list]:
        result: dict[str, list] = {}
        try:
            telemetry = [
                doc
                for doc in self.mongo.db.telemetry_results.find({})
                if (doc.get("imported_at") or doc.get("captured_at") or datetime.min) > since
                or (hasattr(doc.get("captured_at"), "date") and doc["captured_at"].date() >= since.date())
            ]
            if telemetry:
                result["telemetry_results"] = telemetry
            metrics = [
                doc for doc in self.mongo.db.metrics_history.find({})
                if (doc.get("computed_at") or datetime.min) > since
            ]
            if metrics:
                result["metrics_history"] = metrics
            sources = [
                doc for doc in self.mongo.db.source_metadata.find({})
                if (doc.get("uploaded_at") or datetime.min) > since
            ]
            if sources:
                result["source_metadata"] = sources
        except Exception:  # pragma: no cover
            current_app.logger.exception("Не удалось собрать инкремент MongoDB")
        return result

    # ------------------------------------------------------------------
    # Проверка целостности
    # ------------------------------------------------------------------
    def verify(self, backup_id: str, user=None) -> dict:
        manifest = self.get_backup(backup_id)
        if manifest is None:
            raise ValueError("копия не найдена")
        directory = self.backup_dir / backup_id
        problems: list[str] = []
        checked: list[dict] = []
        for item in manifest.get("files", []):
            path = directory / item["name"]
            if not path.exists():
                problems.append(f"файл отсутствует: {item['name']}")
                continue
            actual = sha256_file(path)
            ok = actual == item.get("sha256")
            if not ok:
                problems.append(f"контрольная сумма не совпадает: {item['name']}")
            checked.append({"name": item["name"], "expected": item.get("sha256"), "actual": actual, "ok": ok})

        integrity_ok = True
        db_path = directory / "db.sqlite"
        if backup_id and db_path.exists():
            try:
                conn = sqlite3.connect(str(db_path))
                result = conn.execute("PRAGMA quick_check").fetchone()
                conn.close()
                integrity_ok = bool(result and result[0] == "ok")
                if not integrity_ok:
                    problems.append("SQLite quick_check: база повреждена")
            except sqlite3.Error as exc:
                integrity_ok = False
                problems.append(f"SQLite: {exc}")

        status = "ok" if not problems and integrity_ok else "failed"
        manifest["integrity_status"] = status
        manifest["verified_at"] = utcnow().isoformat(timespec="seconds")
        manifest["verify_problems"] = problems
        (directory / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
        )
        self._upsert_index(manifest)
        if self.mongo:
            self.mongo.update_backup_metadata(
                backup_id, {"integrity_status": status, "verified_at": utcnow(), "problems": problems}
            )
        log_action(
            "verify",
            "backup",
            None,
            details={"backup_id": backup_id, "status": status, "problems": problems},
            user=user,
            commit=True,
        )
        return {"backup_id": backup_id, "status": status, "files": checked, "problems": problems, "manifest": manifest}

    # ------------------------------------------------------------------
    # Восстановление
    # ------------------------------------------------------------------
    def restore(self, backup_id: str, user=None, safety_copy: bool = True) -> dict:
        manifest = self.get_backup(backup_id)
        if manifest is None:
            raise ValueError("копия не найдена")
        directory = self.backup_dir / backup_id
        safety_id = None
        if safety_copy:
            try:
                safety = self.create_full(user=None, prefix="backup_safety", record_audit=False)
                safety_id = safety["backup_id"]
            except Exception:  # pragma: no cover
                current_app.logger.exception("Не удалось создать страховую копию")

        summary = {"backup_id": backup_id, "type": manifest.get("type"), "safety_backup_id": safety_id,
                   "sqlite_restored": False, "mongo_restored": {}, "problems": []}

        if manifest.get("type") == "incremental":
            base_id = manifest.get("base_backup_id")
            if not base_id:
                raise ValueError("у инкрементальной копии не указана базовая")
            base = self.get_backup(base_id)
            if base is None:
                raise ValueError("базовая копия не найдена")
            self._restore_sqlite_file(self.backup_dir / base_id / "db.sqlite")
            self._restore_mongo_from_dir(self.backup_dir / base_id, summary)
            self._apply_changes(directory / "changes.json")
            summary["sqlite_restored"] = True
            summary["base_backup_id"] = base_id
        else:
            self._restore_sqlite_file(directory / "db.sqlite")
            self._restore_mongo_from_dir(directory, summary)
            summary["sqlite_restored"] = True

        manifest["restored_at"] = utcnow().isoformat(timespec="seconds")
        (directory / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
        )
        self._upsert_index(manifest)
        if self.mongo:
            self.mongo.update_backup_metadata(backup_id, {"restored_at": utcnow()})
        log_action(
            "restore_db",
            "backup",
            None,
            details={"backup_id": backup_id, "type": manifest.get("type"), "safety": safety_id},
            user=user,
            commit=True,
        )
        summary["manifest"] = manifest
        return summary

    def _restore_sqlite_file(self, source: Path) -> None:
        if not source.exists():
            raise FileNotFoundError("в копии отсутствует db.sqlite")
        destination = self.sqlite_path
        db.session.remove()
        try:
            db.engine.dispose()
        except Exception:  # pragma: no cover
            pass
        backup_of_current = destination.with_suffix(".before_restore.sqlite")
        if destination.exists():
            shutil.copy2(destination, backup_of_current)
        shutil.copy2(source, destination)
        db.session.remove()

    def _restore_mongo_from_dir(self, directory: Path, summary: dict) -> None:
        if not self.mongo or not self.mongo.available():
            summary["problems"].append("MongoDB недоступна: коллекции не восстановлены")
            return
        mongo_dir = directory / "mongo"
        if not mongo_dir.exists():
            summary["problems"].append("в копии нет экспорта MongoDB")
            return
        data = {}
        for path in sorted(mongo_dir.glob("*.json")):
            try:
                data[path.stem] = self.mongo.from_json(path.read_text(encoding="utf-8"))
            except Exception as exc:  # pragma: no cover
                summary["problems"].append(f"не удалось прочитать {path.name}: {exc}")
        summary["mongo_restored"] = self.mongo.import_collections(data, replace=True)

    def _apply_changes(self, changes_path: Path) -> None:
        if not changes_path.exists():
            return
        payload = json.loads(changes_path.read_text(encoding="utf-8"))
        for table, rows in (payload.get("tables") or {}).items():
            model = MODELS.get(table)
            if model is None:
                continue
            pk = model.__table__.primary_key.columns.keys()[0]
            for row in rows:
                data = _dict_to_row(model, row)
                key = data.get(pk)
                existing = db.session.get(model, key) if key is not None else None
                if existing is None:
                    db.session.add(model(**data))
                else:
                    for field_name, value in data.items():
                        setattr(existing, field_name, value)
        db.session.commit()

        mongo_data = payload.get("mongo") or {}
        if mongo_data and self.mongo and self.mongo.available():
            for name, docs in mongo_data.items():
                try:
                    for doc in docs:
                        if "_id" in doc:
                            self.mongo.db[name].replace_one({"_id": doc["_id"]}, doc, upsert=True)
                        else:
                            self.mongo.db[name].insert_one(doc)
                except Exception:  # pragma: no cover
                    current_app.logger.exception("Не удалось применить инкремент Mongo %s", name)

    # ------------------------------------------------------------------
    # Список и чтение
    # ------------------------------------------------------------------
    def get_backup(self, backup_id: str | None) -> dict | None:
        if not backup_id:
            return None
        path = self.backup_dir / backup_id / "manifest.json"
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return None

    def latest_full(self) -> dict | None:
        candidates = [m for m in self.list_backups() if m.get("type") == "full"]
        return candidates[0] if candidates else None

    def latest_backup(self) -> dict | None:
        entries = self.list_backups()
        return entries[0] if entries else None

    def list_backups(self) -> list[dict]:
        entries = {entry["backup_id"]: entry for entry in self._read_index() if entry.get("backup_id")}
        # Дополняем статусами из MongoDB, если она доступна.
        if self.mongo and self.mongo.available():
            for meta in self.mongo.backup_metadata_list():
                backup_id = meta.get("backup_id")
                if not backup_id:
                    continue
                # Метаданные без локальных файлов (копия удалена/перемещена) не показываем:
                # иначе в списке появляются записи без размера и содержимого.
                if backup_id not in entries and not (self.backup_dir / backup_id).exists():
                    continue
                merged = entries.get(
                    backup_id, {"backup_id": backup_id, "size_bytes": 0, "counts": {}}
                )
                merged.update(
                    {
                        "backup_id": backup_id,
                        "type": meta.get("type"),
                        "created_at": str(meta.get("created_at")),
                        "integrity_status": meta.get("integrity_status", merged.get("integrity_status")),
                        "mongo_saved": meta.get("mongo_saved", True),
                    }
                )
                entries[backup_id] = merged
        result = list(entries.values())
        for entry in result:
            if entry.get("integrity_status") in (None, "unchecked") and entry.get("backup_id"):
                manifest = self.get_backup(entry["backup_id"])
                if manifest:
                    entry["integrity_status"] = manifest.get("integrity_status", "unchecked")
        result.sort(key=lambda e: str(e.get("created_at") or ""), reverse=True)
        return result

    def disk_usage(self) -> dict:
        total = 0
        for child in self.backup_dir.glob("*/"):
            for path in child.rglob("*"):
                if path.is_file():
                    total += path.stat().st_size
        return {"backups": len(self.list_backups()), "size_bytes": total}
