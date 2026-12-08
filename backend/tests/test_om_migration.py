"""有机质文本迁移 + 单位核对回执 + 双端领料冲突的领域与接口测试。

覆盖任务规约的全部关键不变量：

* 有明确单位才换算（1.6% -> 16 g/kg），裸数字/区间/口径不清保留原文转复核，
  绝不默认单位；已转换的 16 g/kg 恢复时不会被当成百分比；
* 迁移检查点逐行落盘，暂停/重启后幂等恢复；
* 更正形成新版本且每化验只有一个活跃结果，原值留档可回查；
* 单位核对回执绑定不可变版本；旧端可被冲突闸门拦截、可冻结完成、可交回；
* 新秤只认 g/kg，且必须等复核确认后才能签领，读数与土壤确认值一致；
* 完整 S7 时间线（暂停 S7 -> R1/O1 -> 21 g/kg 更正 -> 冲突 -> 恢复 -> 复核 -> 新秤签领）。
"""
from __future__ import annotations

import os
import sys

import pytest
from fastapi.testclient import TestClient

from app.migration import OrganicMatterMigration, build_legacy_database, parse_organic_text
from app.migration.engine import (
    CHANNEL_NEW,
    CHANNEL_OLD,
    MigrationError,
    ORDER_CONFIRMED,
    ORDER_FROZEN_DONE,
    ORDER_RETURNED,
    ORDER_SIGNED,
    REVIEW_CONFIRMED,
)


# ============================================================
# 1. 纯解析/换算
# ============================================================

class TestUnitParsing:
    def test_percent_converts_to_gkg(self):
        p = parse_organic_text("1.6%")
        assert p.status == "converted"
        assert p.value == 1.6 and p.unit == "%"
        assert p.canonical_gkg == 16.0  # 1% = 10 g/kg

    @pytest.mark.parametrize("text,expected", [
        ("4.8%", 48.0), ("1.2%", 12.0), ("0.8%", 8.0), ("3.5%", 35.0),
        ("16 g/kg", 16.0), ("21 g/kg", 21.0), ("20g/kg", 20.0),
        ("16 克/千克", 16.0), ("2.1 ％", 21.0), ("1.6％", 16.0),
        ("125 mg/kg", 0.125),
    ])
    def test_determinable_units_convert(self, text, expected):
        p = parse_organic_text(text)
        assert p.status == "converted", p
        assert p.canonical_gkg == pytest.approx(expected), p

    def test_converted_16_gkg_must_not_become_16_percent(self):
        """恢复陷阱：已转换产物 16 g/kg 必须按 g/kg 识别，放大成 160 g/kg 即失败。"""
        p = parse_organic_text("16 g/kg")
        assert p.unit == "g/kg"
        assert p.canonical_gkg == 16.0
        assert p.canonical_gkg != 160.0

    def test_bare_number_goes_review_without_default_unit(self):
        p = parse_organic_text("1.5")
        assert p.status == "review"
        assert p.reason == "missing_unit"
        assert p.unit is None and p.canonical_gkg is None
        assert p.value == 1.5  # 裸数值仍保留给复核员

    def test_empty_and_garbage_go_review(self):
        assert parse_organic_text("").reason == "empty_text"
        p = parse_organic_text("偏低")
        assert p.status == "review" and p.reason == "unparseable_text"
        assert p.raw == "偏低"  # 原文保留

    def test_range_goes_review(self):
        p = parse_organic_text("1.0-1.4%")
        assert p.status == "review"
        assert p.reason == "range_or_caliber_unclear"
        assert p.canonical_gkg is None

    def test_caliber_conflict_goes_review_even_with_percent(self):
        p = parse_organic_text("1.2%（湿基，口径不一致）")
        assert p.status == "review"
        assert p.reason == "caliber_unclear"
        assert p.canonical_gkg is None

    def test_fullwidth_digits_and_percent(self):
        p = parse_organic_text("１．６％")
        assert p.status == "converted"
        assert p.unit == "%" and p.canonical_gkg == 16.0

    def test_unit_hint_used_only_when_text_has_no_unit(self):
        # 原文有单位时以原文为准（即使提示列不同）
        p = parse_organic_text("1.6%", unit_hint="g/kg")
        assert p.unit == "%" and p.canonical_gkg == 16.0
        # 原文裸数字 + 旧库结构化单位列明确给出单位 -> 可换算并标注来源
        p2 = parse_organic_text("1.5", unit_hint="g/kg")
        assert p2.status == "converted" and p2.unit == "g/kg"
        assert p2.unit_source == "unit_hint" and p2.canonical_gkg == 1.5


