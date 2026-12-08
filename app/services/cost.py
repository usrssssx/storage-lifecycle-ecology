"""Экономика хранения: стоимость и энергопотребление с выделением избыточных данных."""
from __future__ import annotations

from ..models import AppSetting

# Значения по умолчанию (редактируются администратором, см. /settings).
DEFAULT_COST_PER_TB_MONTH_RUB = 120.0
DEFAULT_KWH_PER_TB_YEAR = 20.0
DEFAULT_TELEMETRY_DOC_BYTES = 900


def compute_costs(metrics: dict, telemetry_docs: int = 0) -> dict:
    """Считает стоимость и энергопотребление по текущим метрикам и настройкам.

    metrics — результат services.metrics.compute_metrics();
    telemetry_docs — число снимков телеметрии (для оценки объёма документов).
    """
    cost_per_tb = AppSetting.get_float("cost_per_tb_month_rub", DEFAULT_COST_PER_TB_MONTH_RUB)
    kwh_per_tb = AppSetting.get_float("kwh_per_tb_year", DEFAULT_KWH_PER_TB_YEAR)
    doc_bytes = AppSetting.get_float("telemetry_doc_bytes", DEFAULT_TELEMETRY_DOC_BYTES)

    total_tb = float(metrics.get("groups", {}).get("volume", {}).get("facts", {}).get("capacity_tb") or 0.0)
    duplicate_tb = float(metrics.get("counts", {}).get("duplicate_capacity_tb") or 0.0)
    version_tb = float(metrics.get("counts", {}).get("version_capacity_tb") or 0.0)
    dark_tb = float(metrics.get("counts", {}).get("dark_capacity_tb") or 0.0)
    telemetry_dups = int(metrics.get("counts", {}).get("telemetry_duplicates") or 0)
    telemetry_tb = telemetry_dups * doc_bytes / (1024 ** 4)

    redundant_tb = round(duplicate_tb + version_tb + telemetry_tb, 6)
    # Пересечение «тёмных» и избыточных данных не должно удваивать стоимость:
    # вычитается только ёмкость активов, одновременно попавших в обе категории.
    dark_overlap_tb = float(metrics.get("counts", {}).get("dark_overlap_capacity_tb") or 0.0)
    stale_tb = round(max(0.0, dark_tb - dark_overlap_tb), 6)

    def money(tb: float) -> dict:
        return {
            "month_rub": round(tb * cost_per_tb, 2),
            "year_rub": round(tb * cost_per_tb * 12, 2),
            "kwh_year": round(tb * kwh_per_tb, 2),
        }

    total = money(total_tb)
    redundant = money(redundant_tb)
    stale = money(stale_tb)
    useful = money(max(0.0, total_tb - redundant_tb - stale_tb))

    return {
        "settings": {
            "cost_per_tb_month_rub": cost_per_tb,
            "kwh_per_tb_year": kwh_per_tb,
            "telemetry_doc_bytes": doc_bytes,
        },
        "total_tb": round(total_tb, 2),
        "redundant_tb": round(redundant_tb, 6),
        "stale_tb": round(stale_tb, 6),
        "useful_tb": round(max(0.0, total_tb - redundant_tb - stale_tb), 2),
        "total": total,
        "redundant": redundant,
        "stale": stale,
        "useful": useful,
        "redundant_share": round(redundant_tb / total_tb, 4) if total_tb else None,
        "stale_share": round(stale_tb / total_tb, 4) if total_tb else None,
        "telemetry_docs": telemetry_docs,
        "telemetry_tb": round(telemetry_tb, 8),
    }
