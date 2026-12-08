#!/usr/bin/env python3
"""Демонстрация полного цикла резервного копирования и восстановления.

Сценарий:
    1. полная копия SQLite + MongoDB с контрольными суммами SHA-256;
    2. изменение данных (актив в реестре + событие);
    3. инкрементальная копия относительно полной;
    4. восстановление из полной копии и проверка целостности;
    5. проверка, что изменение исчезло (данные вернулись к состоянию копии);
    6. восстановление инкрементальной копии и проверка, что изменение вернулось;
    7. повторное восстановление полной копии (чистое исходное состояние).

Запуск:  python scripts/demo_backup_cycle.py
"""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import create_app  # noqa: E402
from app.extensions import db  # noqa: E402
from app.models import LifecycleEvent, StorageAsset, User, utcnow  # noqa: E402
from app.services.backup import BackupService  # noqa: E402

MASK = "DEMO-CHANGE-2026"


def line(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


def main() -> int:
    app = create_app()
    failures: list[str] = []
    with app.app_context():
        mongo = app.extensions.get("mongo")
        service = BackupService(app, mongo=mongo)
        admin = User.query.filter_by(email="admin@storage.local").first()

        asset = (
            StorageAsset.query.filter(StorageAsset.deleted_at.is_(None), StorageAsset.capacity_tb > 0)
            .order_by(StorageAsset.id)
            .first()
        )
        if asset is None:
            print("ОШИБКА: в БД нет активов. Сначала выполните python scripts/seed.py")
            return 2
        asset_id = asset.id
        original_used = asset.used_tb
        original_notes = asset.notes

        line("1. Полная резервная копия")
        full = service.create_full(user=admin, prefix="demo_full")
        print(f"ID: {full['backup_id']}")
        print(f"Размер: {full['size_bytes']} байт")
        print(f"SHA-256 db.sqlite: {full['sqlite_sha256']}")
        print(f"Файлов в манифесте: {len(full['files'])}")
        verify_full = service.verify(full["backup_id"], user=admin)
        print(f"Проверка целостности: {verify_full['status']}")
        if verify_full["status"] != "ok":
            failures.append("полная копия не прошла проверку целостности")

        line("2. Изменение данных после копии")
        print(f"Актив: {asset.inventory_number}, занято было: {original_used} ТБ")
        asset.used_tb = round(float(original_used or 0) + 1.25, 2)
        asset.notes = f"Изменение для демонстрации восстановления {MASK}"
        asset.updated_at = utcnow()
        event = LifecycleEvent(
            asset_id=asset.id,
            user_id=admin.id if admin else None,
            event_type="modernization",
            event_at=utcnow(),
            details=f"Событие добавлено после копии {MASK}",
        )
        db.session.add(event)
        db.session.commit()
        changed_used = asset.used_tb
        print(f"Занято после изменения: {changed_used} ТБ")
        print(f"Событий у актива: {db.session.query(LifecycleEvent).filter_by(asset_id=asset.id).count()}")

        line("3. Инкрементальная копия")
        incremental = service.create_incremental(user=admin, base_backup_id=full["backup_id"])
        print(f"ID: {incremental['backup_id']} (база: {incremental['base_backup_id']})")
        print(f"Размер: {incremental['size_bytes']} байт")
        print(f"SHA-256 changes.json: {incremental['sqlite_sha256']}")
        print(f"Изменённых таблиц: {incremental['counts']}")
        verify_inc = service.verify(incremental["backup_id"], user=admin)
        print(f"Проверка целостности: {verify_inc['status']}")
        if verify_inc["status"] != "ok":
            failures.append("инкрементальная копия не прошла проверку целостности")

        line("4. Восстановление из полной копии")
        result = service.restore(full["backup_id"], user=admin)
        print(f"SQLite восстановлена: {result['sqlite_restored']}")
        print(f"MongoDB восстановлена: {result['mongo_restored'] or 'нет (недоступна)'}")
        asset = db.session.get(StorageAsset, asset_id)
        print(f"Занято после восстановления: {asset.used_tb} ТБ")
        print(f"Примечание: {asset.notes}")
        if float(asset.used_tb or 0) != float(original_used or 0):
            failures.append("после восстановления полной копии значение used_tb не совпало с исходным")
        if (asset.notes or "") != (original_notes or ""):
            failures.append("после восстановления полной копии примечание не совпало с исходным")
        verify_after = service.verify(full["backup_id"], user=admin)
        print(f"Проверка целостности после восстановления: {verify_after['status']}")
        if verify_after["status"] != "ok":
            failures.append("копия не прошла проверку после восстановления")

        line("5. Восстановление из инкрементальной копии")
        result = service.restore(incremental["backup_id"], user=admin)
        asset = db.session.get(StorageAsset, asset_id)
        print(f"Занято после инкремента: {asset.used_tb} ТБ (ожидалось {changed_used})")
        print(f"Примечание: {asset.notes}")
        if float(asset.used_tb or 0) != float(changed_used):
            failures.append("инкрементальная копия не восстановила изменение used_tb")
        if MASK not in (asset.notes or ""):
            failures.append("инкрементальная копия не восстановила примечание")

        line("6. Возврат к исходному состоянию")
        service.restore(full["backup_id"], user=admin)
        asset = db.session.get(StorageAsset, asset_id)
        print(f"Занято: {asset.used_tb} ТБ, примечание восстановлено: {(asset.notes or '') == (original_notes or '')}")
        if float(asset.used_tb or 0) != float(original_used or 0):
            failures.append("не удалось вернуть исходное состояние")

        print("\n" + "-" * 78)
        if failures:
            print("РЕЗУЛЬТАТ: ОШИБКИ")
            for failure in failures:
                print(f"  - {failure}")
            return 1
        print("РЕЗУЛЬТАТ: полный цикл «копия → изменение → восстановление → проверка» пройден успешно.")
        print("Контрольные суммы SHA-256 совпали, состояние данных соответствует копиям.")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
