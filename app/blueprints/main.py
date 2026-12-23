"""Дашборд, страница «Об авторе», настройки удельных показателей."""
from __future__ import annotations

import json

from flask import Blueprint, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from ..audit import log_action
from ..extensions import db
from ..models import AppSetting, DeletionRequest, StorageAsset
from ..security import admin_required
from ..services.cost import compute_costs
from ..services.metrics import compute_metrics
from ..utils import ValidationError, form_float, form_int

bp = Blueprint("main", __name__)

AUTHOR = {
    "name": "Глущенко Даниил Витальевич",
    "group": "ИД23-2",
    "university": "Финансовый университет при Правительстве Российской Федерации",
    "faculty": "Факультет информационных технологий и анализа больших данных",
    "discipline": "Экология данных",
    "supervisor": "Эбрахим Али",
    "email": "daniil.glushenko@example.ru",
    "telegram": "@daniil_glushenko",
    "start": "октябрь 2026",
    "finish": "декабрь 2026",
    "experience": (
        "Практический опыт разработки учебных и прикладных веб-приложений на Python: "
        "Flask, SQLAlchemy, Jinja2, Bootstrap, REST API. Работа с реляционными СУБД "
        "(SQLite, PostgreSQL) и нереляционным хранилищем MongoDB, построение ETL-импорта "
        "CSV/JSON, проектирование схем данных и журналирование изменений. Знаком с "
        "контейнеризацией, Git, основами информационной безопасности веб-приложений "
        "(хеширование паролей, CSRF, разграничение ролей, шифрование чувствительных полей)."
    ),
}


@bp.get("/")
@login_required
def dashboard():
    mongo = current_app.extensions.get("mongo")
    metrics = compute_metrics(mongo=mongo)
    telemetry_count = mongo.count_telemetry() if mongo is not None else 0
    costs = compute_costs(metrics, telemetry_docs=telemetry_count)
    history = mongo.metrics_history(12) if mongo is not None else []

    warnings: list[dict] = []
    if mongo is None or not mongo.available():
        warnings.append(
            {
                "level": "warning",
                "title": "MongoDB недоступна",
                "text": "Снимки диагностики и история метрик недоступны. Показатели избыточности телеметрии помечены как «неполные данные».",
            }
        )
    if metrics["completeness"] == "partial":
        warnings.append(
            {
                "level": "info",
                "title": "Неполные данные",
                "text": "Не рассчитаны метрики: " + ", ".join(metrics["missing"]) + ". Пропуски не считаются нулевым риском.",
            }
        )
    if metrics["counts"]["risk_high"]:
        warnings.append(
            {
                "level": "danger",
                "title": "Высокий риск эксплуатации",
                "text": f"Активов с индексом риска R ≥ 0,6: {metrics['counts']['risk_high']}. Требуется диагностика и ТО.",
            }
        )
    if metrics["counts"]["dark"]:
        warnings.append(
            {
                "level": "warning",
                "title": "«Тёмные данные»",
                "text": f"Активов без обращений более {metrics['dark_days']} дней: {metrics['counts']['dark']}. См. отчёт по избыточности.",
            }
        )
    if current_user.is_admin:
        pending = DeletionRequest.query.filter_by(status="pending").count()
        if pending:
            warnings.append(
                {
                    "level": "warning",
                    "title": "Ожидают подтверждения",
                    "text": f"Заявок на безопасное удаление: {pending}. Требуется решение администратора.",
                }
            )

    chart_payload = {
        "groups": {
            "labels": ["Объём", "Избыточность", "Актуальность", "Качество"],
            "values": [
                metrics["scores"]["volume"] or 0,
                metrics["scores"]["redundancy"] or 0,
                metrics["scores"]["relevance"] or 0,
                metrics["scores"]["quality"] or 0,
            ],
        },
        "E": metrics["E"],
        "types": metrics["distributions"]["by_type"],
        "locations": metrics["distributions"]["by_location"],
        "dynamics": metrics["dynamics"],
        "history": [
            {"date": (item.get("as_of") or ""), "E": item.get("E"), "groups": item.get("groups") or {}}
            for item in history
        ],
        "costs": costs,
        "counts": metrics["counts"],
    }
    return render_template(
        "main/dashboard.html",
        metrics=metrics,
        costs=costs,
        warnings=warnings,
        chart_json=json.dumps(chart_payload, ensure_ascii=False, default=str),
    )


@bp.get("/about")
@login_required
def about():
    mongo = current_app.extensions.get("mongo")
    stats = {
        "assets": StorageAsset.query.filter(StorageAsset.deleted_at.is_(None)).count(),
        "telemetry": mongo.count_telemetry() if mongo is not None else 0,
    }
    return render_template("main/about.html", author=AUTHOR, stats=stats)


@bp.route("/settings", methods=["GET", "POST"])
@admin_required
def settings():
    if request.method == "POST":
        try:
            cost = form_float(request.form, "cost_per_tb_month_rub", required=True, min_value=0)
            kwh = form_float(request.form, "kwh_per_tb_year", required=True, min_value=0)
            dark_days = form_int(request.form, "dark_data_days", required=True, min_value=30, max_value=3650)
            retention_days = form_int(request.form, "default_retention_days", required=True, min_value=30, max_value=7300)
            doc_bytes = form_int(request.form, "telemetry_doc_bytes", required=True, min_value=100, max_value=100000)
            values = {
                "cost_per_tb_month_rub": cost,
                "kwh_per_tb_year": kwh,
                "dark_data_days": dark_days,
                "default_retention_days": retention_days,
                "telemetry_doc_bytes": doc_bytes,
            }
            for key, value in values.items():
                AppSetting.set(key, value)
            log_action("setting", "setting", None, details={"new": values}, user=current_user, commit=True)
            flash("Настройки удельных показателей сохранены. Метрики и стоимость пересчитаны.", "success")
            return redirect(url_for("main.settings"))
        except ValidationError as exc:
            db.session.rollback()
            flash(str(exc), "danger")

    keys = [
        ("cost_per_tb_month_rub", "Стоимость хранения 1 ТБ в месяц, ₽"),
        ("kwh_per_tb_year", "Энергопотребление, кВт·ч на ТБ в год"),
        ("telemetry_doc_bytes", "Средний размер снимка телеметрии, байт"),
        ("dark_data_days", "Порог «тёмных данных», дней"),
        ("default_retention_days", "Срок хранения реестра по умолчанию, дней"),
    ]
    settings_rows = []
    for key, title in keys:
        row = db.session.get(AppSetting, key)
        settings_rows.append({"key": key, "title": title, "value": row.value if row else "",
                              "description": row.description if row else ""})
    return render_template("main/settings.html", settings=settings_rows)