# ============================================================
# 2. 迁移检查点、暂停与恢复
# ============================================================

@pytest.fixture
def engine(tmp_path):
    legacy = build_legacy_database(tmp_path / "legacy.sqlite3")
    return OrganicMatterMigration(tmp_path / "om-state.sqlite3", legacy_db=legacy)


class TestMigrationCheckpoint:
    def test_pause_at_s7_persists_converted_checkpoint(self, engine):
        report = engine.run_migration(pause_after="S7")
        assert report["status"] == "已暂停" and report["paused_at"] == "S7"
        rows = {r["assay_no"]: r for r in engine.list_rows()}
        assert rows["S7"]["checkpoint_state"] == "converted"
        assert (rows["S7"]["converted_value"], rows["S7"]["converted_unit"],
                rows["S7"]["canonical_gkg"]) == (1.6, "%", 16.0)
        assert rows["S8"]["checkpoint_state"] is None
        trace = engine.trace("S7")
        assert len(trace["versions"]) == 1
        v1 = trace["versions"][0]
        assert v1["raw"] == "1.6%" and v1["active"] == 1 and v1["review_state"] == "auto"

    def test_review_rows_keep_raw_and_enter_queue(self, engine):
        engine.run_migration(pause_after="S7")  # S5 在 S7 之前
        queue = {r["assay_no"]: r for r in engine.list_reviews()}
        assert set(["S5"]) <= set(queue)
        s5 = queue["S5"]
        assert s5["raw"] == "1.5" and s5["status"] == "open"
        # S8/S9 在暂停点之后，恢复后才入队
        engine.resume()
        queue_all = {r["assay_no"]: r for r in engine.list_reviews("open")}
        assert {"S5", "S8", "S9"} <= set(queue_all)
        assert queue_all["S8"]["reason"] == "caliber_unclear"
        assert queue_all["S9"]["reason"] == "range_or_caliber_unclear"

    def test_resume_is_idempotent_and_never_reparses_converted(self, engine):
        engine.run_migration(pause_after="S7")
        # 模拟“恢复时把已转换的 16 g/kg 当文本”的朴素重解析：解析器本身不会默认单位
        cp_s7 = next(r for r in engine.list_rows() if r["assay_no"] == "S7")
        naive = parse_organic_text(f"{cp_s7['canonical_gkg']:g} g/kg")
        assert naive.canonical_gkg == 16.0 and naive.unit == "g/kg"

        report = engine.resume()
        assert report["status"] == "已完成"
        assert report["skipped_checkpoint"] >= 7  # S1..S7 全部跳过
        trace = engine.trace("S7")
        assert [v["version_id"] for v in trace["versions"]] == ["M-S7-v1"]
        # 检查点产物未被改写
        cp_after = next(r for r in engine.list_rows() if r["assay_no"] == "S7")
        assert cp_after["measurement_id"] == "M-S7-v1"
        assert cp_after["canonical_gkg"] == 16.0
        # 暂停点后的 S10 是 20 g/kg，不能被当成 20%
        s10 = engine.active_measurement("S10")
        assert s10["unit"] == "g/kg" and s10["canonical_gkg"] == 20.0

    def test_restart_new_engine_instance_recovers_from_disk(self, tmp_path):
        legacy = build_legacy_database(tmp_path / "legacy.sqlite3")
        state = tmp_path / "om-state.sqlite3"
        e1 = OrganicMatterMigration(state, legacy_db=legacy)
        e1.run_migration(pause_after="S7")
        # 模拟进程中断后重启：全新引擎实例打开同一状态库
        e2 = OrganicMatterMigration(state, legacy_db=legacy)
        summary = e2.migration_summary()
        assert summary["latest_run"]["status"] == "已暂停"
        report = e2.resume()
        assert report["status"] == "已完成"
        assert e2.migration_summary()["checkpoint_states"].get("converted", 0) >= 7

    def test_repeated_run_after_completion_is_noop_verification(self, engine):
        engine.run_migration()
        again = engine.run_migration(sync_source=False)
        assert again["status"] == "已完成"
        assert again["processed_now"] == 0
        assert again["skipped_checkpoint"] == 10


