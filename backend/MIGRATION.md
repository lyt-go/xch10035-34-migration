# 有机质含量文本迁移与单位核对 / 双端领料冲突处置

本目录（`backend/app/migration/`）实现任务场景：把旧 SQLite 中以**文本**保存的
有机质含量迁移为「**数值 + 单位 + 原文**」的新版检测格式，并在迁移与更正同批
相遇、旧端与新秤并存时，保证单位可核对、结果唯一活跃、历史可回查。

场景主角：`TREE-0001` 的化验 **S7**，旧库原文 **`1.6%`**（= `16 g/kg`）；
迁移暂停在 S7 后，化验员送来以 g/kg 记的更正 **`21 g/kg`**。

## 1. 核心规则

| 规则 | 实现 |
| --- | --- |
| 单位明确才可换算 | 识别 `%`（1% = 10 g/kg）、`g/kg`、`mg/kg`、`g/100g` 及全角/中文写法；`1.6% → 16 g/kg` |
| 无单位不默认 | 裸数字（如 `1.5`）→ `review/missing_unit`，保留数值与原文，`canonical_gkg=NULL` |
| 口径不清交复核 | 区间（`1.0-1.4%`）→ `range_or_caliber_unclear`；自述口径冲突（`1.2%（湿基，口径不一致）`）→ `caliber_unclear`；无法解析 → `unparseable_text` |
| 已转换值不二次换算 | 迁移按行写 `om_checkpoint`；恢复时已 `converted/review` 的行直接跳过，绝不把产物 `16 g/kg` 当 `16%` 再解析（否则会错成 160 g/kg） |
| 更正不产生双活跃 | 每个化验编号由部分唯一索引 `ux_om_active_one` 保证至多一个 `active=1` 版本；更正事务内先取消旧活跃再写入新版本 |
| 历史值可回查 | 版本表 `om_measurement` 永久保留原文/数值/单位/标准值；回执 `om_receipt` 与领料单 `om_pickup_order` 绑定不可变版本 |
| 新秤数值必须等于确认结果 | 新秤只接受 `g/kg`；签领要求活跃版本 `review_state=confirmed` 且秤读数 = 土壤检测确认的 `canonical_gkg` |
| 旧端有效旧单可完成/可交回 | 旧单凭单位核对回执冻结绑定版本；遇版本冲突时普通完成被 `VERSION_CONFLICT` 拦截，显式确认后可「冻结完成」并审计，也可 `return` 交回 |

## 2. 时间线与裁决结论（S7）

`scripts/run_s7_scenario.py` 以 38 条断言完整重演并核验该时间线：

1. 旧库 `legacy_soil_tests` 含 S1..S10（S7 = `TREE-0001 / 1.6%`，另含裸数字、
   口径冲突、区间、已是 g/kg 等边界行）。建库脚本：`scripts/build_legacy_db.py`。
2. `run_migration(pause_after="S7")` 逐行事务+检查点处理 S1..S7 后暂停；
   S7 产出 `M-S7-v1`：原文 `1.6%`、数值 1.6、单位 `%`、标准值 **16 g/kg**。
   S5（`1.5` 无单位）等进入复核队列，S8..S10 未处理。
3. 旧端出具单位核对回执 **R1 = `RCV-S7-v1-*`**（绑定 v1，写明
   `1.6% × 10 = 16 g/kg`），据此确认旧领料单 **O1 = `PK-OLD-S7-01`**
   （渠道 `old_terminal`，状态「已确认」，未出库）。
4. 提交更正 `21 g/kg` → 生成 **`M-S7-v2`** 并在同一事务切换为唯一活跃版本
   （v1 转 `active=0` 留档）；系统为绑定 v1 的 O1 写冲突事件。
