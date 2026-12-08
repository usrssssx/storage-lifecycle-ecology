"""Импорт реестра и снимков диагностики, история источников."""
from __future__ import annotations

import csv
import io

from flask import (
    Blueprint,
    Response,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)
from flask_login import current_user, login_required

from ..audit import log_action
from ..extensions import db
from ..models import ImportBatch, StorageAsset, StorageLocation, StorageType
from ..services.importers import import_registry, import_telemetry

bp = Blueprint("imports", __name__)


def _read_upload():
    upload = request.files.get("file")
    if upload is None or not upload.filename:
        raise ValueError("Выберите файл CSV или JSON.")
    filename = upload.filename
    if not filename.lower().endswith((".csv", ".json")):
        raise ValueError("Поддерживаются только файлы CSV и JSON.")
    data = upload.read()
    if not data:
        raise ValueError("Файл пуст.")
    if len(data) > current_app.config["MAX_CONTENT_LENGTH"]:
        raise ValueError("Файл превышает 8 МБ.")
    return filename, data


@bp.get("/import")
@login_required
def index():
    batches = ImportBatch.query.order_by(ImportBatch.uploaded_at.desc()).limit(10).all()
    return render_template("imports/index.html", batches=batches)


@bp.post("/import/registry")
@login_required
def registry():
    try:
        filename, data = _read_upload()
    except ValueError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("imports.index"))
    mongo = current_app.extensions.get("mongo")
    result = import_registry(filename, data, current_user, mongo)
    log_action(
        "import",
        "asset",
        result.batch_id,
        details={
            "file": filename,
            "total": result.total,
            "created": result.created,
            "updated": result.updated,
            "errors": len(result.errors),
        },
        user=current_user,
        commit=True,
    )
    level = "success" if not result.errors else ("warning" if result.ok else "danger")
    flash(
        f"Импорт завершён: создано {result.created}, обновлено {result.updated}, "
        f"ошибок {len(result.errors)}, пропущено {result.skipped}.",
        level,
    )
    return render_template("imports/result.html", result=result, kind="registry")


@bp.post("/import/telemetry")
@login_required
def telemetry():
    try:
        filename, data = _read_upload()
    except ValueError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("imports.index"))
    mongo = current_app.extensions.get("mongo")
    result = import_telemetry(filename, data, current_user, mongo)
    level = "success" if not result.errors else ("warning" if result.created else "danger")
    flash(
        f"Импорт диагностики: сохранено {result.created} снимков, ошибок {len(result.errors)}, "
        f"пропущено {result.skipped}.",
        level,
    )
    return render_template("imports/result.html", result=result, kind="telemetry")


@bp.get("/import/history")
@login_required
def history():
    mongo = current_app.extensions.get("mongo")
    batches = ImportBatch.query.order_by(ImportBatch.uploaded_at.desc()).limit(50).all()
    source_metadata = mongo.source_metadata_list(50) if mongo is not None else []
    return render_template(
        "imports/history.html",
        batches=batches,
        source_metadata=source_metadata,
        mongo_available=bool(mongo and mongo.available()),
    )


@bp.get("/import/sample/<kind>")
@login_required
def sample(kind: str):
    if kind == "registry_errors":
        rows = [
            ["inventory_number", "type_code", "location_name", "serial_number", "commissioned_at", "capacity_tb"],
            ["INV-9001", "STORAGE_SYSTEM", "Москва, ЦОД-1 «Главный»", "SN90010001", "2024-05-12", "120"],
            ["", "NAS", "Москва, ЦОД-1 «Главный»", "SN90010002", "2024-06-01", "48"],
            ["INV-9003", "UNKNOWN_TYPE", "Москва, ЦОД-1 «Главный»", "SN90010003", "2024-06-01", "24"],
            ["INV-9004", "HDD", "Несуществующая площадка", "SN90010004", "2024-06-01", "8"],
            ["INV-9005", "HDD", "Санкт-Петербург, ЦОД-3", "SN90010005", "not-a-date", "8"],
            ["INV-9006", "SSD", "Санкт-Петербург, ЦОД-3", "SN90010006", "2024-06-01", "-4"],
            ["INV-9007", "HDD", "Казань, ЦОД-4", "SN90010007", "2024-06-01", "12"],
            ["INV-9008", "SSD", "Казань, ЦОД-4", "SN90010008", "2024-07-15", "4"],
        ]
        filename = "registry_with_errors.csv"
    elif kind == "registry_valid":
        buffer = io.StringIO()
        writer = csv.writer(buffer, delimiter=";")
        writer.writerow(
            ["inventory_number", "type_code", "location_name", "serial_number", "commissioned_at",
             "capacity_tb", "warranty_until", "vendor_model", "status"]
        )
        type_codes = [t.code for t in StorageType.query.order_by(StorageType.id).limit(4)]
        locations = [loc.name for loc in StorageLocation.query.order_by(StorageLocation.id).limit(2)]
        for index in range(1, 6):
            writer.writerow(
                [
                    f"INV-IMPORT-{index:03d}",
                    type_codes[(index - 1) % len(type_codes)],
                    locations[(index - 1) % len(locations)],
                    f"SNIMP{index:05d}",
                    f"2025-0{(index % 9) + 1}-15",
                    str(8 + index * 4),
                    "2029-12-31",
                    "Импортированная модель",
                    "active",
                ]
            )
        filename = "registry_valid.csv"
        return Response(
            buffer.getvalue(),
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": f"attachment; filename={filename}"},
        )
    elif kind == "telemetry":
        buffer = io.StringIO()
        writer = csv.writer(buffer, delimiter=";")
        writer.writerow(
            ["inventory_number", "captured_at", "capacity_tb", "used_tb", "smart_alerts", "wear_used",
             "downtime_hours", "period_hours"]
        )
        assets = (
            StorageAsset.query.filter(StorageAsset.deleted_at.is_(None), StorageAsset.capacity_tb > 0)
            .order_by(StorageAsset.id)
            .limit(10)
            .all()
        )
        for index, asset in enumerate(assets, start=1):
            writer.writerow(
                [
                    asset.inventory_number,
                    f"2026-12-{(index % 9) + 1:02d}",
                    asset.capacity_tb,
                    round((asset.capacity_tb or 0) * 0.7, 2),
                    index % 3,
                    round(0.2 + index * 0.05, 2),
                    index % 5,
                    720,
                ]
            )
        writer.writerow(["INV-NOT-EXISTS", "2026-12-01", "10", "5", "0", "0.1", "0", "720"])
        filename = "telemetry_sample.csv"
    else:
        flash("Неизвестный образец файла.", "danger")
        return redirect(url_for("imports.index"))

    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    writer.writerows(rows)
    return Response(
        buffer.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )
