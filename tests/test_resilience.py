"""Тесты устойчивости: недоступная MongoDB, пустые выборки, обработка ошибок."""
from __future__ import annotations

from app import create_app
from app.services.demo_data import seed_database
from app.services.metrics import compute_metrics


def test_app_starts_and_works_without_mongodb(tmp_path):
    app = create_app(
        test_config={
            "TESTING": True,
            "SECRET_KEY": "test-secret",
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path / 'resilience.sqlite'}",
            "MONGO_ENABLED": True,
            "MONGO_URI": "mongodb://127.0.0.1:59999",
            "MONGO_TIMEOUT_MS": 100,
            "WTF_CSRF_ENABLED": False,
            "DATA_DIR": tmp_path / "data",
            "UPLOAD_FOLDER": tmp_path / "data" / "uploads",
            "BACKUP_DIR": tmp_path / "backups",
        }
    )
    with app.app_context():
        seed_database(app, mongo=None)
        mongo = app.extensions["mongo"]
        assert mongo.available(force=True) is False
        metrics = compute_metrics(mongo=mongo)
        # Приложение продолжает работать, метрики считаются по доступным данным.
        assert metrics["E"] is not None
        assert metrics["completeness"] == "partial"
        assert metrics["mongo_available"] is False

    client = app.test_client()
    login = client.post(
        "/login",
        data={"email": "engineer@storage.local", "password": "Engineer123!"},
        follow_redirects=True,
    )
    assert login.status_code == 200
    dashboard = client.get("/")
    assert dashboard.status_code == 200
    text = dashboard.get_data(as_text=True)
    assert "MongoDB недоступна" in text  # информативный баннер, а не трейсбек
    assert "неполные данные" in text or "Неполные данные" in text

    telemetry_page = client.get("/telemetry")
    assert telemetry_page.status_code == 200
    assert "MongoDB недоступна" in telemetry_page.get_data(as_text=True)


def test_empty_search_returns_informative_page(engineer):
    response = engineer.get("/assets?q=нет-такого-актива-12345")
    assert response.status_code == 200
    assert "Записи не найдены" in response.get_data(as_text=True)


def test_404_and_403_pages(admin, engineer):
    not_found = admin.get("/assets/999999")
    assert not_found.status_code == 404
    assert "Страница не найдена" in not_found.get_data(as_text=True)

    forbidden = engineer.get("/admin/users")
    assert forbidden.status_code == 302  # ролевой декоратор уводит на дашборд с сообщением


def test_audit_filters_and_export(admin):
    response = admin.get("/admin/audit?action=login")
    assert response.status_code == 200
    assert "Журнал аудита" in response.get_data(as_text=True)
    export = admin.get("/admin/audit/export.csv")
    assert export.status_code == 200
    assert "timestamp;user;action" in export.get_data(as_text=True)
