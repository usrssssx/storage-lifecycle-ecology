"""Общие фикстуры pytest: временная БД, приложение без MongoDB, засеянные данные."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import create_app  # noqa: E402
from app.services.demo_data import seed_database  # noqa: E402


@pytest.fixture(scope="session")
def app(tmp_path_factory):
    base = tmp_path_factory.mktemp("storage-ecology")
    data_dir = base / "data"
    backup_dir = base / "backups"
    app = create_app(
        test_config={
            "TESTING": True,
            "SECRET_KEY": "test-secret-key",
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{base / 'test.sqlite'}",
            "MONGO_ENABLED": False,
            "WTF_CSRF_ENABLED": False,
            "DATA_DIR": data_dir,
            "UPLOAD_FOLDER": data_dir / "uploads",
            "BACKUP_DIR": backup_dir,
        }
    )
    with app.app_context():
        # Засев без MongoDB: телеметрия недоступна, метрики помечаются как неполные данные.
        seed_database(app, mongo=None)
    yield app


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def engineer(app):
    client = app.test_client()
    response = client.post(
        "/login",
        data={"email": "engineer@storage.local", "password": "Engineer123!"},
        follow_redirects=True,
    )
    assert response.status_code == 200
    return client


@pytest.fixture()
def admin(app):
    client = app.test_client()
    response = client.post(
        "/login",
        data={"email": "admin@storage.local", "password": "Admin123!"},
        follow_redirects=True,
    )
    assert response.status_code == 200
    return client
