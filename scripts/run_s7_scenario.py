#!/usr/bin/env python3
"""S7 版本冲突场景的端到端核验脚本（可重复运行）。

完整重演任务规约的时间线，并对每个关键裁决做断言：

  1. 旧库 S7（TREE-0001）原文 1.6%；迁移在 S7 处暂停，已转换为 16 g/kg 并落检查点；
  2. 旧端凭单位核对回执 R1 确认原单位领料单 O1（未出库）；
  3. 提交 21 g/kg 更正 -> S7 唯一活跃版本切换为 v2，v1 留档；
  4. 打开新秤：新单位申报 21 g/kg 与活跃值一致，但复核前签领被拒；
  5. 旧端普通完成遇 VERSION_CONFLICT 被拦；显式确认冲突后按冻结回执完成交割；
  6. 迁移恢复：S7 命中检查点跳过，16 g/kg 不会被当成百分比；
  7. 复核 S7：原 1.6%（=16 g/kg）与更正 21 g/kg 比对，确认 21 g/kg 实际生效；
  8. 新秤凭新回执 R2 以 21 g/kg 签领成功，数值与土壤检测确认结果一致。

用法：
    python3 scripts/run_s7_scenario.py
"""
from __future__ import annotations

import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(BACKEND))

from app.migration import (  # noqa: E402
    OrganicMatterMigration,
    build_legacy_database,
    parse_organic_text,
)
from app.migration.engine import (  # noqa: E402
    CHANNEL_NEW,
    ORDER_CONFIRMED,
    ORDER_FROZEN_DONE,
    ORDER_SIGNED,
    REVIEW_CONFIRMED,
)

DATA_DIR = BACKEND / "data"
LEGACY_DB = DATA_DIR / "legacy_soil.sqlite3"
STATE_DB = DATA_DIR / "scenario" / "om_state.sqlite3"


class CheckBook:
    def __init__(self) -> None:
        self.passed = 0
        self.failed = 0
        self.lines: list[str] = []

    def check(self, label: str, condition: bool, detail: str = "") -> None:
        mark = "PASS" if condition else "FAIL"
        if condition:
            self.passed += 1
        else:
            self.failed += 1
        line = f"[{mark}] {label}" + (f" —— {detail}" if detail else "")
        self.lines.append(line)
        print(line)

    def section(self, title: str) -> None:
        print(f"\n===== {title} =====")