5. 打开新秤：百分比申报在开单阶段即被 `NEW_SCALE_UNIT_ONLY_GKG` 拒绝；
   以 `21 g/kg` 开单 **O2 = `PK-NEW-S7-01`**（与活跃 v2 数值一致），
   但复核前签领被 `ACTIVE_RESULT_NOT_CONFIRMED` 拒绝；读数 20 被
   `SCALE_VS_SOIL_MISMATCH` 拒绝。
6. 旧端对 O1 的冲突检查返回 `VERSION_CONFLICT`（绑 v1 / 活跃 v2）；
   不带确认的普通完成被拒且单据不变；**显式 `acknowledge_conflict=true`
   后按 R1 冻结依据完成实物交割**，单据状态「冻结完成」，写
   `frozen_completed` 审计，活跃结果仍为 v2。旧端同样可走 `return`
   交回（由 `tests/test_om_migration.py::TestReceiptAndOldTerminal` 覆盖）。
7. `resume()` 恢复：S1..S7 全部命中检查点跳过（`skipped_checkpoint>=7`），
   仅处理 S8/S9/S10；S7 仍只有 v1/v2 两个版本，检查点仍为 1.6%/%/16 g/kg；
   S10 `20 g/kg` 正确识别为 20 而非 20%。
8. 复核 S7（`confirm_correction`）：比对原 `1.6%`（=16 g/kg，换算正确、
   作为历史采用依据留存）与更正 `21 g/kg`（单位明确、更新），确认
   **实际生效单位 = g/kg、实际值 = 21**，v2 `review_state=confirmed`，
   并出具新回执 **R2（绑定 v2）**。
9. 新秤以读数 `21 g/kg` 签领 O2 成功（状态「已签领」），
   `match.soil_confirmed_gkg = 21`。
10. 最终回查：R1/O1 仍指向 v1 的 16 g/kg 冻结依据；S5/S8/S9 原文仍在
    复核队列，未被默认单位。

**对任务三个问题的直接回答**

- **旧端能否完成本次实物交割？** 能，但有条件：冲突必须被检出并确认。
  普通（不知情）完成会被版本冲突闸门拒绝；O1 是已确认的冻结有效旧单，
  旧端可凭 R1（原单位 `1.6%`，核对为 16 g/kg）在显式确认冲突后完成交割
  （「冻结完成」+ 审计），也可以**交回**该请求、改按新依据重开。
  系统不会把 v1 重新激活，因此不存在原值与更正版同时活跃。
- **新端何时可签领？** 迁移恢复并完成 S7 复核、确认更正 `21 g/kg` 为
  生效结果、出具绑定 v2 的新回执之后；签领时秤读数（仅 g/kg）必须与
  土壤检测确认值 21 g/kg 完全一致。暂停期间与复核前一律拒绝。
- **恢复后复核原 1.6% 与实际生效单位？** 原 `1.6%` 经 `%→g/kg` 换算为
  16 g/kg，换算本身正确，作为 O1/R1 已采用的历史值永久可回查；
  结合化验员 `21 g/kg` 更正，复核结论为**实际生效单位 g/kg、实际值 21**。

## 3. 代码与数据

```text
backend/app/migration/
├── units.py            # 纯解析/换算：单位识别、保守判定、复核原因
├── legacy_fixture.py  # 旧 SQLite 样例建库 + 只读来源读取（S1..S10）
├── state.py            # OmStateStore：检查点/版本/复核/回执/领料/冲突/批次表
├── engine.py           # OrganicMatterMigration：全部领域操作与冲突裁决
└── __init__.py         # 公共导出与默认路径
backend/app/services/om_migration.py  # 进程内引擎单例（测试可 configure_engine）
backend/app/routers/om_migration.py   # REST 接口（/api/om-migration 与 /api/migration 双前缀）
backend/tests/test_om_migration.py   # 45 条测试（解析、恢复、更正、冲突、API、完整叙事）
scripts/build_legacy_db.py             # 生成 backend/data/legacy_soil.sqlite3
scripts/run_s7_scenario.py            # 38 断言端到端场景核验
```

