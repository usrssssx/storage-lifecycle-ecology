"""Тесты импорта реестра CSV/JSON: отчёт об ошибках по строкам, SHA-256, обновление записей."""
from __future__ import annotations

import io
import json

from app.models import ImportBatch, StorageAsset, StorageLocation, StorageType


def _multipart(data: bytes, filename: str):
    return {"file": (io.BytesIO(data), filename)}


def _refs(app):
    with app.app_context():
        storage_type = StorageType.query.order_by(StorageType.id).first()
        location = StorageLocation.query.order_by(StorageLocation.id).first()
        return storage_type.code, location.name


def test_csv_import_with_errors_reports_rows(app, engineer):
    type_code, location_name = _refs(app)
    csv_text = (
        "inventory_number;type_code;location_name;serial_number;commissioned_at;capacity_tb\n"
        f"INV-IMP-001;{type_code};{location_name};SNIMP001;2024-01-15;10\n"
        ";NAS;Москва, ЦОД-1 «Главный»;SNIMP002;2024-02-01;5\n"
        f"INV-IMP-003;UNKNOWN_TYPE;{location_name};SNIMP003;2024-02-01;5\n"
        f"INV-IMP-004;{type_code};{location_name};SNIMP004;not-a-date;5\n"
        f"INV-IMP-005;{type_code};{location_name};SNIMP005;2024-03-01;7\n"
    ).encode("utf-8")
    response = engineer.post(
        "/import/registry",
        data=_multipart(csv_text, "registry_test.csv"),
        content_type="multipart/form-data",
    )
    assert response.status_code == 200
    text = response.get_data(as_text=True)
    assert "обязательное поле не заполнено" in text
    assert "неизвестный код типа" in text
    assert "некорректная дата" in text
    assert "стр. 3" in text

    with app.app_context():
        created = StorageAsset.query.filter(StorageAsset.inventory_number.in_(["INV-IMP-001", "INV-IMP-005"])).all()
        assert len(created) == 2
        for asset in created:
            assert asset.checksum_sha256 and len(asset.checksum_sha256) == 64
        assert StorageAsset.query.filter_by(inventory_number="INV-IMP-003").first() is None
        batch = ImportBatch.query.order_by(ImportBatch.id.desc()).first()
        assert batch.kind == "registry"
        assert batch.errors_count >= 3
        assert batch.records_count == 5


def test_json_import(app, engineer):
    type_code, location_name = _refs(app)
    payload = [
        {
            "inventory_number": "INV-JSON-001",
            "type_code": type_code,
            "location_name": location_name,
            "serial_number": "SNJSON001",
            "commissioned_at": "2025-01-10",
            "capacity_tb": 12.5,
            "warranty_until": "2030-01-10",
        },
        {
            "inventory_number": "INV-JSON-002",
            "type_code": type_code,
            "location_name": location_name,
            "serial_number": "SNJSON002",
            "commissioned_at": "2025-02-01",
            "capacity_tb": -1,
        },
    ]
    response = engineer.post(
        "/import/registry",
        data=_multipart(json.dumps(payload).encode("utf-8"), "registry_test.json"),
        content_type="multipart/form-data",
    )
    assert response.status_code == 200
    assert "отрицательное значение" in response.get_data(as_text=True)
    with app.app_context():
        assert StorageAsset.query.filter_by(inventory_number="INV-JSON-001").first() is not None
        assert StorageAsset.query.filter_by(inventory_number="INV-JSON-002").first() is None


def test_reimport_updates_existing_asset(app, engineer):
    type_code, location_name = _refs(app)
    first = (
        "inventory_number,type_code,location_name,serial_number,commissioned_at,capacity_tb\n"
        f"INV-REIMP-001,{type_code},\"{location_name}\",SNREIMP001,2024-01-01,10\n"
    ).encode("utf-8")
    engineer.post("/import/registry", data=_multipart(first, "reimport1.csv"), content_type="multipart/form-data")
    second = (
        "inventory_number,type_code,location_name,serial_number,commissioned_at,capacity_tb\n"
        f"INV-REIMP-001,{type_code},\"{location_name}\",SNREIMP001,2024-01-01,20\n"
    ).encode("utf-8")
    response = engineer.post(
        "/import/registry", data=_multipart(second, "reimport2.csv"), content_type="multipart/form-data"
    )
    assert response.status_code == 200
    with app.app_context():
        assets = StorageAsset.query.filter_by(inventory_number="INV-REIMP-001").all()
        assert len(assets) == 1
        assert assets[0].capacity_tb == 20


def test_file_without_required_columns_reports_file_error(app, engineer):
    response = engineer.post(
        "/import/registry",
        data=_multipart(b"foo;bar\n1;2\n", "bad.csv"),
        content_type="multipart/form-data",
    )
    assert response.status_code == 200
    assert "обязательное поле не заполнено" in response.get_data(as_text=True)