# ============================================================
# 3. 更正、版本唯一活跃与复核
# ============================================================

@pytest.fixture
def s7_paused(engine):
    """迁移暂停在 S7，返回引擎。"""
    engine.run_migration(pause_after="S7")
    return engine


class TestCorrectionVersioning:
    def test_correction_atomically_switches_single_active(self, s7_paused):
        engine = s7_paused
        out = engine.submit_correction("S7", raw="21 g/kg", inspector="周化验")
        assert out["measurement"]["version_id"] == "M-S7-v2"
        trace = engine.trace("S7")
        active = [v for v in trace["versions"] if v["active"] == 1]
        assert len(active) == 1 and active[0]["canonical_gkg"] == 21.0
        v1 = next(v for v in trace["versions"] if v["version_no"] == 1)
        assert v1["active"] == 0 and v1["raw"] == "1.6%" and v1["canonical_gkg"] == 16.0
        # 更正产生待复核项
        assert any(r["assay_no"] == "S7" and r["kind"] == "correction"
                   and r["status"] == "open" for r in engine.list_reviews())

    def test_correction_without_unit_rejected(self, s7_paused):
        with pytest.raises(MigrationError) as ei:
            s7_paused.submit_correction("S7", raw="21")
        assert ei.value.code == "CORRECTION_UNIT_REQUIRED"
        # 没有产生新版本
        assert len(s7_paused.trace("S7")["versions"]) == 1

    def test_correction_unknown_assay_404(self, engine):
        with pytest.raises(MigrationError) as ei:
            engine.submit_correction("NOPE", raw="1 g/kg")
        assert ei.value.code == "ASSAY_NOT_FOUND"

    def test_confirm_correction_after_resume_makes_21_effective(self, s7_paused):
        engine = s7_paused
        engine.submit_correction("S7", raw="21 g/kg")
        engine.resume()
        result = engine.review_assay("S7", "confirm_correction", reviewer="王复核")
        eff = result["effective"]
        assert eff["version_id"] == "M-S7-v2"
        assert eff["review_state"] == REVIEW_CONFIRMED
        assert eff["unit"] == "g/kg" and eff["canonical_gkg"] == 21.0
        assert "1.6%" in result["review"]["finding"] and "21 g/kg" in result["review"]["finding"]

    def test_revert_original_restores_16_gkg_as_confirmed(self, s7_paused):
        engine = s7_paused
        engine.submit_correction("S7", raw="21 g/kg")
        result = engine.review_assay("S7", "revert_original", reviewer="王复核")
        eff = result["effective"]
        assert eff["version_id"] == "M-S7-v1"
        assert eff["review_state"] == REVIEW_CONFIRMED
        assert eff["canonical_gkg"] == 16.0
        v2 = engine.get_measurement("M-S7-v2")
        assert v2["active"] == 0 and v2["review_state"] == "superseded"

    def test_resolve_missing_unit_review_with_explicit_unit(self, engine):
        engine.run_migration()  # 全部迁移，S5 入复核
        review = next(r for r in engine.list_reviews() if r["assay_no"] == "S5")
        out = engine.resolve_review(review["review_id"], "confirm_value",
                                    reviewer="李复核", value=1.5, unit="%")
        eff = out["effective"]
        assert eff["origin"] == "review_resolution"
        assert eff["review_state"] == REVIEW_CONFIRMED
        assert eff["raw"] == "1.5 %" and eff["canonical_gkg"] == 15.0
        # 原复核记录的原文仍保留
        trace = engine.trace("S5")
        assert trace["source"]["organic_text"] == "1.5"


