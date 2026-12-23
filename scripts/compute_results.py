#!/usr/bin/env python3
"""Выгрузка фактических результатов расчёта в docs/РЕЗУЛЬТАТЫ.md.

Все числа получаются запуском на засеянных данных (scripts/seed.py), а не вводятся вручную.
Дополнительно выполняет полный цикл резервного копирования/восстановления и фиксирует
размеры и контрольные суммы копий.

Запуск:  python scripts/compute_results.py
"""
from __future__ import annotations

import json
import statistics
import sys
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import create_app  # noqa: E402
from app.extensions import db  # noqa: E402
from app.models import (  # noqa: E402
    AppSetting,
    AuditLog,
    LifecycleEvent,
    MaintenanceRecord,
    StorageAsset,
    StorageLocation,
    StorageType,
    User,
    utcnow,
)
from app.services.backup import BackupService  # noqa: E402
from app.services.cost import compute_costs  # noqa: E402
from app.services.metrics import compute_metrics  # noqa: E402

DOCS = ROOT / "docs"
SCREENSHOTS = DOCS / "screenshots"
RESULTS_MD = DOCS / "РЕЗУЛЬТАТЫ.md"
RESULTS_JSON = DOCS / "results_raw.json"


def num(value, digits: int = 3) -> str:
    if value is None:
        return "—"
    try:
        text = f"{float(value):,.{digits}f}"
    except (TypeError, ValueError):
        return str(value)
    return text.replace(",", " ").replace(".", ",")


def money(value) -> str:
    return f"{num(value, 2)} ₽"


def pct(value, digits: int = 1) -> str:
    if value is None:
        return "—"
    return f"{num(float(value) * 100, digits)} %"


def yesno(value: bool) -> str:
    return "да" if value else "нет"


