"""Резервное копирование, проверка целостности и восстановление (только администратор)."""
from __future__ import annotations

from flask import Blueprint, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user

from ..security import admin_required
from ..services.backup import BackupService

bp = Blueprint("backup", __name__)


def _service() -> BackupService:
    mongo = current_app.extensions.get("mongo")
    return BackupService(current_app._get_current_object(), mongo=mongo)


@bp.get("/backups")
@admin_required
def index():
    service = _service()
    backups = service.list_backups()
    usage = service.disk_usage()
    mongo = current_app.extensions.get("mongo")
    return render_template(
        "backup/index.html",
        backups=backups,
        usage=usage,
        mongo_available=bool(mongo and mongo.available()),
        sqlite_path=str(service.sqlite_path),
    )


@bp.post("/backups/full")
@admin_required
def create_full():
    try:
        manifest = _service().create_full(user=current_user)
        flash(
            f"Полная копия {manifest['backup_id']} создана: {manifest['size_bytes']} байт, "
            f"SHA-256 {manifest['sqlite_sha256'][:16]}…",
            "success",
        )
        return redirect(url_for("backup.detail", backup_id=manifest["backup_id"]))
    except Exception as exc:
        current_app.logger.exception("Ошибка создания полной копии")
        flash(f"Не удалось создать полную копию: {exc}", "danger")
        return redirect(url_for("backup.index"))


@bp.post("/backups/incremental")
@admin_required
def create_incremental():
    try:
        manifest = _service().create_incremental(user=current_user)
        flash(
            f"Инкрементальная копия {manifest['backup_id']} создана от {manifest['base_backup_id']}.",
            "success",
        )
        return redirect(url_for("backup.detail", backup_id=manifest["backup_id"]))
    except Exception as exc:
        current_app.logger.exception("Ошибка создания инкрементальной копии")
        flash(f"Не удалось создать инкрементальную копию: {exc}", "danger")
        return redirect(url_for("backup.index"))


@bp.get("/backups/<backup_id>")
@admin_required
def detail(backup_id: str):
    service = _service()
    manifest = service.get_backup(backup_id)
    if manifest is None:
        flash("Копия не найдена.", "danger")
        return redirect(url_for("backup.index"))
    return render_template("backup/detail.html", manifest=manifest, verify_result=None)


@bp.post("/backups/<backup_id>/verify")
@admin_required
def verify(backup_id: str):
    try:
        result = _service().verify(backup_id, user=current_user)
        manifest = result["manifest"]
        if result["status"] == "ok":
            flash("Проверка целостности пройдена: все контрольные суммы совпадают.", "success")
        else:
            flash("Проверка целостности не пройдена: " + "; ".join(result["problems"]), "danger")
        return render_template("backup/detail.html", manifest=manifest, verify_result=result)
    except Exception as exc:
        current_app.logger.exception("Ошибка проверки копии")
        flash(f"Не удалось проверить копию: {exc}", "danger")
        return redirect(url_for("backup.index"))


@bp.post("/backups/<backup_id>/restore")
@admin_required
def restore(backup_id: str):
    if request.form.get("confirm") != "on":
        flash("Подтвердите восстановление: текущие данные будут заменены содержимым копии.", "warning")
        return redirect(url_for("backup.detail", backup_id=backup_id))
    try:
        result = _service().restore(backup_id, user=current_user)
        problems = "; ".join(result.get("problems") or [])
        flash(
            f"Восстановление из {backup_id} выполнено. "
            f"SQLite: {'да' if result['sqlite_restored'] else 'нет'}; "
            f"MongoDB: {result.get('mongo_restored') or 'нет данных'}."
            + (f" Замечания: {problems}" if problems else ""),
            "success" if not problems else "warning",
        )
    except Exception as exc:
        current_app.logger.exception("Ошибка восстановления")
        flash(f"Не удалось восстановить данные: {exc}", "danger")
    return redirect(url_for("backup.index"))