# ============================================================
# 4. 单位核对回执与双端领料冲突
# ============================================================

@pytest.fixture
def conflicted_old_order(s7_paused):
    """暂停点状态下：R1 绑 v1 -> 旧端确认 O1 -> 21 g/kg 更正。返回 (engine, r1, o1)。"""
    engine = s7_paused
    r1 = engine.issue_receipt(tree_code="TREE-0001", assay_no="S7", plan_ref="FERT-0003")
    o1 = engine.create_pickup_order(
        channel=CHANNEL_OLD, tree_code="TREE-0001", assay_no="S7",
        order_no="PK-OLD-S7-01", terminal_id="OLD-TERM-01",
        receipt_no=r1["receipt_no"], material_qty=50)
    engine.submit_correction("S7", raw="21 g/kg")
    return engine, r1, o1


class TestReceiptAndOldTerminal:
    def test_receipt_is_immutable_binding_to_pinned_version(self, conflicted_old_order):
        engine, r1, o1 = conflicted_old_order
        fetched = engine.get_receipt(r1["receipt_no"])
        assert fetched["version_id"] == "M-S7-v1"
        assert fetched["basis_raw"] == "1.6%" and fetched["canonical_gkg"] == 16.0
        # 更正后回执内容不变（历史凭证）
        assert engine.get_receipt(r1["receipt_no"])["fingerprint"] == r1["fingerprint"]
        assert o1["pinned_version_id"] == "M-S7-v1"

    def test_plain_old_completion_blocked_by_version_conflict(self, conflicted_old_order):
        engine, _r1, o1 = conflicted_old_order
        check = engine.check_order(o1["order_no"])
        assert check["conflict"] is True and check["conflict_code"] == "VERSION_CONFLICT"
        result = engine.complete_order(o1["order_no"])
        assert result["ok"] is False and result["code"] == "VERSION_CONFLICT"
        assert engine.get_order(o1["order_no"])["status"] == ORDER_CONFIRMED

    def test_old_terminal_can_return_conflicted_order(self, conflicted_old_order):
        engine, _r1, o1 = conflicted_old_order
        result = engine.return_order(o1["order_no"], operator="旧端")
        assert result["ok"] is True
        assert engine.get_order(o1["order_no"])["status"] == ORDER_RETURNED
        # 交回后不能再完成
        with pytest.raises(MigrationError) as ei:
            engine.complete_order(o1["order_no"], acknowledge_conflict=True)
        assert ei.value.code == "ORDER_NOT_CONFIRMABLE"
        # 冲突日志有交回记录
        assert any(e["event"] == "returned_by_old_terminal"
                   for e in engine.trace("S7")["conflict_log"])

    def test_old_terminal_can_complete_frozen_order_with_conflict_ack(self, conflicted_old_order):
        engine, _r1, o1 = conflicted_old_order
        result = engine.complete_order(o1["order_no"], acknowledge_conflict=True,
                                       operator="秦施肥")
        assert result["ok"] is True and result["conflict"] is True
        done = engine.get_order(o1["order_no"])
        assert done["status"] == ORDER_FROZEN_DONE
        assert done["conflict_acknowledged"] == 1
        assert done["pinned_version_id"] == "M-S7-v1"  # 仍按原回执依据交割
        # 活跃结果没有被旧单复活
        assert engine.active_measurement("S7")["version_id"] == "M-S7-v2"

    def test_normal_completion_when_basis_matches(self, s7_paused):
        engine = s7_paused
        r = engine.issue_receipt(tree_code="TREE-0001", assay_no="S7")
        o = engine.create_pickup_order(
            channel=CHANNEL_OLD, tree_code="TREE-0001", assay_no="S7",
            order_no="PK-OLD-OK", receipt_no=r["receipt_no"])
        result = engine.complete_order(o["order_no"])
        assert result["ok"] is True and result["conflict"] is False
        assert engine.get_order(o["order_no"])["status"] == "已完成"


