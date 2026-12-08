"""Тесты резервного копирования: полная/инкрементальная копия, SHA-256, восстановление."""
from __future__ import annotations

from app.extensions import db
from app.models import StorageAsset, User
from app.services.backup import BackupService, sha256_file


def test_full_backup_verify_and_restore(app):
    with app.app_context():
        service = BackupService(app, mongo=None)
        admin = User.query.filter_by(email="admin@storage.local").first()
        asset = StorageAsset.query.filter(StorageAsset.deleted_at.is_(None)).order_by(StorageAsset.id).first()
        changed_id = asset.id
        original_notes = asset.notes
        original_used = asset.used_tb

        full = service.create_full(user=admin)
        assert full["type"] == "full"
        assert len(full["sqlite_sha256"]) == 64
        assert full["size_bytes"] > 0
        manifest_path = service.backup_dir / full["backup_id"] / "db.sqlite"
        assert manifest_path.exists()
        assert sha256_file(manifest_path) == full["sqlite_sha256"]

        verify = service.verify(full["backup_id"], user=admin)
        assert verify["status"] == "ok"

        asset.notes = "ИЗМЕНЕНО ПОСЛЕ КОПИИ"
        asset.used_tb = (asset.used_tb or 0) + 10
        db.session.commit()

        restore = service.restore(full["backup_id"], user=admin)
        assert restore["sqlite_restored"] is True
        restored = db.session.get(StorageAsset, changed_id)
        assert restored.notes == original_notes
        assert abs(float(restored.used_tb or 0) - float(original_used or 0)) < 1e-6


def test_incremental_backup_contains_changes(app):
    with app.app_context():
        service = BackupService(app, mongo=None)
        admin = User.query.filter_by(email="admin@storage.local").first()
        base = service.create_full(user=admin, prefix="test_base")
        asset = StorageAsset.query.filter(StorageAsset.deleted_at.is_(None)).order_by(StorageAsset.id.desc()).first()
        asset.notes = f"Инкрементальное изменение {asset.id}"
        db.session.commit()

        incremental = service.create_incremental(user=admin, base_backup_id=base["backup_id"])
        assert incremental["type"] == "incremental"
        assert incremental["base_backup_id"] == base["backup_id"]
        assert "storage_assets" in incremental["counts"]
        verify = service.verify(incremental["backup_id"], user=admin)
        assert verify["status"] == "ok"


def test_backup_index_lists_copies(app):
    with app.app_context():
        service = BackupService(app, mongo=None)
        backups = service.list_backups()
        assert backups
        assert all(item.get("backup_id") for item in backups)
        assert any(item.get("type") == "full" for item in backups)


def test_corrupted_copy_fails_integrity_check(app):
    with app.app_context():
        service = BackupService(app, mongo=None)
        admin = User.query.filter_by(email="admin@storage.local").first()
        manifest = service.create_full(user=admin, prefix="test_corrupt")
        db_file = service.backup_dir / manifest["backup_id"] / "db.sqlite"
        with open(db_file, "ab") as handle:
            handle.write(b"corruption")
        result = service.verify(manifest["backup_id"], user=admin)
        assert result["status"] == "failed"
        assert result["problems"]
