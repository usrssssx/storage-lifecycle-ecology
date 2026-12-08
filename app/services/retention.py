"""Управление жизненным циклом данных (retention) и безопасное удаление.

Логика:
* правила хранения настраиваются по категориям (registry, telemetry, lifecycle_events,
  audit_log, backup);
* автоматический перевод в архив выполняется для реестра (is_archived);
* удаление данных инициируется заявкой, а выполняется только после подтверждения
  уполномоченным пользователем (администратором) с указанием метода безопасной очистки;
* система не стирает данные на физическом носителе, а фиксирует подтверждение
  криптографической очистки/размагничивания/физического уничтожения в журнале;
* после подтверждения запись актива становится tombstone (deleted_at), а снимки
  телеметрии удаляются из MongoDB.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from flask import current_app

from ..audit import log_action, snapshot
from ..extensions import db
from ..models import (
    AppSetting,
    DeletionRequest,
    LifecycleEvent,
    MaintenanceRecord,
    RetentionRule,
    StorageAsset,
    utcnow,
)
from ..services.metrics import build_context, last_seen_map

DEFAULT_RULES = [
    ("registry", "Реестр оборудования", 1095, 365, True),
    ("telemetry", "Снимки диагностики", 365, 180, True),
    ("lifecycle_events", "События жизненного цикла", 1825, 1095, True),
    ("audit_log", "Журнал аудита", 2555, 1825, False),
    ("backup", "Резервные копии", 180, 90, True),
]


def ensure_default_rules() -> None:
    changed = False
    for category, name, retention, archive_after, auto in DEFAULT_RULES:
        if not db.session.query(RetentionRule).filter_by(category=category).first():
            db.session.add(
                RetentionRule(
                    category=category,
                    name=name,
                    retention_days=retention,
                    archive_after_days=archive_after,
                    auto_archive=auto,
                    enabled=True,
                )
            )
            changed = True
    if changed:
        db.session.commit()


def run_auto_archive(user=None, mongo=None, days: int | None = None) -> dict:
    """Автоматический перевод в архив по правилам и создание заявок на удаление.

    1. Активы без обращений дольше archive_after_days правила registry → архив.
    2. Активы, находящиеся в архиве дольше retention_days → заявка на безопасное удаление.
    """
    ensure_default_rules()
    registry_rule = db.session.query(RetentionRule).filter_by(category="registry").first()
    if registry_rule is None or not registry_rule.enabled:
        return {"archived": 0, "requested": 0, "message": "Правило реестра отключено"}

    archive_days = days if days is not None else registry_rule.archive_after_days
    context = build_context(mongo=mongo)
    seen = last_seen_map(context)
    now = datetime.combine(context["as_of"], datetime.max.time())

    archived = 0
    requested = 0
    archived_assets: list[StorageAsset] = []
    for asset in context["assets"]:
        if asset.is_archived or asset.deleted_at is not None:
            continue
        last_seen = seen.get(asset.id)
        if last_seen is None:
            continue
        if (now - last_seen).days > archive_days:
            old = snapshot(asset)
            asset.is_archived = True
            asset.archived_at = utcnow()
            log_action(
                "archive",
                "asset",
                asset.id,
                old=old,
                new=snapshot(asset),
                details={"reason": f"нет обращений более {archive_days} дней", "rule": "retention"},
            )
            archived += 1
            archived_assets.append(asset)

    # Заявки на удаление для давно архивных активов.
    retention_days = registry_rule.retention_days
    for asset in db.session.query(StorageAsset).filter(
        StorageAsset.is_archived.is_(True),
        StorageAsset.deleted_at.is_(None),
        StorageAsset.archived_at.isnot(None),
    ):
        if (utcnow() - asset.archived_at).days <= retention_days:
            continue
        exists = (
            db.session.query(DeletionRequest)
            .filter_by(asset_id=asset.id, status="pending")
            .first()
        )
        if exists:
            continue
        request = DeletionRequest(
            asset_id=asset.id,
            requested_by=getattr(user, "id", None),
            reason=f"Истёк срок хранения ({retention_days} дней) по правилу retention",
            status="pending",
            freed_tb=float(asset.capacity_tb or 0),
        )
        db.session.add(request)
        requested += 1

    db.session.commit()
    log_action(
        "retention_run",
        "retention_rule",
        registry_rule.id,
        details={"archived": archived, "requested": requested, "archive_days": archive_days},
        user=user,
        commit=True,
    )
    return {
        "archived": archived,
        "requested": requested,
        "archive_days": archive_days,
        "archived_assets": archived_assets,
        "message": f"В архив переведено активов: {archived}; создано заявок на удаление: {requested}",
    }


def create_deletion_request(asset: StorageAsset, user, reason: str) -> DeletionRequest:
    existing = (
        db.session.query(DeletionRequest)
        .filter_by(asset_id=asset.id, status="pending")
        .first()
    )
    if existing:
        return existing
    request = DeletionRequest(
        asset_id=asset.id,
        requested_by=getattr(user, "id", None),
        reason=reason or "Заявка инженера на архивирование/удаление",
        status="pending",
        freed_tb=float(asset.capacity_tb or 0),
    )
    db.session.add(request)
    db.session.commit()
    log_action(
        "create",
        "deletion_request",
        request.id,
        details={"asset": asset.inventory_number, "reason": request.reason, "freed_tb": request.freed_tb},
        user=user,
        commit=True,
    )
    return request


def approve_deletion(request_id: int, admin, method: str, note: str, mongo=None) -> DeletionRequest:
    """Подтверждает безопасное удаление. Только администратор (проверка в маршруте)."""
    if method not in {"crypto_erase", "degauss", "physical_destroy"}:
        raise ValueError("недопустимый метод безопасной очистки")
    request = db.session.get(DeletionRequest, request_id)
    if request is None:
        raise ValueError("заявка не найдена")
    if request.status != "pending":
        raise ValueError("заявка уже обработана")

    asset = db.session.get(StorageAsset, request.asset_id)
    if asset is None:
        raise ValueError("актив не найден")

    old = snapshot(asset)
    request.status = "disposed"
    request.approved_by = getattr(admin, "id", None)
    request.approved_at = utcnow()
    request.sanitization_method = method
    request.sanitization_note = note
    request.applied_at = utcnow()

    asset.deleted_at = utcnow()
    asset.deletion_reason = f"Безопасное удаление: {method}. {note or ''}".strip()
    asset.is_archived = True
    asset.archived_at = asset.archived_at or utcnow()
    asset.status = "retired"

    telemetry_removed = 0
    if mongo is not None:
        telemetry_removed = mongo.delete_telemetry_for_asset(asset.id)

    db.session.commit()
    log_action(
        "delete_confirm",
        "deletion_request",
        request.id,
        old=old,
        new=snapshot(asset),
        details={
            "asset": asset.inventory_number,
            "method": method,
            "method_title": request.method_title,
            "note": note,
            "freed_tb": request.freed_tb,
            "telemetry_removed": telemetry_removed,
            "physical_media_note": "система не стирает данные на носителе; зафиксировано подтверждение безопасной очистки",
        },
        user=admin,
        commit=True,
    )
    return request


def reject_deletion(request_id: int, admin, reason: str) -> DeletionRequest:
    request = db.session.get(DeletionRequest, request_id)
    if request is None:
        raise ValueError("заявка не найдена")
    if request.status != "pending":
        raise ValueError("заявка уже обработана")
    request.status = "rejected"
    request.approved_by = getattr(admin, "id", None)
    request.approved_at = utcnow()
    request.rejection_reason = reason or "Причина не указана"
    db.session.commit()
    log_action(
        "edit",
        "deletion_request",
        request.id,
        details={"status": "rejected", "reason": request.rejection_reason},
        user=admin,
        commit=True,
    )
    return request


def retention_stats(mongo=None) -> dict:
    ensure_default_rules()
    rules = db.session.query(RetentionRule).order_by(RetentionRule.id).all()
    now = utcnow()
    assets = db.session.query(StorageAsset).filter(StorageAsset.deleted_at.is_(None)).all()
    archived = [a for a in assets if a.is_archived]
    pending = db.session.query(DeletionRequest).filter_by(status="pending").count()
    disposed = db.session.query(DeletionRequest).filter_by(status="disposed").count()

    dataset: list[dict] = []
    for rule in rules:
        if rule.category == "registry":
            rows = len(assets)
        elif rule.category == "telemetry":
            rows = mongo.count_telemetry() if mongo is not None else 0
        elif rule.category == "lifecycle_events":
            rows = db.session.query(LifecycleEvent).count()
        elif rule.category == "audit_log":
            from ..models import AuditLog

            rows = db.session.query(AuditLog).count()
        else:
            rows = 0
        old_rows = 0
        if rule.category == "registry":
            old_rows = sum(1 for a in archived if a.archived_at and (now - a.archived_at).days > rule.retention_days)
        elif rule.category == "lifecycle_events":
            cutoff = now - timedelta(days=rule.retention_days)
            old_rows = db.session.query(LifecycleEvent).filter(LifecycleEvent.event_at < cutoff).count()
        dataset.append(
            {
                "rule": rule,
                "rows": rows,
                "old_rows": old_rows,
                "retention_days": rule.retention_days,
            }
        )
    return {
        "rules": rules,
        "dataset": dataset,
        "archived": len(archived),
        "pending": pending,
        "disposed": disposed,
        "assets": len(assets),
        "archived_tb": round(sum(float(a.capacity_tb or 0) for a in archived), 2),
        "eligible_delete": sum(1 for a in archived if a.archived_at and (now - a.archived_at).days > 365),
    }