class TestNewScale:
    def test_new_scale_rejects_percent_unit(self, s7_paused):
        engine = s7_paused
        with pytest.raises(MigrationError) as ei:
            engine.create_pickup_order(
                channel=CHANNEL_NEW, tree_code="TREE-0001", assay_no="S7",
                basis_raw="1.6%")
        assert ei.value.code == "NEW_SCALE_UNIT_ONLY_GKG"

    def test_new_scale_basis_must_match_active_result(self, s7_paused):
        engine = s7_paused  # 活跃 v1 = 16 g/kg
        with pytest.raises(MigrationError) as ei:
            engine.create_pickup_order(
                channel=CHANNEL_NEW, tree_code="TREE-0001", assay_no="S7",
                basis_value=21, basis_unit="g/kg")
        assert ei.value.code == "BASIS_MISMATCH"

    def test_sign_blocked_until_review_confirmed(self, s7_paused):
        engine = s7_paused
        engine.submit_correction("S7", raw="21 g/kg")  # v2 pending
        o = engine.create_pickup_order(
            channel=CHANNEL_NEW, tree_code="TREE-0001", assay_no="S7",
            order_no="PK-NEW-S7", basis_value=21, basis_unit="g/kg")
        blocked = engine.sign_new_scale(o["order_no"], reading_value=21)
        assert blocked["ok"] is False
        assert blocked["code"] == "ACTIVE_RESULT_NOT_CONFIRMED"
        assert engine.get_order(o["order_no"])["status"] == ORDER_CONFIRMED

    def test_sign_rejects_reading_mismatch_and_percent_reading(self, s7_paused):
        engine = s7_paused
        engine.submit_correction("S7", raw="21 g/kg")
        engine.review_assay("S7", "confirm_correction")
        o = engine.create_pickup_order(
            channel=CHANNEL_NEW, tree_code="TREE-0001", assay_no="S7",
            order_no="PK-NEW-S7-2", basis_value=21, basis_unit="g/kg")
        bad_reading = engine.sign_new_scale(o["order_no"], reading_value=20)
        assert bad_reading["ok"] is False
        assert bad_reading["code"] == "SCALE_VS_SOIL_MISMATCH"
        bad_unit = engine.sign_new_scale(o["order_no"], reading_value=2.1, reading_unit="%")
        assert bad_unit["ok"] is False
        assert bad_unit["code"] == "NEW_SCALE_UNIT_ONLY_GKG"
        # 正确读数签领成功
        ok = engine.sign_new_scale(o["order_no"], reading_value=21, scale_id="SCALE-1")
        assert ok["ok"] is True
        assert engine.get_order(o["order_no"])["status"] == ORDER_SIGNED
        assert ok["match"]["soil_confirmed_gkg"] == 21.0


# ============================================================
# 5. 完整 S7 叙事（与 scripts/run_s7_scenario.py 同构的 pytest 版本）
# ============================================================