def main() -> int:
    book = CheckBook()

    # ---- 0. 准备可复现的旧库与干净状态库 -----------------------------------
    STATE_DB.parent.mkdir(parents=True, exist_ok=True)
    if STATE_DB.exists():
        STATE_DB.unlink()
    build_legacy_database(LEGACY_DB)
    book.check("旧库已重建，S7 原文为 1.6%",
               __import__("sqlite3").connect(LEGACY_DB).execute(
                   "SELECT organic_text FROM legacy_soil_tests WHERE assay_no='S7'").fetchone()[0] == "1.6%")

    engine = OrganicMatterMigration(STATE_DB, legacy_db=LEGACY_DB)

    # ---- 1. 解析/换算核心规则 ----------------------------------------------
    book.section("1. 文本解析与单位换算（不默认单位、不重复换算）")
    p = parse_organic_text("1.6%")
    book.check("1.6% 识别为百分比并换算 16 g/kg",
               p.status == "converted" and p.value == 1.6 and p.unit == "%"
               and p.canonical_gkg == 16.0, p.to_dict())
    p16 = parse_organic_text("16 g/kg")
    book.check("已转换的 16 g/kg 原样识别为 g/kg（绝不当成 16%=160 g/kg）",
               p16.unit == "g/kg" and p16.canonical_gkg == 16.0, p16.to_dict())
    p_bare = parse_organic_text("1.5")
    book.check("裸数字 1.5 无单位 -> 复核 missing_unit，不默认 %",
               p_bare.status == "review" and p_bare.reason == "missing_unit"
               and p_bare.canonical_gkg is None, p_bare.to_dict())
    p21 = parse_organic_text("21 g/kg")
    book.check("更正文本 21 g/kg 解析为 21 g/kg",
               p21.status == "converted" and p21.canonical_gkg == 21.0)
    p_range = parse_organic_text("1.0-1.4%")
    book.check("区间值口径不清 -> 复核", p_range.status == "review"
               and p_range.reason == "range_or_caliber_unclear")
    p_caliber = parse_organic_text("1.2%（湿基，口径不一致）")
    book.check("口径冲突记录即使带 % 也转复核 caliber_unclear",
               p_caliber.status == "review" and p_caliber.reason == "caliber_unclear"
               and p_caliber.canonical_gkg is None)

    # ---- 2. 迁移在 S7 处暂停 -----------------------------------------------
    book.section("2. 迁移批次处理到 S7 后暂停（检查点逐行落盘）")
    report = engine.run_migration(pause_after="S7")
    book.check("批次状态为已暂停且暂停点 S7",
               report["status"] == "已暂停" and report["paused_at"] == "S7",
               f"run={report['run_id']} processed_now={report['processed_now']}")
    s7_trace_early = engine.trace("S7")
    v1 = next(v for v in s7_trace_early["versions"] if v["version_no"] == 1)
    book.check("S7 v1 新版格式含数值/单位/原文，且 1.6% -> 16 g/kg",
               v1["raw"] == "1.6%" and v1["value"] == 1.6 and v1["unit"] == "%"
               and v1["canonical_gkg"] == 16.0 and v1["active"] == 1)
    rows = {r["assay_no"]: r for r in engine.list_rows()}
    book.check("S7 检查点记录原始值 1.6 / 单位 % / 标准值 16 g/kg",
               rows["S7"]["checkpoint_state"] == "converted"
               and rows["S7"]["converted_value"] == 1.6
               and rows["S7"]["converted_unit"] == "%"
               and rows["S7"]["canonical_gkg"] == 16.0)
    book.check("无单位的 S5 进入复核队列（原文保留）",
               rows["S5"]["checkpoint_state"] == "review"
               and any(r["assay_no"] == "S5" for r in engine.list_reviews()))
    book.check("S8/S9/S10 尚未处理（暂停点之后）",
               all(rows[a]["checkpoint_state"] is None for a in ("S8", "S9", "S10")))

    # ---- 3. 旧端凭单位核对回执确认原单位领料单 -----------------------------
    book.section("3. 旧领料端凭单位核对回执 R1 确认 O1（原单位依据，未出库）")
    r1 = engine.issue_receipt(tree_code="TREE-0001", assay_no="S7",
                              plan_ref="FERT-0003", issued_by="单位核对回执(旧端)")
    book.check("R1 绑定 S7 v1，回执写明 1.6% = 16 g/kg",
               r1["version_id"] == "M-S7-v1" and r1["canonical_gkg"] == 16.0
               and "16 g/kg" in r1["conversion_brief"], r1["receipt_no"])
    o1 = engine.create_pickup_order(
        channel="old_terminal", tree_code="TREE-0001", assay_no="S7",
        order_no="PK-OLD-S7-01", terminal_id="OLD-TERM-01",
        plan_ref="FERT-0003", receipt_no=r1["receipt_no"],
        material_qty=50, material_unit="kg", operator="秦施肥(旧端)")
    book.check("O1 已确认并冻结绑定 v1/原单位依据",
               o1["status"] == ORDER_CONFIRMED and o1["pinned_version_id"] == "M-S7-v1"
               and o1["basis_unit"] == "%" and o1["canonical_gkg"] == 16.0,
               o1["order_no"])

    # ---- 4. 提交 21 g/kg 更正，唯一活跃版本切换 ----------------------------
    book.section("4. 化验员提交 S7 更正 21 g/kg（与迁移同批相遇）")
    corr = engine.submit_correction(
        "S7", raw="21 g/kg", inspector="周化验(更正)",
        note="复核原始化验单后以 g/kg 重新报送")
    book.check("更正生成 v2=21 g/kg",
               corr["measurement"]["version_id"] == "M-S7-v2"
               and corr["measurement"]["canonical_gkg"] == 21.0)
    trace_after_corr = engine.trace("S7")
    active_versions = [v for v in trace_after_corr["versions"] if v["active"] == 1]
    book.check("S7 有且仅有一个活跃结果 = v2 21 g/kg（原值未与更正版同时活跃）",
               len(active_versions) == 1 and active_versions[0]["version_id"] == "M-S7-v2",
               f"active={[v['version_id'] for v in active_versions]}")
    book.check("v1 原 1.6%/16 g/kg 仍完整留档可回查",
               any(v["version_id"] == "M-S7-v1" and v["raw"] == "1.6%"
                   and v["canonical_gkg"] == 16.0 and v["active"] == 0
                   for v in trace_after_corr["versions"]))
    book.check("O1 已被登记版本冲突事件",
               any(e["event"] == "basis_superseded_by_correction"
                   and e["order_no"] == "PK-OLD-S7-01"
                   for e in trace_after_corr["conflict_log"]))

    # ---- 5. 打开新秤：只认 g/kg，且签领受复核闸门 -------------------------
    book.section("5. 独立现场新秤开启（只识别新版 g/kg 单位）")
    rejected_pct = False
    try:
        engine.create_pickup_order(
            channel=CHANNEL_NEW, tree_code="TREE-0001", assay_no="S7",
            order_no="PK-NEW-S7-01-TRY", basis_raw="1.6%")
    except Exception as exc:  # MigrationError
        rejected_pct = getattr(exc, "code", None) == "NEW_SCALE_UNIT_ONLY_GKG"
    book.check("新秤拒绝百分比申报（只识别 g/kg）", rejected_pct)

    o2 = engine.create_pickup_order(
        channel=CHANNEL_NEW, tree_code="TREE-0001", assay_no="S7",
        order_no="PK-NEW-S7-01", terminal_id="NEW-SCALE-01",
        plan_ref="FERT-0003", basis_value=21, basis_unit="g/kg",
        material_qty=50, operator="新秤")
    book.check("新秤按 21 g/kg 与活跃更正值核对一致后开单 O2",
               o2["status"] == ORDER_CONFIRMED and o2["pinned_version_id"] == "M-S7-v2"
               and o2["receipt_no"] is not None)
    sign_early = engine.sign_new_scale("PK-NEW-S7-01", reading_value=21,
                                       reading_unit="g/kg", scale_id="NEW-SCALE-01")
    book.check("复核未完成前新秤签领被拒 ACTIVE_RESULT_NOT_CONFIRMED（新端尚不能签领）",
                sign_early["ok"] is False and sign_early["code"] == "ACTIVE_RESULT_NOT_CONFIRMED",
                sign_early.get("message", "")[:80])
    sign_bad = engine.sign_new_scale("PK-NEW-S7-01", reading_value=20,
                                     reading_unit="g/kg", scale_id="NEW-SCALE-01")
    book.check("秤读数与检测确认值不符时拒绝签领",
               sign_bad["ok"] is False and sign_bad["code"] in
               ("SCALE_VS_SOIL_MISMATCH", "ACTIVE_RESULT_NOT_CONFIRMED"))

    # ---- 6. 旧端冲突检查与交割裁决 -----------------------------------------
    book.section("6. 旧端 O1 遇版本冲突：检查 -> 普通完成被拦 -> 冻结依据完成")
    chk = engine.check_order("PK-OLD-S7-01")
    book.check("冲突检查检出 VERSION_CONFLICT（O1 绑 v1，活跃为 v2）",
               chk["conflict"] is True and chk["conflict_code"] == "VERSION_CONFLICT"
               and chk["pinned_version"]["version_id"] == "M-S7-v1"
               and chk["active_version"]["version_id"] == "M-S7-v2")
    naive = engine.complete_order("PK-OLD-S7-01")
    book.check("旧端不带冲突确认的普通完成被拒绝且单据仍为已确认",
               naive["ok"] is False and naive["code"] == "VERSION_CONFLICT"
               and engine.get_order("PK-OLD-S7-01")["status"] == ORDER_CONFIRMED)
    frozen = engine.complete_order("PK-OLD-S7-01", acknowledge_conflict=True,
                                   operator="秦施肥(旧端)")
    o1_after = engine.get_order("PK-OLD-S7-01")
    book.check("旧端显式确认冲突后可按冻结回执完成本次实物交割（状态=冻结完成）",
               frozen["ok"] is True and o1_after["status"] == ORDER_FROZEN_DONE
               and o1_after["conflict_acknowledged"] == 1
               and o1_after["pinned_version_id"] == "M-S7-v1",
               frozen.get("message", ""))
    book.check("冻结完成写有冲突审计，且 S7 活跃结果仍是 v2（旧依据未被复活）",
               any(e["event"] == "frozen_completed" for e in engine.trace("S7")["conflict_log"])
               and engine.active_measurement("S7")["version_id"] == "M-S7-v2")
    book.check("冲突检查给出的可选路径包含交回 return（归还路径在测试中覆盖）",
               "return" in chk["allowed_actions"])

    # ---- 7. 迁移恢复：检查点幂等，不重复转换 --------------------------------
    book.section("7. 迁移恢复（S7 命中检查点跳过，继续 S8..S10）")
    resume_report = engine.resume()
    book.check("恢复后批次完成", resume_report["status"] == "已完成",
               f"skipped={resume_report['skipped_checkpoint']} new={resume_report['processed_now']}")
    book.check("恢复时 S1..S7 全部命中检查点跳过（>=7）",
               resume_report["skipped_checkpoint"] >= 7)
    s7_final_versions = engine.trace("S7")["versions"]
    book.check("S7 仍只有 v1(原 1.6%) 与 v2(更正 21) 两个版本，无重复转换产物",
               [v["version_id"] for v in s7_final_versions] == ["M-S7-v1", "M-S7-v2"],
               str([(v["version_id"], v["raw"]) for v in s7_final_versions]))
    s7_cp = {r["assay_no"]: r for r in engine.list_rows()}["S7"]
    book.check("S7 检查点未被恢复流程改写：仍是 1.6% / % / 16 g/kg",
               s7_cp["measurement_id"] == "M-S7-v1" and s7_cp["canonical_gkg"] == 16.0)
    s10 = engine.active_measurement("S10")
    book.check("暂停点之后的 S10 '20 g/kg' 正确迁移为 20 g/kg（未被当成 20%）",
               s10 is not None and s10["unit"] == "g/kg" and s10["canonical_gkg"] == 20.0)

    # ---- 8. 复核 S7：原 1.6% 与实际生效单位 --------------------------------
    book.section("8. 迁移恢复后复核 S7：原 1.6% 与实际生效单位")
    review_result = engine.review_assay("S7", "confirm_correction",
                                        reviewer="王复核",
                                        finding="复核化验单与更正单：原 1.6% 换算 16 g/kg 无误；"
                                                "更正 21 g/kg 为化验员以 g/kg 重报的有效值，予以确认。")
    eff = review_result["effective"]
    book.check("复核结论：更正 v2 已确认，实际生效单位 g/kg、实际值 21",
               eff["version_id"] == "M-S7-v2" and eff["review_state"] == REVIEW_CONFIRMED
               and eff["unit"] == "g/kg" and eff["canonical_gkg"] == 21.0,
               str(eff))
    r2 = next(r for r in engine.trace("S7")["receipts"] if r["version_id"] == "M-S7-v2")
    book.check("已为确认后的 v2 出具新单位核对回执 R2",
               r2["canonical_gkg"] == 21.0 and r2["basis_unit"] == "g/kg", r2["receipt_no"])
    book.check("复核留痕同时记载原 1.6% 与 21 g/kg 的比对结论",
               "1.6%" in review_result["review"]["finding"] and "21 g/kg" in review_result["review"]["finding"])

    # ---- 9. 新秤签领 --------------------------------------------------------
    book.section("9. 新秤凭 R2 以 21 g/kg 签领，数值与土壤检测确认结果一致")
    sign_ok = engine.sign_new_scale("PK-NEW-S7-01", reading_value=21,
                                    reading_unit="g/kg", scale_id="NEW-SCALE-01")
    o2_after = engine.get_order("PK-NEW-S7-01")
    book.check("新秤 21 g/kg 签领成功（状态=已签领）",
               sign_ok["ok"] is True and o2_after["status"] == ORDER_SIGNED
               and sign_ok["match"]["soil_confirmed_gkg"] == 21.0,
               sign_ok.get("message", ""))

    # ---- 10. 最终全链路回查与遗留复核队列 -----------------------------------
    book.section("10. 最终回查")
    final = engine.trace("S7")
    book.check("历史采用值可回查：R1/O1 仍指向原 1.6%=16 g/kg 的冻结依据",
               any(r["receipt_no"] == r1["receipt_no"] and r["canonical_gkg"] == 16.0
                   for r in final["receipts"])
               and any(o["order_no"] == "PK-OLD-S7-01" and o["status"] == ORDER_FROZEN_DONE
                       and o["pinned_version_id"] == "M-S7-v1"
                   for o in final["pickup_orders"]))
    open_queue = engine.list_reviews("open")
    book.check("无单位/口径不清的旧记录 S5/S8/S9 仍保留原文在复核队列（未被默认单位）",
               {r["assay_no"] for r in open_queue} >= {"S5", "S8", "S9"},
               str(sorted(r["assay_no"] for r in open_queue)))

    # ---- 结论 ---------------------------------------------------------------
    print("\n" + "=" * 72)
    print("场景裁决结论")
    print("=" * 72)
    print("""
问题1  旧端能否完成 O1（原单位领料单，已确认未出库）？
  - 更正提交后系统检出 VERSION_CONFLICT：O1/R1 冻结依据 = S7 v1「1.6%」= 16 g/kg，
    活跃结果已切换为 v2「21 g/kg」。
  - 不带冲突确认的普通完成 -> 拒绝（单据保持已确认）。
  - O1 属于旧端手里的有效冻结旧单：显式确认冲突后可按 R1 原回执完成实物交割，
    单据落「冻结完成」并写冲突审计；v1 不被重新激活，原值与更正版不同时活跃。
  - 旧端同样可以「交回」O1（return），交回后按复核确认的新依据重开领料
    （该分支由 tests/test_om_migration.py 覆盖）。

问题2  新秤何时可签领？
  - 新秤只识别 g/kg：百分比申报在开单阶段即被拒绝。
  - 迁移暂停、S7 更正尚待复核时，即使申报 21 g/kg 与活跃更正值一致，
    签领仍被 ACTIVE_RESULT_NOT_CONFIRMED 拒绝；读数与确认值不符被
    SCALE_VS_SOIL_MISMATCH 拒绝。
  - 迁移恢复并完成 S7 复核（确认 21 g/kg 为实际生效单位/值）、出具 R2 后，
    新秤以读数 21 g/kg 签领成功，秤面数值与土壤检测确认结果完全一致。

问题3  恢复后复核原 1.6% 与实际生效单位？
  - 检查点保证恢复时 S7 直接跳过：已转换的 16 g/kg 不会被当成百分比二次换算
    （否则会错误得到 16% = 160 g/kg）。
  - 复核比对：原单「1.6%」换算 16 g/kg 正确，作为历史采用依据（R1/O1）可回查；
    化验员更正「21 g/kg」单位明确且更新，经复核确认为实际生效结果：
    实际单位 = g/kg，实际值 = 21。
  - 无单位/口径不清的 S5「1.5」、S8「1.2%（湿基，口径不一致）」、S9「1.0-1.4%」
    均保留原文留在复核队列，未被默认成任何单位。
""")
    print(f"核验结果：{book.passed} passed, {book.failed} failed")
    print(f"状态库：{STATE_DB}")
    return 1 if book.failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
