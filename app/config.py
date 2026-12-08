"""Конфигурация приложения.

Все параметры читаются из переменных окружения с безопасными значениями по умолчанию,
чтобы проект запускался с нуля без дополнительной настройки.
"""
from __future__ import annotations

import base64
import hashlib
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"


def _fernet_key() -> bytes:
    """Ключ Fernet: из FERNET_KEY либо детерминированно из SECRET_KEY.

    Детерминированный вывод нужен для локального запуска/демонстрации, чтобы
    зашифрованные поля читались после перезапуска без отдельного файла ключа.
    В production задаётся FERNET_KEY.
    """
    raw = os.environ.get("FERNET_KEY", "").strip()
    if raw:
        return raw.encode("utf-8")
    secret = os.environ.get("SECRET_KEY", "storage-ecology-coursework-dev-secret")
    digest = hashlib.sha256(secret.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest)


class Config:
    SECRET_KEY = os.environ.get("SECRET_KEY", "storage-ecology-coursework-dev-secret")
    FERNET_KEY = _fernet_key()

    SQLALCHEMY_DATABASE_URI = os.environ.get(
        "DATABASE_URL", f"sqlite:///{DATA_DIR / 'storage.sqlite'}"
    )
    SQLALCHEMY_TRACK_MODIFICATIONS = False

    MONGO_URI = os.environ.get("MONGO_URI", "mongodb://127.0.0.1:27017")
    MONGO_DB = os.environ.get("MONGO_DB", "storage_ecology")
    MONGO_TIMEOUT_MS = int(os.environ.get("MONGO_TIMEOUT_MS", "1500"))

    DATA_DIR = DATA_DIR
    UPLOAD_FOLDER = DATA_DIR / "uploads"
    BACKUP_DIR = BASE_DIR / "backups"
    MAX_CONTENT_LENGTH = 8 * 1024 * 1024  # 8 МБ на загружаемый файл

    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    REMEMBER_COOKIE_HTTPONLY = True

    # Профильные пороги (переопределяются настройками в БД)
    DARK_DATA_DAYS = 180