class TestFullS7Narrative:
    def test_entire_timeline(self, tmp_path):
        legacy = build_legacy_database(tmp_path / "legacy.sqlite3")
        engine = OrganicMatterMigration(tmp_path / "state.sqlite3", legacy_db=legacy)

        # 暂停在 S7
        assert engine.run_migration(pause_after="S7")["status"] == "已暂停"
        # 旧端 R1 + O1
        r1 = engine.issue_receipt(tree_code="TREE-0001", assay_no="S7", plan_ref="FERT-0003")
        o1 = engine.create_pickup_order(
            channel=CHANNEL_OLD, tree_code="TREE-0001", assay_no="S7",
            order_no="PK-OLD-S7-01", receipt_no=r1["receipt_no"])
        # 更正 21 g/kg
        engine.submit_correction("S7", raw="21 g/kg", inspector="化验员")
        # 新秤开单但复核前不能签
        o2 = engine.create_pickup_order(
            channel=CHANNEL_NEW, tree_code="TREE-0001", assay_no="S7",
            order_no="PK-NEW-S7-01", basis_value=21, basis_unit="g/kg")
        assert engine.sign_new_scale(o2["order_no"], reading_value=21)["code"] == "ACTIVE_RESULT_NOT_CONFIRMED"
        # 旧端冲突闸门 + 冻结完成
        assert engine.complete_order(o1["order_no"])["code"] == "VERSION_CONFLICT"
        assert engine.complete_order(o1["order_no"], acknowledge_conflict=True)["ok"] is True
        # 恢复 + 复核
        assert engine.resume()["status"] == "已完成"
        reviewed = engine.review_assay("S7", "confirm_correction", reviewer="王复核")
        assert reviewed["effective"]["canonical_gkg"] == 21.0
        # 新秤签领
        signed = engine.sign_new_scale(o2["order_no"], reading_value=21)
        assert signed["ok"] is True
        # 最终状态断言
        trace = engine.trace("S7")
        assert trace["effective"]["unit"] == "g/kg"
        assert trace["effective"]["value"] == 21
        assert [v["version_id"] for v in trace["versions"]] == ["M-S7-v1", "M-S7-v2"]
        assert engine.get_order(o1["order_no"])["status"] == ORDER_FROZEN_DONE
        assert engine.get_order(o2["order_no"])["status"] == ORDER_SIGNED
        # 复核队列仍有 S5/S8/S9
        assert {"S5", "S8", "S9"} <= {r["assay_no"] for r in engine.list_reviews("open")}


# ============================================================
# 6. HTTP 接口
# ============================================================

@pytest.fixture
def api_client(tmp_path, monkeypatch):
    legacy = build_legacy_database(tmp_path / "legacy.sqlite3")
    monkeypatch.setenv("OM_LEGACY_DB", str(legacy))
    monkeypatch.setenv("OM_STATE_DB", str(tmp_path / "om-state.sqlite3"))
    # 重置可能已导入的引擎单例与 app 模块，使路由按环境变量重建
    import app.services.om_migration as om_svc
    om_svc.configure_engine(None)
    for mod in list(sys.modules):
        if mod.startswith("app"):
            del sys.modules[mod]
    from app.main import app
    with TestClient(app) as client:
        yield client