状态表与工作台 `modules` 表同在一个 SQLite 库（默认
`backend/runtime/om_migration.sqlite3`；也可用 `OM_STATE_DB` 指定，
未设置时复用 `WORKBENCH_DB`）。旧库路径默认
`backend/data/legacy_soil.sqlite3`，可用 `OM_LEGACY_DB` 覆盖；
默认旧库缺失时引擎会自动生成样例。

## 4. 运行

```bash
# 1) 生成旧版 SQLite（含 S7=1.6% 等边界记录）
python3 scripts/build_legacy_db.py

# 2) 跑 S7 完整场景核验（独立状态库，可重复执行，退出码非 0 即有断言失败）
backend/.venv/bin/python scripts/run_s7_scenario.py

# 3) 全部后端测试（原有 43 条 + 迁移 45 条）
cd backend && .venv/bin/python -m pytest tests/ -q

# 4) 启动服务后走 HTTP（接口同时挂在 /api/om-migration 与 /api/migration）
cd backend && ./run.sh
```

常用接口（请求/响应均为 JSON；业务失败沿用工作台约定：HTTP 200 +
`{"ok": false, "code": ...}`，资源不存在为 404）：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/om-migration/state` | 批次/检查点/活跃结果/复核与单据总览 |
| GET | `/api/om-migration/rows` | 旧来源行 + 检查点状态 |
| POST | `/api/om-migration/start` | 启动迁移，body `{"pause_after": "S7"}` |
| POST | `/api/om-migration/resume` | 从暂停/中断恢复（检查点幂等） |
| POST | `/api/om-migration/import-workbench-soil` | 把工作台 `soil_test` 文本有机质纳入同一迁移流 |
| GET | `/api/om-migration/assay/{assay_no}` | 原文/版本链/复核/回执/单据/冲突全链路回查 |
| POST | `/api/om-migration/corrections` | 提交更正 `{"assay_no":"S7","raw":"21 g/kg"}` |
| GET | `/api/om-migration/reviews?status=open` | 复核队列 |
| POST | `/api/om-migration/reviews/{id}/resolve` | 复核处理（更正类 `confirm_correction`/`revert_original`；疑难类 `confirm_value`+`value`+`unit`） |
| POST | `/api/om-migration/assay/{assay_no}/review` | 便捷复核最新更正项 |
| POST | `/api/om-migration/receipts` | 出具单位核对回执（可指定 `version_id` 冻结版本） |
| GET | `/api/om-migration/receipts/{receipt_no}` | 回执详情（含 unit_check） |
| POST | `/api/om-migration/pickup-orders` | 开领料单（`channel=old_terminal|new_scale`） |
| GET | `/api/om-migration/pickup-orders/{no}` | 单据详情 |
| POST | `/api/om-migration/pickup-orders/{no}/check` | 版本冲突检查与可执行动作 |
| POST | `/api/om-migration/pickup-orders/{no}/complete` | 旧端完成；冲突时需 `{"acknowledge_conflict": true}` |
| POST | `/api/om-migration/pickup-orders/{no}/return` | 旧端交回 |
| POST | `/api/om-migration/new-scale/sign` | 新秤签领 `{"order_no":"...","reading_value":21,"reading_unit":"g/kg"}` |

## 5. 设计取舍

- **解析器只认显式单位**：单位来源仅限原文单位词或旧库结构化单位列
  （且原文无单位时才采用并标注 `unit_source`）；任何猜测单位的路径都不会
  产出 `converted` 结果。
- **检查点是恢复正确性的唯一依据**：恢复流程不重新解析已迁移行；
  每行独立事务提交，进程崩溃后新引擎实例打开同一状态库即可 `resume`。
- **冲突不自动裁决**：系统负责检出、留痕、给出可选动作；是否按冻结依据
  完成或交回由旧端操作者显式决定，新秤侧则执行硬性一致闸门。
- **回执与单据不可变**：回执内容指纹绑定结果版本；更正只新增版本与新回执，
  不修改历史回执和旧单的绑定。
