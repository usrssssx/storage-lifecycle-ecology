"""Тесты профильной задачи: метрики, индекс E, чувствительность, кандидаты, стоимость."""
from __future__ import annotations

import pytest

from app.extensions import db
from app.models import AppSetting, StorageAsset
from app.services.cost import compute_costs
from app.services.metrics import compute_metrics

GROUP_KEYS = {"volume", "redundancy", "relevance", "quality"}


def test_metrics_structure_and_ranges(app):
    with app.app_context():
        metrics = compute_metrics(mongo=None)
        assert set(metrics["scores"]) == GROUP_KEYS
        assert 0 <= metrics["E"] <= 1
        assert 0 <= metrics["Q"] <= 1
        assert abs(metrics["E"] + metrics["Q"] - 1) < 1e-6
        assert abs(sum(metrics["weights"].values()) - 1) < 1e-9
        for key in GROUP_KEYS:
            group = metrics["groups"][key]
            assert group["metrics"], key
            for metric in group["metrics"]:
                if metric["value"] is not None:
                    assert 0 <= metric["value"] <= 1, metric
            if group["score"] is not None:
                assert 0 <= group["score"] <= 1


def test_seeded_data_contains_all_defect_groups(app):
    with app.app_context():
        metrics = compute_metrics(mongo=None)
        counts = metrics["counts"]
        # Данные засеяны так, чтобы каждая группа метрик была содержательной.
        assert counts["duplicates"] >= 5
        assert counts["versions"] >= 5
        assert counts["dark"] >= 15
        assert counts["missing_required"] >= 3
        assert counts["violations"] >= 3
        assert counts["contradictions"] >= 2
        assert counts["expired"] >= 10


def test_missing_telemetry_is_incomplete_not_zero(app):
    with app.app_context():
        metrics = compute_metrics(mongo=None)
        # R3 (доля производных снимков) недоступна без MongoDB.
        assert metrics["groups"]["redundancy"]["metrics"][2]["value"] is None
        assert "redundancy.R3" in metrics["missing"]
        assert metrics["completeness"] == "partial"
        # Пропуск не превращается в ноль: группа считается по доступным метрикам.
        assert metrics["groups"]["redundancy"]["score"] is not None


def test_sensitivity_and_weights(app):
    with app.app_context():
        metrics = compute_metrics(mongo=None)
        sensitivity = metrics["sensitivity"]
        assert len(sensitivity["profiles"]) == 5
        assert {p["key"] for p in sensitivity["profiles"]} >= {"equal", "redundancy_heavy", "relevance_heavy"}
        for profile in sensitivity["profiles"]:
            assert abs(sum(profile["weights"].values()) - 1) < 1e-9
            if profile["E"] is not None:
                assert 0 <= profile["E"] <= 1
        assert len(sensitivity["shifts"]) == 4
        assert sensitivity["range"][0] <= metrics["E"] <= sensitivity["range"][1]


def test_candidates_and_freed_volume(app):
    with app.app_context():
        metrics = compute_metrics(mongo=None)
        candidates = metrics["candidates"]
        assert candidates
        capacity = metrics["groups"]["volume"]["facts"]["capacity_tb"]
        assert 0 < metrics["candidates_freed_tb"] <= capacity + 1e-6
        for candidate in candidates:
            assert candidate["reasons"]
            assert candidate["freed_tb"] >= 0


def test_recommendations_forecast(app):
    with app.app_context():
        metrics = compute_metrics(mongo=None)
        recommendations = metrics["recommendations"]
        assert len(recommendations) >= 3
        for rec in recommendations:
            assert rec["title"]
            assert rec["affected"] >= 0
            if rec["delta_e"] is not None:
                assert 0 <= rec["delta_e"] <= 1
                assert rec["saved_rub_year"] >= 0
                assert rec["saved_kwh_year"] >= 0


def test_cost_calculation_uses_settings(app):
    with app.app_context():
        AppSetting.set("cost_per_tb_month_rub", "100")
        AppSetting.set("kwh_per_tb_year", "25")
        db.session.commit()
        metrics = compute_metrics(mongo=None)
        costs = compute_costs(metrics, telemetry_docs=0)
        assert costs["total_tb"] > 0
        assert costs["total"]["month_rub"] == pytest.approx(costs["total_tb"] * 100, rel=1e-6)
        assert costs["total"]["kwh_year"] == pytest.approx(costs["total_tb"] * 25, rel=1e-6)
        assert 0 <= costs["redundant_share"] <= 1
        assert 0 <= costs["stale_share"] <= 1
        assert costs["redundant"]["year_rub"] >= 0
        # Возврат исходных настроек.
        AppSetting.set("cost_per_tb_month_rub", "120")
        AppSetting.set("kwh_per_tb_year", "20")
        db.session.commit()


def test_asset_checksum_present(app):
    with app.app_context():
        assets = StorageAsset.query.filter(StorageAsset.deleted_at.is_(None)).all()
        with_checksum = [a for a in assets if a.checksum_sha256]
        assert len(with_checksum) >= len(assets) - 10
        for asset in with_checksum[:5]:
            assert len(asset.checksum_sha256) == 64