class TestOmMigrationAPI:
    def test_health_and_original_modules_unaffected(self, api_client):
        resp = api_client.get("/api/health")
        assert resp.status_code == 200
        assert resp.json()["modules"] == 20  # 原 20 个模块不受影响

    def test_full_flow_over_http_with_alias(self, api_client):
        # 启动并暂停在 S7（主路径）
        r = api_client.post("/api/om-migration/start", json={"pause_after": "S7"})
        assert r.status_code == 200 and r.json()["ok"] is True
        assert r.json()["status"] == "已暂停"
        # 别名路径状态查询
        assert api_client.get("/api/migration/state").json()["latest_run"]["status"] == "已暂停"
        # 旧端回执 + 开单
        r = api_client.post("/api/om-migration/receipts",
                            json={"tree_code": "TREE-0001", "assay_no": "S7",
                                  "plan_ref": "FERT-0003"})
        r1 = r.json()["receipt"]
        r = api_client.post("/api/om-migration/pickup-orders",
                             json={"channel": "old_terminal", "tree_code": "TREE-0001",
                                   "assay_no": "S7", "order_no": "PK-API-OLD",
                                   "receipt_no": r1["receipt_no"]})
        assert r.json()["ok"] is True
        # 更正
        r = api_client.post("/api/om-migration/corrections",
                             json={"assay_no": "S7", "raw": "21 g/kg"})
        assert r.json()["ok"] is True
        # 冲突检查
        r = api_client.post("/api/om-migration/pickup-orders/PK-API-OLD/check")
        body = r.json()
        assert body["conflict"] is True and body["conflict_code"] == "VERSION_CONFLICT"
        # 普通完成 -> 200 + ok=False（工作台约定）
        r = api_client.post("/api/om-migration/pickup-orders/PK-API-OLD/complete", json={})
        assert r.status_code == 200 and r.json()["ok"] is False
        assert r.json()["code"] == "VERSION_CONFLICT"
        # 新秤开单 + 复核前签领被拒
        r = api_client.post("/api/om-migration/pickup-orders",
                            json={"channel": "new_scale", "tree_code": "TREE-0001",
                                  "assay_no": "S7", "order_no": "PK-API-NEW",
                                  "basis_value": 21, "basis_unit": "g/kg"})
        assert r.json()["ok"] is True
        r = api_client.post("/api/om-migration/new-scale/sign",
                            json={"order_no": "PK-API-NEW", "reading_value": 21})
        assert r.json()["ok"] is False
        assert r.json()["code"] == "ACTIVE_RESULT_NOT_CONFIRMED"
        # 恢复 + 复核
        assert api_client.post("/api/om-migration/resume").json()["status"] == "已完成"
        r = api_client.post("/api/om-migration/assay/S7/review",
                            json={"decision": "confirm_correction", "reviewer": "HTTP复核"})
        assert r.json()["ok"] is True
        # 新秤签领成功
        r = api_client.post("/api/om-migration/new-scale/sign",
                            json={"order_no": "PK-API-NEW", "reading_value": 21})
        assert r.json()["ok"] is True
        # 旧端冻结完成
        r = api_client.post("/api/om-migration/pickup-orders/PK-API-OLD/complete",
                            json={"acknowledge_conflict": True})
        assert r.json()["ok"] is True
        assert r.json()["order"]["status"] == ORDER_FROZEN_DONE
        # 全链路追踪：旧原文 S7 仍为 1.6%，生效值为更正 21 g/kg
        trace = api_client.get("/api/om-migration/assay/S7").json()
        assert trace["source"]["organic_text"] == "1.6%"
        assert trace["effective"]["canonical_gkg"] == 21.0

    def test_return_endpoint_over_http(self, api_client):
        api_client.post("/api/om-migration/start", json={"pause_after": "S7"})
        r1 = api_client.post("/api/om-migration/receipts",
                             json={"tree_code": "TREE-0001", "assay_no": "S7"}).json()["receipt"]
        api_client.post("/api/om-migration/pickup-orders",
                        json={"channel": "old_terminal", "tree_code": "TREE-0001",
                              "assay_no": "S7", "order_no": "PK-API-RET",
                              "receipt_no": r1["receipt_no"]})
        api_client.post("/api/om-migration/corrections",
                        json={"assay_no": "S7", "raw": "21 g/kg"})
        r = api_client.post("/api/om-migration/pickup-orders/PK-API-RET/return", json={})
        assert r.json()["ok"] is True
        assert r.json()["order"]["status"] == ORDER_RETURNED

    def test_unknown_order_returns_404(self, api_client):
        r = api_client.post("/api/om-migration/pickup-orders/NOPE/check")
        assert r.status_code == 404
        assert r.json()["detail"]["code"] == "ORDER_NOT_FOUND"

    def test_review_queue_and_rows_endpoints(self, api_client):
        api_client.post("/api/om-migration/start", json={"pause_after": "S7"})
        rows = api_client.get("/api/om-migration/rows").json()
        assert rows["total"] == 10
        # S5 已在暂停前入复核
        reviews = api_client.get("/api/om-migration/reviews").json()
        assert any(item["assay_no"] == "S5" for item in reviews["items"])