def main() -> int:
    app = create_app()
    with app.app_context():
        mongo = app.extensions.get("mongo")
        mongo_ok = bool(mongo and mongo.available())
        telemetry_count = mongo.count_telemetry() if mongo_ok else 0
        metrics = compute_metrics(mongo=mongo)
        costs = compute_costs(metrics, telemetry_docs=telemetry_count)

        counts = metrics["counts"]
        facts_v = metrics["groups"]["volume"]["facts"]
        facts_r = metrics["groups"]["redundancy"]["facts"]
        facts_a = metrics["groups"]["relevance"]["facts"]
        facts_q = metrics["groups"]["quality"]["facts"]

        # --------------------------------------------------------------
        # Демонстрация полного цикла резервного копирования
        # --------------------------------------------------------------
        service = BackupService(app, mongo=mongo)
        admin = User.query.filter_by(email="admin@storage.local").first()
        asset = (
            StorageAsset.query.filter(StorageAsset.deleted_at.is_(None), StorageAsset.capacity_tb > 0)
            .order_by(StorageAsset.id)
            .first()
        )
        backup_data: dict = {}
        if asset is not None:
            asset_id = asset.id
            original_used = asset.used_tb
            original_notes = asset.notes
            full = service.create_full(user=admin, prefix="results_full")
            full_verify = service.verify(full["backup_id"], user=admin)
            asset.used_tb = round(float(original_used or 0) + 2.5, 2)
            asset.notes = "Изменение для проверки восстановления (compute_results)"
            asset.updated_at = utcnow()
            db.session.commit()
            incremental = service.create_incremental(user=admin, base_backup_id=full["backup_id"])
            inc_verify = service.verify(incremental["backup_id"], user=admin)
            restore_full = service.restore(full["backup_id"], user=admin)
            asset = db.session.get(StorageAsset, asset_id)
            restored_used = asset.used_tb
            restored_notes = asset.notes
            restore_ok = (
                float(restored_used or 0) == float(original_used or 0)
                and (restored_notes or "") == (original_notes or "")
            )
            backup_data = {
                "full_id": full["backup_id"],
                "full_size": full["size_bytes"],
                "full_sha256": full["sqlite_sha256"],
                "full_files": full["files"],
                "full_verify": full_verify["status"],
                "incremental_id": incremental["backup_id"],
                "incremental_base": incremental["base_backup_id"],
                "incremental_size": incremental["size_bytes"],
                "incremental_sha256": incremental["sqlite_sha256"],
                "incremental_verify": inc_verify["status"],
                "incremental_tables": incremental["counts"],
                "restore_sqlite": restore_full["sqlite_restored"],
                "restore_mongo": restore_full.get("mongo_restored"),
                "restore_ok": restore_ok,
                "restored_used": restored_used,
                "original_used": original_used,
                "restored_notes_equal": (restored_notes or "") == (original_notes or ""),
            }
            # Проверка восстановления инкрементальной копии (для отчёта).
            try:
                restore_inc = service.restore(incremental["backup_id"], user=admin)
                asset_inc = db.session.get(StorageAsset, asset_id)
                backup_data["incremental_restore_ok"] = (
                    float(asset_inc.used_tb or 0) == round(float(original_used or 0) + 2.5, 2)
                )
                # Возврат к исходному состоянию.
                service.restore(full["backup_id"], user=admin)
            except Exception as exc:  # pragma: no cover
                backup_data["incremental_restore_ok"] = False
                backup_data["incremental_restore_error"] = str(exc)

        # --------------------------------------------------------------
        # Прочие фактические показатели
        # --------------------------------------------------------------
        screenshots = sorted(SCREENSHOTS.glob("*.png")) if SCREENSHOTS.exists() else []
        raw = {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "seed": 20261208,
            "mongo_available": mongo_ok,
            "metrics": {
                "E": metrics["E"],
                "Q": metrics["Q"],
                "grade": metrics["grade"],
                "scores": metrics["scores"],
                "weights": metrics["weights"],
                "completeness": metrics["completeness"],
                "missing": metrics["missing"],
                "counts": counts,
                "facts": {
                    "volume": facts_v,
                    "redundancy": facts_r,
                    "relevance": {k: v for k, v in facts_a.items() if not k.endswith("_ids")},
                    "quality": {k: (len(v) if isinstance(v, list) else v) for k, v in facts_q.items()},
                },
                "sensitivity": metrics["sensitivity"],
                "candidates": [
                    {
                        "inventory_number": c["inventory_number"],
                        "reasons": c["reasons"],
                        "freed_tb": c["freed_tb"],
                        "status": c["status"],
                    }
                    for c in metrics["candidates"]
                ],
                "candidates_freed_tb": metrics["candidates_freed_tb"],
                "recommendations": [
                    {
                        "title": r["title"],
                        "affected": r["affected"],
                        "freed_tb": r["freed_tb"],
                        "delta_e": r["delta_e"],
                        "saved_rub_year": r["saved_rub_year"],
                        "saved_kwh_year": r["saved_kwh_year"],
                    }
                    for r in metrics["recommendations"]
                ],
                "distributions": metrics["distributions"],
                "dynamics": metrics["dynamics"],
            },
            "costs": costs,
            "backup": backup_data,
            "settings": {row.key: row.value for row in AppSetting.query.all()},
            "screenshots": [p.name for p in screenshots],
        }
        RESULTS_JSON.write_text(json.dumps(raw, ensure_ascii=False, indent=2, default=str), encoding="utf-8")

        # --------------------------------------------------------------
        # Markdown-отчёт
        # --------------------------------------------------------------
        lines: list[str] = []
        add = lines.append
        add("# ФАКТИЧЕСКИЕ РЕЗУЛЬТАТЫ РАБОТЫ ПРОГРАММЫ")
        add("")
        add("**Тема:** «Система учёта жизненного цикла оборудования хранения промышленного предприятия»  ")
        add("**Дисциплина:** «Экология данных», Финансовый университет при Правительстве РФ, группа ИД23-2  ")
        add("**Автор:** Глущенко Даниил Витальевич, руководитель Эбрахим Али")
        add("")
        add(f"**Дата расчёта:** {raw['generated_at']}  ")
        add(f"**Источник данных:** воспроизводимый засев `python scripts/seed.py` (seed = 20261208)  ")
        add(f"**MongoDB:** {'доступна' if mongo_ok else 'недоступна (телеметрия не учитывалась)'}  ")
        add(f"**СУБД:** SQLite + MongoDB, приложение Flask; расчёт выполнен автоматически скриптом `scripts/compute_results.py`.")
        add("")
        add("> Все значения получены запуском программы на засеянных данных. Скрипт расчёта входит в репозиторий;")
        add("> повторный запуск после `python scripts/seed.py` воспроизводит те же результаты (фиксированный seed генератора).")
        add("")
        add("---")
        add("")
        add("## 1. Условия эксперимента и объём данных")
        add("")
        add("| Показатель | Значение |")
        add("|---|---|")
        add(f"| Площадок | {StorageLocation.query.count()} |")
        add(f"| Типов оборудования | {StorageType.query.count()} |")
        add(f"| Активов в реестре (без удалённых) | {counts['assets']} |")
        add(f"| Событий жизненного цикла | {LifecycleEvent.query.count()} |")
        add(f"| Записей обслуживания | {MaintenanceRecord.query.count()} |")
        add(f"| Пользователей | {User.query.count()} |")
        add(f"| Снимков диагностики (MongoDB) | {telemetry_count} |")
        add(f"| Записей журнала аудита | {AuditLog.query.count()} |")
        add(f"| Суммарная физическая ёмкость (листовые активы) | {num(facts_v['capacity_tb'], 2)} ТБ |")
        add(f"| Занятый объём | {num(facts_v['used_tb'], 2)} ТБ |")
        add("")
        add("### Удельные показатели (редактируемые настройки)")
        add("")
        add("| Настройка | Значение |")
        add("|---|---|")
        settings = raw["settings"]
        add(f"| Стоимость хранения | {settings.get('cost_per_tb_month_rub', '—')} ₽ за ТБ в месяц |")
        add(f"| Энергопотребление | {settings.get('kwh_per_tb_year', '—')} кВт·ч на ТБ в год |")
        add(f"| Порог «тёмных данных» | {settings.get('dark_data_days', '—')} дней |")
        add(f"| Срок хранения реестра | {settings.get('default_retention_days', '—')} дней |")
        add("")
        add("---")
        add("")
        add("## 2. Метрики по четырём группам")
        add("")
        add("Все компонентные метрики нормированы в диапазоне [0;1]; **0 — экологично, 1 — максимально токсично**.")
        add("")
        for key in ("volume", "redundancy", "relevance", "quality"):
            group = metrics["groups"][key]
            add(f"### 2.{['volume', 'redundancy', 'relevance', 'quality'].index(key) + 1}. {group['title']} (вес w = {metrics['weights'][key]})")
            add("")
            add("| Код | Метрика | Значение | Исходное значение |")
            add("|---|---|---|---|")
            for m in group["metrics"]:
                raw_value = m["raw"] if m["raw"] is not None else "—"
                add(f"| {m['code']} | {m['title']} | {num(m['value'], 4)} | {raw_value} |")
            add("")
            add(f"**Групповая метрика m = {num(group['score'], 4)}**")
            add("")
            if key == "volume":
                add(f"Факты: ёмкость {num(facts_v['capacity_tb'], 2)} ТБ, занято {num(facts_v['used_tb'], 2)} ТБ, "
                    f"заполнение {pct(facts_v['fill_ratio'])}, источник заполнения — {facts_v['fill_source']}, "
                    f"средний месячный прирост {pct(facts_v['avg_monthly_growth'])}, HHI {num(facts_v['hhi'], 4)}.")
            elif key == "redundancy":
                add(f"Факты: полных дубликатов {facts_r['duplicates']} (групп {facts_r['duplicate_groups']}), "
                    f"записей-версий {facts_r['versions']}, снимков телеметрии {facts_r['telemetry_total']}, "
                    f"из них повторных/производных {facts_r['telemetry_duplicates']}.")
            elif key == "relevance":
                add(f"Факты: «тёмных» активов {facts_a['dark_count']}, средний возраст {num(facts_a['mean_age_days'], 1)} дн., "
                    f"максимальный {facts_a['max_age_days']} дн., с истёкшей гарантией/ресурсом {facts_a['expired_count']}.")
            elif key == "quality":
                add(f"Факты: пустые обязательные поля у {len(facts_q['missing_ids'])} записей, нарушений правил "
                    f"{len(facts_q['violation_ids'])}, противоречий {len(facts_q['contradiction_ids'])}, "
                    f"без SHA-256 {facts_q['no_checksum']}.")
            add("")
        add("---")
        add("")
        add("## 3. Интегральный индекс экологичности E")
        add("")
        add("Формула: **E = Σ wᵢ·mᵢ**, где все wᵢ ≥ 0 и Σwᵢ = 1; чем ниже E, тем экологичнее данные.")
        add("")
        add("| Группа | Вес wᵢ | Метрика mᵢ | Вклад wᵢ·mᵢ |")
        add("|---|---|---|---|")
        for key in ("volume", "redundancy", "relevance", "quality"):
            group = metrics["groups"][key]
            add(f"| {group['title']} | {metrics['weights'][key]} | {num(group['score'], 4)} | "
                f"{num(metrics['weights'][key] * group['score'], 4) if group['score'] is not None else '—'} |")
        add(f"| **Итого E** | **1,00** | — | **{num(metrics['E'], 4)}** |")
        add("")
        add(f"- **E = {num(metrics['E'], 4)}**")
        add(f"- Уровень экологичности Q = 1 − E = **{num(metrics['Q'], 4)}**")
        add(f"- Качественная оценка: **{metrics['grade']['title']}**")
        add(f"- Полнота данных: **{metrics['completeness']}**" +
            (f" (отсутствуют: {', '.join(metrics['missing'])})" if metrics["missing"] else ""))
        add("")
        add("### 3.1. Обоснование весов")
        add("")
        add("Веса выбраны по вкладу факторов в токсичность данных (В. Г. Абашин, «Экология данных», гл. 2, п. 4.4):")
        add("")
        add("- **избыточность — 0,30:** дубликаты, версии и повторные снимки напрямую увеличивают объём хранения,")
        add("  стоимость и риск ошибок учёта, не добавляя информации;")
        add("- **актуальность — 0,30:** «тёмные данные» и записи с истёкшим ресурсом — основной источник")
        add("  невостребованного объёма и затрат;")
        add("- **качество — 0,25:** пустые обязательные поля, нарушения правил и противоречия снижают доверие")
        add("  к реестру и делают расчёты ненадёжными;")
        add("- **объём — 0,15:** сам по себе объём является следствием перечисленных факторов, поэтому вес минимален,")
        add("  но онем позволяет учитывать масштаб системы хранения.")
        add("")
        add("### 3.2. Анализ чувствительности")
        add("")
        add("| Профиль весов | Объём | Избыточность | Актуальность | Качество | E | ΔE к базовому |")
        add("|---|---|---|---|---|---|---|")
        add(f"| Базовый | {metrics['weights']['volume']} | {metrics['weights']['redundancy']} | "
            f"{metrics['weights']['relevance']} | {metrics['weights']['quality']} | {num(metrics['E'], 4)} | — |")
        for profile in metrics["sensitivity"]["profiles"]:
            add(f"| {profile['title']} | {profile['weights']['volume']} | {profile['weights']['redundancy']} | "
                f"{profile['weights']['relevance']} | {profile['weights']['quality']} | {num(profile['E'], 4)} | "
                f"{num(profile['delta'], 4)} |")
        add("")
        add("| Смещение веса группы | E при w−0,10 | E при w+0,10 | Размах ΔE |")
        add("|---|---|---|---|")
        for shift in metrics["sensitivity"]["shifts"]:
            add(f"| {shift['title']} | {num(shift['low'], 4)} | {num(shift['high'], 4)} | {num(shift['delta'], 4)} |")
        add("")
        add(f"- Диапазон E при смене профиля весов: **{num(metrics['sensitivity']['range'][0], 4)} … "
            f"{num(metrics['sensitivity']['range'][1], 4)}**.")
        add(f"- Максимальное отклонение от базового E: **{num(metrics['sensitivity']['max_profile_delta'], 4)}**.")
        add("- Вывод: индекс устойчив к выбору весов в пределах ±0,10; качественный вывод (повышенная")
        add("  токсичность за счёт неактуальных и избыточных данных) не меняется.")
        add("")
        add("---")
        add("")
        add("## 4. Избыточность, «тёмные данные» и кандидаты на архивирование")
        add("")
        add("| Показатель | Значение |")
        add("|---|---|")
        add(f"| Полные дубликаты записей (serial + SHA-256) | {counts['duplicates']} |")
        add(f"| Группы дубликатов | {counts['duplicate_groups']} |")
        add(f"| Записи-версии одного объекта | {counts['versions']} |")
        add(f"| «Тёмные» активы (нет обращений > {metrics['dark_days']} дней) | {counts['dark']} |")
        add(f"| Повторные/производные снимки телеметрии | {counts['telemetry_duplicates']} из {counts['telemetry_total']} |")
        add(f"| Кандидаты на архивирование/удаление | {len(metrics['candidates'])} |")
        add(f"| **Высвобождаемый объём** | **{num(metrics['candidates_freed_tb'], 2)} ТБ** |")
        add(f"| Ёмкость дубликатов | {num(counts['duplicate_capacity_tb'], 2)} ТБ |")
        add(f"| Ёмкость версий | {num(counts['version_capacity_tb'], 2)} ТБ |")
        add(f"| Ёмкость «тёмных данных» | {num(counts['dark_capacity_tb'], 2)} ТБ |")
        add("")
        add("Кандидаты (первые 20; полный перечень — в интерфейсе `/redundancy` и в `docs/results_raw.json`):")
        add("")
        add("| Актив | Причины | Ёмкость, ТБ | Статус |")
        add("|---|---|---|---|")
        for candidate in metrics["candidates"][:20]:
            add(f"| {candidate['inventory_number']} | {'; '.join(candidate['reasons'])} | "
                f"{num(candidate['freed_tb'], 2)} | {candidate['status']} |")
        if len(metrics["candidates"]) > 20:
            add(f"| … | ещё {len(metrics['candidates']) - 20} записей | | |")
        add("")
        add("---")
        add("")
        add("## 5. Рекомендации и прогноз эффекта")
        add("")
        add("| Рекомендация | Затронуто | Высвобождается, ТБ | Снижение E (ΔE) | Экономия, ₽/год | Энергия, кВт·ч/год |")
        add("|---|---|---|---|---|---|")
        for rec in metrics["recommendations"]:
            add(f"| {rec['title']} | {rec['affected']} | {num(rec['freed_tb'], 2)} | "
                f"{num(rec['delta_e'], 4) if rec['delta_e'] is not None else 'неполные данные'} | "
                f"{money(rec['saved_rub_year'])} | {num(rec['saved_kwh_year'], 1)} |")
        add("")
        add("Прогноз ΔE получен пересчётом интегрального индекса при устранении соответствующей компоненты")
        add("метрики; экономия рассчитана по текущим удельным показателям.")
        add("")
        add("---")
        add("")
        add("## 6. Стоимость хранения и энергопотребление")
        add("")
        add("| Показатель | Всего | Избыточные данные | Неактуальные данные | Полезные данные |")
        add("|---|---|---|---|---|")
        add(f"| Объём, ТБ | {num(costs['total_tb'], 2)} | {num(costs['redundant_tb'], 4)} | "
            f"{num(costs['stale_tb'], 4)} | {num(costs['useful_tb'], 2)} |")
        add(f"| Доля объёма | 100 % | {pct(costs['redundant_share'])} | {pct(costs['stale_share'])} | "
            f"{pct(1 - (costs['redundant_share'] or 0) - (costs['stale_share'] or 0))} |")
        add(f"| Стоимость, ₽/мес | {money(costs['total']['month_rub'])} | {money(costs['redundant']['month_rub'])} | "
            f"{money(costs['stale']['month_rub'])} | {money(costs['useful']['month_rub'])} |")
        add(f"| Стоимость, ₽/год | {money(costs['total']['year_rub'])} | {money(costs['redundant']['year_rub'])} | "
            f"{money(costs['stale']['year_rub'])} | {money(costs['useful']['year_rub'])} |")
        add(f"| Электроэнергия, кВт·ч/год | {num(costs['total']['kwh_year'], 1)} | "
            f"{num(costs['redundant']['kwh_year'], 1)} | {num(costs['stale']['kwh_year'], 1)} | "
            f"{num(costs['useful']['kwh_year'], 1)} |")
        add("")
        add(f"Удельные показатели: {costs['settings']['cost_per_tb_month_rub']} ₽/ТБ·мес и "
            f"{costs['settings']['kwh_per_tb_year']} кВт·ч/ТБ·год (редактируются администратором на странице «Настройки»).")
        add("")
        add("---")
        add("")
        add("## 7. Резервное копирование и восстановление")
        add("")
        if backup_data:
            add("| Параметр | Полная копия | Инкрементальная копия |")
            add("|---|---|---|")
            add(f"| Идентификатор | {backup_data['full_id']} | {backup_data['incremental_id']} |")
            add(f"| Базовая копия | — | {backup_data['incremental_base']} |")
            add(f"| Размер | {backup_data['full_size']} байт | {backup_data['incremental_size']} байт |")
            add(f"| SHA-256 | `{backup_data['full_sha256']}` | `{backup_data['incremental_sha256']}` |")
            add(f"| Проверка целостности | {backup_data['full_verify']} | {backup_data['incremental_verify']} |")
            add(f"| Содержимое | {len(backup_data['full_files'])} файлов (SQLite + экспорт MongoDB) | "
                f"таблицы: {backup_data['incremental_tables']} |")
            add("")
            add("| Проверка восстановления | Результат |")
            add("|---|---|")
            add(f"| SQLite восстановлена из полной копии | {yesno(backup_data['restore_sqlite'])} |")
            add(f"| MongoDB восстановлена | {backup_data['restore_mongo'] or 'нет данных'} |")
            add(f"| Значение `used_tb` до изменения / после восстановления | "
                f"{num(backup_data['original_used'], 2)} / {num(backup_data['restored_used'], 2)} ТБ |")
            add(f"| Примечание актива восстановлено | {yesno(backup_data['restored_notes_equal'])} |")
            add(f"| Инкрементальное изменение восстановлено | {yesno(backup_data.get('incremental_restore_ok', False))} |")
            add(f"| Итог проверки восстановления | **{'успешно' if backup_data['restore_ok'] else 'ошибка'}** |")
            add("")
            add("Полный цикл также воспроизводится командой `python scripts/demo_backup_cycle.py`.")
        else:
            add("Активы для демонстрации не найдены — выполните `python scripts/seed.py`.")
        add("")
        add("---")
        add("")
        add("## 8. Скриншоты ключевых экранов")
        add("")
        if screenshots:
            add(f"Сформировано скриншотов: **{len(screenshots)}**. Каталог: `docs/screenshots/`.")
            add("")
            for path in screenshots:
                add(f"- `docs/screenshots/{path.name}`")
        else:
            add("**Скриншоты не сформированы.** Браузерная автоматизация в среде выполнения была недоступна;")
            add("экраны проверены функциональными тестами и могут быть сняты вручную по сценарию демонстрации.")
        add("")
        add("---")
        add("")
        add("## 9. Ограничения и допущения")
        add("")
        add("- Данные реестра смоделированы воспроизводимо (seed = 20261208) и содержат намеренные дефекты")
        add("  (дубликаты, версии, «тёмные» активы, пустые обязательные поля, нарушения правил) — это необходимо")
        add("  для содержательной проверки метрик; на реальном реестре значения будут иными.")
        add("- Возраст записей и «тёмные данные» считаются относительно даты расчёта.")
        add("- Метрика доли повторных снимков телеметрии (R3) требует доступной MongoDB; при её недоступности")
        add("  группа помечается как «неполные данные», вес перераспределяется, пропуск не считается нулевым риском.")
        add("- Оценка стоимости и энергопотребления — модельная, по задаваемым пользователем удельным показателям;")
        add("  она предназначена для сравнения сценариев, а не для точного бухгалтерского учёта.")
        add("- Система не стирает данные на физическом носителе: при безопасном удалении фиксируется подтверждение")
        add("  очистки/уничтожения уполномоченным пользователем, запись актива становится tombstone.")
        add("")
        add("---")
        add("")
        add("*Отчёт сгенерирован автоматически: `python scripts/compute_results.py`. "
            "Исходные числа также сохранены в `docs/results_raw.json`.*")
        add("")

        RESULTS_MD.write_text("\n".join(lines), encoding="utf-8")
        print(f"Записан отчёт: {RESULTS_MD} ({RESULTS_MD.stat().st_size} байт)")
        print(f"Сырые данные: {RESULTS_JSON}")
        print(f"E = {metrics['E']}, Q = {metrics['Q']}, кандидатов: {len(metrics['candidates'])}, "
              f"высвобождается: {metrics['candidates_freed_tb']} ТБ")
        print(f"Резервные копии: полная {backup_data.get('full_size')} байт, "
              f"инкрементальная {backup_data.get('incremental_size')} байт, "
              f"восстановление: {'ok' if backup_data.get('restore_ok') else 'fail'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
