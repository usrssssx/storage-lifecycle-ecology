#!/usr/bin/env python3
"""Воспроизводимый засев БД тестовым реестром.

Запуск:  python scripts/seed.py [--no-reset]
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import create_app  # noqa: E402
from app.services.demo_data import seed_database  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Засев БД системы учёта жизненного цикла оборудования")
    parser.add_argument("--no-reset", action="store_true", help="не очищать данные перед засевом")
    args = parser.parse_args()

    app = create_app()
    with app.app_context():
        if args.no_reset:
            from app.extensions import db
            from app.models import StorageAsset

            if db.session.query(StorageAsset).count() > 0:
                print("В БД уже есть данные. Используйте засев без --no-reset для пересоздания.")
                return 1
        mongo = app.extensions.get("mongo")
        if mongo is not None and not mongo.available():
            print("ВНИМАНИЕ: MongoDB недоступна — снимки диагностики не будут засеяны.")
            print("Запустите MongoDB: brew services start mongodb-community")
        stats = seed_database(app, mongo=mongo)
        print("Засев завершён (seed=20261208):")
        for key, value in stats.items():
            print(f"  {key:24s} {value}")
        print("\nУчётные записи:")
        print("  admin@storage.local     / Admin123!     (администратор)")
        print("  engineer@storage.local  / Engineer123!  (инженер СХД)")
        print("  engineer2@storage.local / Engineer123!  (инженер СХД)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
