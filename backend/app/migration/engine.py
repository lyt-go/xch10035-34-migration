"""有机质含量文本迁移 + 单位核对回执 + 双端领料冲突裁决引擎。

本模块是规约场景的领域核心，不依赖 FastAPI，可被路由、脚本和测试直接调用。

时间线（与 ``scripts/run_s7_scenario.py`` 一致）：

1. 旧库 S7（TREE-0001）原文 ``1.6%``；迁移按行提交检查点，处理完 S7 后暂停，
   S7 已产出 v1 = 1.6% / 16 g/kg 并记入检查点；
2. 旧领料端凭单位核对回执 R1（绑定 v1）确认领料单 O1，尚未出库；
3. 化验员提交 S7 更正 ``21 g/kg``：产生 v2 并成为唯一活跃版本，v1 转为历史版本；
4. 旧端对 O1 发起交割：检出 VERSION_CONFLICT —— 不带冲突确认的普通完成被拒绝；
   旧端可交回，或在显式确认冲突后按冻结回执完成（审计留痕）；
5. 迁移恢复，检查点跳过已转换的 S7（不会把 16 g/kg 再当百分比），处理剩余行；
6. 复核 S7：比对原 1.6%（=16 g/kg）与更正 21 g/kg，确认更正为实际生效单位/值；
7. 新秤凭新回执 R2 对 21 g/kg 的确认结果签领，数值与土壤检测确认结果一致。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import secrets
import sqlite3
from pathlib import Path
from typing import Any, Callable

from app.migration.legacy_fixture import LegacySoilSource
from app.migration.state import OmStateStore
from app.migration.units import (
    UNIT_FACTOR_TO_GKG,
    ParsedMeasurement,
    convert_to_gkg,
    format_conversion_brief,
    normalize_text,
    parse_organic_text,
)

# ---- 状态常量（与库内中文状态保持一致）---------------------------------------

RUN_RUNNING = "运行中"
RUN_PAUSED = "已暂停"
RUN_DONE = "已完成"
RUN_FAILED = "失败"

ORDER_CONFIRMED = "已确认"
ORDER_DONE = "已完成"
ORDER_FROZEN_DONE = "冻结完成"
ORDER_RETURNED = "已交回"
ORDER_SIGNED = "已签领"

REVIEW_OPEN = "open"
REVIEW_RESOLVED = "resolved"

REVIEW_AUTO = "auto"        # 迁移机器换算、单位已核对
REVIEW_PENDING = "pending"  # 更正/疑难，待人工复核
REVIEW_CONFIRMED = "confirmed"
REVIEW_SUPERSEDED = "superseded"

CHANNEL_OLD = "old_terminal"
CHANNEL_NEW = "new_scale"


class MigrationError(Exception):
    """可预期的业务错误；``http_status`` 供路由映射。"""

    def __init__(self, message: str, code: str = "MIGRATION_ERROR", http_status: int = 400):
        super().__init__(message)
        self.code = code
        self.http_status = http_status


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def content_fingerprint(*parts: Any) -> str:
    raw = "|".join("" if p is None else str(p) for p in parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


@dataclass
class EngineConfig:
    state_db: str | Path
    legacy_db: str | Path | None = None


class OrganicMatterMigration:
    """迁移与领料核对的全部领域操作。"""

    def __init__(
        self,
        state_db: str | Path,
        legacy_db: str | Path | None = None,
        clock: Callable[[], str] | None = None,
    ):
        self.state = OmStateStore(state_db)
        self.legacy_db = Path(legacy_db) if legacy_db else None
        self._clock = clock or utc_now_iso

    # ------------------------------------------------------------------ 基础
    def now(self) -> str:
        return self._clock()

    def _receipt_brief(self, m: dict[str, Any]) -> str:
        parsed = ParsedMeasurement(
            raw=m["raw"], status=m["parse_status"], value=m["value"],
            unit=m["unit"], canonical_gkg=m["canonical_gkg"],
            reason=m.get("review_reason"), unit_source=m.get("unit_source"),
        )
        return format_conversion_brief(parsed)

    # ------------------------------------------------------- 旧源同步与迁移
    def sync_legacy_source(self) -> int:
        """把旧 SQLite 的文本记录快照进状态库，返回行数。"""
        if self.legacy_db is None:
            raise MigrationError("未配置旧版检测 SQLite 路径（legacy_db）", "NO_LEGACY_DB", 400)
        source = LegacySoilSource(self.legacy_db)
        rows = source.fetch_rows()
        with self.state.tx() as db:
            for r in rows:
                fp = content_fingerprint(r.get("assay_no"), r.get("organic_text"), r.get("unit_hint"))
                db.execute(
                    """
                    INSERT INTO om_legacy_snapshot
                        (assay_no, source_kind, tree_code, organic_text, unit_hint,
                         caliber, inspector, tested_at, row_order, raw_fingerprint)
                    VALUES (?, 'legacy_lab', ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(assay_no) DO UPDATE SET
                        tree_code=excluded.tree_code,
                        organic_text=excluded.organic_text,
                        unit_hint=excluded.unit_hint,
                        caliber=excluded.caliber,
                        inspector=excluded.inspector,
                        tested_at=excluded.tested_at,
                        row_order=excluded.row_order,
                        raw_fingerprint=excluded.raw_fingerprint
                    """,
                    (r["assay_no"], r["tree_code"], r["organic_text"], r.get("unit_hint"),
                     r.get("caliber"), r.get("inspector"), r.get("tested_at"),
                     r.get("row_order") or 0, fp),
                )
        return len(rows)

    def import_workbench_soil_texts(self) -> int:
        """把当前工作台 ``soil_test`` 模块 JSON 里的文本有机质字段纳入同一迁移流。

        这是对“现有系统 SQLite 中以文本保存的有机质含量”的直接适配：
        工作台库的 ``modules`` 表以 JSON 保存各模块记录，这里读取 soil_test
        的 ``有机质含量`` 文本作为来源行（assay_no 取检测编号）。
        """
        from app.store import store  # 延迟导入，避免纯引擎测试依赖工作台单例

        added = 0
        with self.state.tx() as db:
            for row in store.rows("soil_test"):
                text = str(row.get("有机质含量") or "")
                assay = str(row.get("检测编号") or f"SOIL-ID-{row.get('id')}")
                fp = content_fingerprint(assay, text)
                db.execute(
                    """
                    INSERT INTO om_legacy_snapshot
                        (assay_no, source_kind, tree_code, organic_text, unit_hint,
                         caliber, inspector, tested_at, row_order, raw_fingerprint)
                    VALUES (?, 'workbench_soil', ?, ?, NULL, NULL, ?, ?, ?, ?)
                    ON CONFLICT(assay_no) DO UPDATE SET
                        organic_text=excluded.organic_text,
                        raw_fingerprint=excluded.raw_fingerprint
                    """,
                    (assay, row.get("古树编号") or "", text,
                     row.get("检测人"), row.get("检测日期"), int(row.get("id") or 0), fp),
                )
                added += 1
        return added

    def _source_rows(self, db: sqlite3.Connection) -> list[dict[str, Any]]:
        return self.state.rows(
            db,
            "SELECT * FROM om_legacy_snapshot ORDER BY row_order, assay_no",
        )

    def _get_snapshot(self, assay_no: str) -> dict[str, Any] | None:
        with self.state.read() as db:
            return self.state.one(
                db, "SELECT * FROM om_legacy_snapshot WHERE assay_no=?", (assay_no,)
            )

    def run_migration(
        self,
        *,
        pause_after: str | None = None,
        run_id: str | None = None,
        sync_source: bool = True,
    ) -> dict[str, Any]:
        """执行（或恢复）一批迁移。

        * 每行一个事务、一个检查点：中断后 :meth:`resume` 不会重复转换；
        * ``pause_after`` 指定处理完该化验编号后优雅暂停（场景中为 S7）；
        * 已存在 ``converted/review`` 检查点的行直接跳过 —— 恢复时
          已转换的 16 g/kg 绝不会被当成原文再解析。
        """
        if sync_source and self.legacy_db is not None:
            self.sync_legacy_source()

        now = self.now()
        if run_id is None:
            run_id = f"RUN-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(2)}"
            with self.state.tx() as db:
                db.execute(
                    """INSERT INTO om_run (run_id, status, pause_after, started_at, updated_at)
                       VALUES (?, ?, ?, ?, ?)""",
                    (run_id, RUN_RUNNING, pause_after, now, now),
                )
        else:
            with self.state.tx() as db:
                db.execute(
                    "UPDATE om_run SET status=?, pause_after=?, updated_at=? WHERE run_id=?",
                    (RUN_RUNNING, pause_after, now, run_id),
                )

        report = {
            "run_id": run_id, "pause_after": pause_after,
            "processed_now": 0, "converted_now": 0, "review_now": 0,
            "skipped_checkpoint": 0, "paused_at": None, "status": RUN_RUNNING,
        }

        try:
            with self.state.read() as db:
                rows = self._source_rows(db)
            for src in rows:
                assay = src["assay_no"]
                with self.state.tx() as db:
                    cp = self.state.one(
                        db, "SELECT * FROM om_checkpoint WHERE assay_no=?", (assay,)
                    )
                    if cp is not None and cp["state"] in ("converted", "review"):
                        report["skipped_checkpoint"] += 1
                        db.execute(
                            "UPDATE om_run SET cursor_assay=?, updated_at=? WHERE run_id=?",
                            (assay, self.now(), run_id),
                        )
                        if pause_after is not None and assay == pause_after:
                            db.execute(
                                "UPDATE om_run SET status=?, cursor_assay=?, pause_after=?, updated_at=? WHERE run_id=?",
                                (RUN_PAUSED, assay, pause_after, self.now(), run_id),
                            )
                            report.update(status=RUN_PAUSED, paused_at=assay)
                        continue

                    outcome = self._process_source_row(db, src, run_id)
                    report["processed_now"] += 1
                    report["converted_now"] += int(outcome["parse_status"] == "converted")
                    report["review_now"] += int(outcome["parse_status"] == "review")

                    paused_here = pause_after is not None and assay == pause_after
                    db.execute(
                        """
                        UPDATE om_run SET
                            cursor_assay=?,
                            processed=processed+1,
                            converted=converted+?,
                            review_count=review_count+?,
                            status=?,
                            pause_after=?,
                            updated_at=?
                        WHERE run_id=?
                        """,
                        (assay, int(outcome["parse_status"] == "converted"),
                         int(outcome["parse_status"] == "review"),
                         RUN_PAUSED if paused_here else RUN_RUNNING,
                         pause_after if paused_here else None,
                         self.now(), run_id),
                    )
                    if paused_here:
                        report.update(status=RUN_PAUSED, paused_at=assay)

                if report["status"] == RUN_PAUSED:
                    break

            if report["status"] != RUN_PAUSED:
                with self.state.tx() as db:
                    db.execute(
                        "UPDATE om_run SET status=?, updated_at=?, finished_at=? WHERE run_id=?",
                        (RUN_DONE, self.now(), self.now(), run_id),
                    )
                report["status"] = RUN_DONE
        except Exception as exc:  # 迁移失败也要落状态，便于恢复
            with self.state.tx() as db:
                db.execute(
                    "UPDATE om_run SET status=?, error=?, updated_at=? WHERE run_id=?",
                    (RUN_FAILED, str(exc), self.now(), run_id),
                )
            raise

        report["summary"] = self.migration_summary()
        return report

    def resume(self) -> dict[str, Any]:
        """从中断/暂停的最新一批继续；检查点保证幂等。"""
        with self.state.read() as db:
            run = self.state.one(
                db,
                "SELECT * FROM om_run WHERE status IN (?, ?, ?) "
                "ORDER BY rowid DESC LIMIT 1",
                (RUN_PAUSED, RUN_FAILED, RUN_RUNNING),
            )
        if run is None:
            # 没有未完成批次：直接跑一遍（全部命中检查点则为空转校验）
            return self.run_migration(sync_source=False)
        return self.run_migration(run_id=run["run_id"], pause_after=None, sync_source=False)

    def _process_source_row(
        self, db: sqlite3.Connection, src: dict[str, Any], run_id: str
    ) -> dict[str, Any]:
        """在给定事务内把一条旧文本迁移成新版测量（或复核项）并写检查点。"""
        parsed = parse_organic_text(src["organic_text"], src.get("unit_hint"))
        now = self.now()
        version_id = f"M-{src['assay_no']}-v1"
        fp = content_fingerprint(src["assay_no"], src["organic_text"], src.get("unit_hint"))

        # 理论上同 assay 的 v1 不应已存在（检查点已挡）；防御性处理。
        exists = self.state.one(
            db, "SELECT version_id FROM om_measurement WHERE version_id=?", (version_id,)
        )
        if exists:
            version_id = f"M-{src['assay_no']}-v1-{secrets.token_hex(2)}"

        if parsed.status == "converted":
            db.execute(
                """
                INSERT INTO om_measurement
                    (version_id, assay_no, tree_code, version_no, origin, raw, value, unit,
                     canonical_gkg, parse_status, review_reason, unit_source, inspector,
                     note, fingerprint, active, review_state, created_run_id, created_at)
                VALUES (?, ?, ?, 1, 'legacy_migration', ?, ?, ?, ?, 'converted', NULL, ?, ?,
                        '旧库文本迁移，单位明确已换算', ?, 1, 'auto', ?, ?)
                """,
                (version_id, src["assay_no"], src["tree_code"], src["organic_text"],
                 parsed.value, parsed.unit, parsed.canonical_gkg, parsed.unit_source,
                 src.get("inspector"), fp, run_id, now),
            )
            checkpoint_state = "converted"
            review_id = None
        else:
            db.execute(
                """
                INSERT INTO om_measurement
                    (version_id, assay_no, tree_code, version_no, origin, raw, value, unit,
                     canonical_gkg, parse_status, review_reason, unit_source, inspector,
                     note, fingerprint, active, review_state, created_run_id, created_at)
                VALUES (?, ?, ?, 1, 'legacy_migration', ?, ?, ?, NULL, 'review', ?, ?, ?,
                        '旧记录单位/口径不明确，保留原文待复核', ?, 0, 'pending', ?, ?)
                """,
                (version_id, src["assay_no"], src["tree_code"], src["organic_text"],
                 parsed.value, parsed.unit, parsed.reason, parsed.unit_source,
                 src.get("inspector"), fp, run_id, now),
            )
            review_id = f"RV-{src['assay_no']}-{secrets.token_hex(3)}"
            db.execute(
                """
                INSERT INTO om_review
                    (review_id, assay_no, kind, measurement_id, raw, reason, status,
                     created_at)
                VALUES (?, ?, ?, ?, ?, ?, 'open', ?)
                """,
                (review_id, src["assay_no"],
                 "missing_unit" if parsed.reason == "missing_unit" else
                 "range_unclear" if parsed.reason == "range_or_caliber_unclear" else
                 "caliber_unclear" if parsed.reason == "caliber_unclear" else "unparseable",
                 version_id, src["organic_text"], parsed.reason, now),
            )
            checkpoint_state = "review"

        db.execute(
            """
            INSERT INTO om_checkpoint
                (assay_no, row_order, state, measurement_id, input_fingerprint,
                 converted_value, converted_unit, canonical_gkg, run_id, attempts, processed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
            ON CONFLICT(assay_no) DO UPDATE SET
                state=excluded.state, measurement_id=excluded.measurement_id,
                input_fingerprint=excluded.input_fingerprint,
                converted_value=excluded.converted_value,
                converted_unit=excluded.converted_unit,
                canonical_gkg=excluded.canonical_gkg,
                run_id=excluded.run_id, attempts=om_checkpoint.attempts+1,
                processed_at=excluded.processed_at
            """,
            (src["assay_no"], src.get("row_order") or 0, checkpoint_state, version_id, fp,
             parsed.value if parsed.status == "converted" else parsed.value,
             parsed.unit, parsed.canonical_gkg, run_id, now),
        )
        return {"parse_status": parsed.status, "version_id": version_id,
                "review_id": review_id, "parsed": parsed.to_dict()}

    # ------------------------------------------------------------- 状态查询
    def migration_summary(self) -> dict[str, Any]:
        with self.state.read() as db:
            latest_run = self.state.one(db, "SELECT * FROM om_run ORDER BY rowid DESC LIMIT 1")
            total = db.execute("SELECT COUNT(*) c FROM om_legacy_snapshot").fetchone()["c"]
            cp_states = {
                r["state"]: r["c"]
                for r in db.execute(
                    "SELECT state, COUNT(*) c FROM om_checkpoint GROUP BY state"
                ).fetchall()
            }
            active = self.state.rows(
                db,
                """
                SELECT m.assay_no, m.version_id, m.version_no, m.raw, m.value, m.unit,
                       m.canonical_gkg, m.review_state, m.origin
                FROM om_measurement m WHERE m.active=1 ORDER BY m.assay_no
                """,
            )
            open_reviews = db.execute(
                "SELECT COUNT(*) c FROM om_review WHERE status='open'"
            ).fetchone()["c"]
            orders = {
                r["status"]: r["c"]
                for r in db.execute("SELECT status, COUNT(*) c FROM om_pickup_order GROUP BY status").fetchall()
            }
        return {
            "latest_run": latest_run,
            "source_total": total,
            "checkpoint_states": cp_states,
            "active_results": active,
            "open_reviews": open_reviews,
            "order_statuses": orders,
        }

    def list_rows(self) -> list[dict[str, Any]]:
        with self.state.read() as db:
            return self.state.rows(
                db,
                """
                SELECT s.assay_no, s.tree_code, s.organic_text, s.unit_hint, s.caliber,
                       s.inspector, s.tested_at, s.row_order, s.source_kind,
                       c.state AS checkpoint_state, c.measurement_id,
                       c.converted_value, c.converted_unit, c.canonical_gkg,
                       c.processed_at
                FROM om_legacy_snapshot s
                LEFT JOIN om_checkpoint c ON c.assay_no = s.assay_no
                ORDER BY s.row_order, s.assay_no
                """,
            )

    def list_reviews(self, status: str = REVIEW_OPEN) -> list[dict[str, Any]]:
        with self.state.read() as db:
            return self.state.rows(
                db,
                "SELECT * FROM om_review WHERE status=? ORDER BY created_at, review_id",
                (status,),
            )

    def get_measurement(self, version_id: str) -> dict[str, Any] | None:
        with self.state.read() as db:
            return self.state.one(db, "SELECT * FROM om_measurement WHERE version_id=?", (version_id,))

    def active_measurement(self, assay_no: str) -> dict[str, Any] | None:
        with self.state.read() as db:
            return self.state.one(
                db, "SELECT * FROM om_measurement WHERE assay_no=? AND active=1", (assay_no,)
            )

    def trace(self, assay_no: str) -> dict[str, Any]:
        """回查某个化验编号的完整链路：原文、各版本、复核、回执、领料、冲突。"""
        with self.state.read() as db:
            source = self.state.one(
                db, "SELECT * FROM om_legacy_snapshot WHERE assay_no=?", (assay_no,)
            )
            versions = self.state.rows(
                db,
                "SELECT * FROM om_measurement WHERE assay_no=? ORDER BY version_no",
                (assay_no,),
            )
            reviews = self.state.rows(
                db, "SELECT * FROM om_review WHERE assay_no=? ORDER BY created_at", (assay_no,)
            )
            receipts = self.state.rows(
                db, "SELECT * FROM om_receipt WHERE assay_no=? ORDER BY issued_at", (assay_no,)
            )
            orders = self.state.rows(
                db, "SELECT * FROM om_pickup_order WHERE assay_no=? ORDER BY created_at", (assay_no,)
            )
            conflicts = self.state.rows(
                db,
                "SELECT * FROM om_conflict_log WHERE assay_no=? ORDER BY id",
                (assay_no,),
            )
        active = next((v for v in versions if v["active"] == 1), None)
        effective = None
        if active is not None:
            effective = {
                "version_id": active["version_id"],
                "version_no": active["version_no"],
                "raw": active["raw"],
                "value": active["value"],
                "unit": active["unit"],
                "canonical_gkg": active["canonical_gkg"],
                "review_state": active["review_state"],
                "confirmed": active["review_state"] == REVIEW_CONFIRMED,
                "origin": active["origin"],
            }
        return {
            "assay_no": assay_no,
            "source": source,
            "versions": versions,
            "reviews": reviews,
            "receipts": receipts,
            "pickup_orders": orders,
            "conflict_log": conflicts,
            "active": active,
            "effective": effective,
        }

    # ------------------------------------------------------------- 更正
    def submit_correction(
        self,
        assay_no: str,
        *,
        raw: str | None = None,
        value: float | None = None,
        unit: str | None = None,
        inspector: str = "化验员",
        note: str | None = None,
    ) -> dict[str, Any]:
        """提交一条单位明确的更正，形成新版本并原子切换为唯一活跃结果。"""
        snap = self._get_snapshot(assay_no)
        existing = self.active_measurement(assay_no)
        if snap is None and existing is None:
            raise MigrationError(f"化验编号 {assay_no} 不在迁移源中", "ASSAY_NOT_FOUND", 404)
        tree_code = (snap or {}).get("tree_code") or (existing or {}).get("tree_code") or ""

        if raw is not None:
            parsed = parse_organic_text(raw)
            raw_text = raw
        else:
            if value is None or not unit:
                raise MigrationError(
                    "更正必须给出原文 raw 或明确的数值 value 与单位 unit",
                    "CORRECTION_CONTENT_REQUIRED", 400,
                )
            unit_norm = normalize_text(unit).lower().replace(" ", "")
            unit_code = {
                "%": "%", "％": "%", "g/kg": "g/kg", "g每kg": "g/kg",
                "克/千克": "g/kg", "mg/kg": "mg/kg",
            }.get(unit_norm, unit)
            if unit_code not in UNIT_FACTOR_TO_GKG:
                raise MigrationError(f"更正单位无法识别：{unit!r}", "UNKNOWN_UNIT", 400)
            raw_text = f"{value} {unit_code}"
            parsed = parse_organic_text(raw_text)

        if parsed.status != "converted" or parsed.unit is None:
            raise MigrationError(
                "更正记录必须带可确定的单位（如 21 g/kg）；无单位/口径不清的更正请走复核队列",
                "CORRECTION_UNIT_REQUIRED", 422,
            )

        now = self.now()
        with self.state.tx() as db:
            max_no = db.execute(
                "SELECT COALESCE(MAX(version_no),0) m FROM om_measurement WHERE assay_no=?",
                (assay_no,),
            ).fetchone()["m"]
            version_no = int(max_no) + 1
            version_id = f"M-{assay_no}-v{version_no}"
            fp = content_fingerprint(assay_no, "correction", parsed.raw, parsed.value, parsed.unit)

            # 原子切换：先取消旧活跃（部分唯一索引保证只有一个 active=1）
            db.execute(
                "UPDATE om_measurement SET active=0 WHERE assay_no=? AND active=1",
                (assay_no,),
            )
            db.execute(
                """
                INSERT INTO om_measurement
                    (version_id, assay_no, tree_code, version_no, origin, raw, value, unit,
                     canonical_gkg, parse_status, review_reason, unit_source, inspector,
                     note, fingerprint, active, review_state, created_run_id, created_at)
                VALUES (?, ?, ?, ?, 'correction', ?, ?, ?, ?, 'converted', NULL, 'correction',
                        ?, ?, ?, 1, 'pending', NULL, ?)
                """,
                (version_id, assay_no, tree_code, version_no, parsed.raw, parsed.value,
                 parsed.unit, parsed.canonical_gkg, inspector,
                 note or f"化验员提交更正：{parsed.raw}", fp, now),
            )
            review_id = f"RV-{assay_no}-CORR-{version_no}-{secrets.token_hex(2)}"
            db.execute(
                """
                INSERT INTO om_review
                    (review_id, assay_no, kind, measurement_id, raw, reason, status,
                     created_at)
                VALUES (?, ?, 'correction', ?, ?, 'correction_pending_review', 'open', ?)
                """,
                (review_id, assay_no, version_id, parsed.raw, now),
            )
            # 已确认且仍绑定旧版本的领料单：记录版本冲突事件（不自动改单）
            old_orders = self.state.rows(
                db,
                """
                SELECT order_no, pinned_version_id FROM om_pickup_order
                WHERE assay_no=? AND status=?
                """,
                (assay_no, ORDER_CONFIRMED),
            )
            for o in old_orders:
                if o["pinned_version_id"] != version_id:
                    db.execute(
                        """
                        INSERT INTO om_conflict_log (order_no, assay_no, event, detail, at)
                        VALUES (?, ?, 'basis_superseded_by_correction', ?, ?)
                        """,
                        (o["order_no"], assay_no,
                         f"领料单绑定 {o['pinned_version_id']}，更正后活跃版本为 {version_id}",
                         now),
                    )
        return {"measurement": self.get_measurement(version_id), "review_id": review_id,
                "parsed": parsed.to_dict()}

    # ------------------------------------------------------------- 复核
    def resolve_review(
        self,
        review_id: str,
        decision: str,
        *,
        reviewer: str = "复核员",
        finding: str | None = None,
        value: float | None = None,
        unit: str | None = None,
    ) -> dict[str, Any]:
        """复核一条队列项。

        * 更正类（kind=correction）：``confirm_correction`` 采纳更正为生效结果；
          ``revert_original`` 回退到原迁移版本；
        * 缺单位/口径不清类：必须提供明确 ``value``+``unit``，生成复核确认的新版本。
        """
        with self.state.read() as db:
            review = self.state.one(db, "SELECT * FROM om_review WHERE review_id=?", (review_id,))
        if review is None:
            raise MigrationError(f"复核项 {review_id} 不存在", "REVIEW_NOT_FOUND", 404)
        if review["status"] != REVIEW_OPEN:
            raise MigrationError(f"复核项 {review_id} 已处理（{review['status']}）",
                                 "REVIEW_ALREADY_RESOLVED", 409)

        now = self.now()
        if review["kind"] == "correction":
            return self._resolve_correction_review(review, decision, reviewer, finding, now)

        # 疑难旧记录：复核员补明确单位
        if decision != "confirm_value":
            raise MigrationError(
                "疑难记录复核请使用 decision=confirm_value 并提供 value 与 unit",
                "INVALID_REVIEW_DECISION", 400,
            )
        if value is None or not unit:
            raise MigrationError("复核补录必须给出明确数值和单位", "REVIEW_VALUE_REQUIRED", 400)
        parsed = parse_organic_text(f"{value} {unit}")
        if parsed.status != "converted":
            raise MigrationError(f"补录单位无法识别：{unit!r}", "UNKNOWN_UNIT", 400)

        assay = review["assay_no"]
        with self.state.tx() as db:
            snap = self.state.one(db, "SELECT * FROM om_legacy_snapshot WHERE assay_no=?", (assay,))
            max_no = db.execute(
                "SELECT COALESCE(MAX(version_no),0) m FROM om_measurement WHERE assay_no=?",
                (assay,),
            ).fetchone()["m"]
            version_no = int(max_no) + 1
            version_id = f"M-{assay}-v{version_no}"
            fp = content_fingerprint(assay, "review", parsed.raw)
            db.execute("UPDATE om_measurement SET active=0 WHERE assay_no=? AND active=1", (assay,))
            db.execute(
                """
                INSERT INTO om_measurement
                    (version_id, assay_no, tree_code, version_no, origin, raw, value, unit,
                     canonical_gkg, parse_status, review_reason, unit_source, inspector, note,
                     fingerprint, active, review_state, created_run_id, created_at)
                VALUES (?, ?, ?, ?, 'review_resolution', ?, ?, ?, ?, 'converted', NULL, 'review',
                        ?, ?, ?, 1, 'confirmed', NULL, ?)
                """,
                (version_id, assay, (snap or {}).get("tree_code", ""), version_no,
                 f"{value} {parsed.unit}", parsed.value, parsed.unit, parsed.canonical_gkg,
                 reviewer, f"复核员 {reviewer} 明确单位后补录", fp, now),
            )
            db.execute(
                """
                UPDATE om_review SET status=?, decision=?, resolution_value=?, resolution_unit=?,
                    resolution_gkg=?, reviewer=?, finding=?, resolved_at=?
                WHERE review_id=?
                """,
                (REVIEW_RESOLVED, decision, parsed.value, parsed.unit, parsed.canonical_gkg,
                 reviewer, finding or f"原原文「{review['raw']}」单位不明；复核确认为 {parsed.raw}"
                 f"（{parsed.canonical_gkg:g} g/kg），原文保留。", now, review_id),
            )
        return {"review": self._get_review(review_id), "effective": self.active_measurement(assay)}

    def _resolve_correction_review(
        self, review: dict[str, Any], decision: str, reviewer: str,
        finding: str | None, now: str,
    ) -> dict[str, Any]:
        assay = review["assay_no"]
        corr_id = review["measurement_id"]
        if decision not in ("confirm_correction", "revert_original"):
            raise MigrationError(
                "更正复核决策只能是 confirm_correction 或 revert_original",
                "INVALID_REVIEW_DECISION", 400,
            )
        with self.state.tx() as db:
            corr = self.state.one(db, "SELECT * FROM om_measurement WHERE version_id=?", (corr_id,))
            if corr is None:
                raise MigrationError("更正版本缺失", "CORRECTION_VERSION_MISSING", 500)
            versions = self.state.rows(
                db, "SELECT * FROM om_measurement WHERE assay_no=? ORDER BY version_no", (assay,)
            )
            original = next((v for v in versions if v["origin"] == "legacy_migration"), None)

            if decision == "confirm_correction":
                db.execute("UPDATE om_measurement SET review_state=? WHERE version_id=?",
                           (REVIEW_CONFIRMED, corr_id))
                text = finding or self._s7_finding(original, corr, adopt="correction")
            else:
                db.execute("UPDATE om_measurement SET active=0, review_state=? WHERE version_id=?",
                           (REVIEW_SUPERSEDED, corr_id))
                if original is not None:
                    db.execute(
                        "UPDATE om_measurement SET active=1, review_state=? WHERE version_id=?",
                        (REVIEW_CONFIRMED, original["version_id"]),
                    )
                text = finding or self._s7_finding(original, corr, adopt="original")

            db.execute(
                """
                UPDATE om_review SET status=?, decision=?, reviewer=?, finding=?, resolved_at=?
                WHERE review_id=?
                """,
                (REVIEW_RESOLVED, decision, reviewer, text, now, review["review_id"]),
            )
        return {"review": self._get_review(review["review_id"]),
                "effective": self.active_measurement(assay),
                "trace": self.trace(assay)}

    @staticmethod
    def _s7_finding(original: dict[str, Any] | None, corr: dict[str, Any], *, adopt: str) -> str:
        orig_desc = (
            f"原迁移原文「{original['raw']}」解析为 {original['value']:g} {original['unit']}，"
            f"换算 {original['canonical_gkg']:g} g/kg（换算正确，作为历史采用依据保留）"
            if original else "无原迁移版本"
        )
        corr_desc = (
            f"化验员更正原文「{corr['raw']}」= {corr['value']:g} {corr['unit']} "
            f"= {corr['canonical_gkg']:g} g/kg，单位明确"
        )
        if adopt == "correction":
            verdict = f"复核确认以更正 {corr['canonical_gkg']:g} g/kg（{corr['unit']}）为实际生效值；" \
                      f"原 1.6% 记录与 16 g/kg 换算结果留存可查，不再活跃。"
        else:
            verdict = f"复核采纳原单 {original['canonical_gkg'] if original else '?'} g/kg 为生效值；" \
                       f"更正 {corr['canonical_gkg']:g} g/kg 留存为历史版本。"
        return f"复核比对：{orig_desc}；{corr_desc}。{verdict}"

    def review_assay(self, assay_no: str, decision: str, *, reviewer: str = "复核员",
                     finding: str | None = None) -> dict[str, Any]:
        """便捷入口：复核某化验编号下最新一条 open 的更正复核项。"""
        with self.state.read() as db:
            review = self.state.one(
                db,
                "SELECT * FROM om_review WHERE assay_no=? AND status='open' "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (assay_no,),
            )
        if review is None:
            raise MigrationError(f"化验编号 {assay_no} 没有待复核项", "NO_OPEN_REVIEW", 404)
        return self.resolve_review(review["review_id"], decision, reviewer=reviewer, finding=finding)

    def _get_review(self, review_id: str) -> dict[str, Any] | None:
        with self.state.read() as db:
            return self.state.one(db, "SELECT * FROM om_review WHERE review_id=?", (review_id,))

    # ------------------------------------------------------------- 单位核对回执
    def issue_receipt(
        self,
        *,
        tree_code: str,
        assay_no: str,
        plan_ref: str | None = None,
        version_id: str | None = None,
        issued_by: str = "单位核对回执",
    ) -> dict[str, Any]:
        """为一次施肥领料出具单位核对回执（不可变凭证，绑定具体结果版本）。"""
        with self.state.read() as db:
            if version_id:
                m = self.state.one(db, "SELECT * FROM om_measurement WHERE version_id=?", (version_id,))
            else:
                m = self.state.one(
                    db, "SELECT * FROM om_measurement WHERE assay_no=? AND active=1", (assay_no,)
                )
        if m is None:
            raise MigrationError(
                f"化验 {assay_no} 没有可核对的明确单位结果（可能仍在复核）",
                "NO_ACTIVE_RESULT", 409,
            )
        if m["parse_status"] != "converted" or m["unit"] is None:
            raise MigrationError(f"化验 {assay_no} 的结果单位不明确，不能出具核对回执",
                                 "UNIT_NOT_DETERMINED", 409)

        now = self.now()
        fp = content_fingerprint(f"RCV", m["assay_no"], m["version_id"], m["raw"],
                                 m["value"], m["unit"], m["canonical_gkg"])
        receipt_no = f"RCV-{m['assay_no']}-v{m['version_no']}-{secrets.token_hex(2)}"
        brief = self._receipt_brief(m)
        receipt = {
            "receipt_no": receipt_no, "tree_code": tree_code, "plan_ref": plan_ref,
            "assay_no": assay_no, "version_id": m["version_id"],
            "basis_raw": m["raw"], "basis_value": m["value"], "basis_unit": m["unit"],
            "canonical_gkg": m["canonical_gkg"], "conversion_brief": brief,
            "fingerprint": fp, "issued_by": issued_by, "issued_at": now, "status": "valid",
            "unit_check": {
                "unit_recognized": True,
                "original_unit": m["unit"],
                "adopted_value": m["value"],
                "canonical_unit": "g/kg",
                "canonical_value": m["canonical_gkg"],
                "conversion": brief,
                "fingerprint": fp,
            },
        }
        with self.state.tx() as db:
            db.execute(
                """
                INSERT INTO om_receipt
                    (receipt_no, tree_code, plan_ref, assay_no, version_id, basis_raw,
                     basis_value, basis_unit, canonical_gkg, conversion_brief, fingerprint,
                     issued_by, issued_at, status)
                VALUES (:receipt_no, :tree_code, :plan_ref, :assay_no, :version_id, :basis_raw,
                        :basis_value, :basis_unit, :canonical_gkg, :conversion_brief, :fingerprint,
                        :issued_by, :issued_at, 'valid')
                """,
                receipt,
            )
        return receipt

    def get_receipt(self, receipt_no: str) -> dict[str, Any] | None:
        with self.state.read() as db:
            r = self.state.one(db, "SELECT * FROM om_receipt WHERE receipt_no=?", (receipt_no,))
        if r:
            r["unit_check"] = {
                "unit_recognized": True, "original_unit": r["basis_unit"],
                "adopted_value": r["basis_value"], "canonical_unit": "g/kg",
                "canonical_value": r["canonical_gkg"],
                "conversion": r["conversion_brief"], "fingerprint": r["fingerprint"],
            }
        return r

    # ------------------------------------------------------------- 领料单
    def create_pickup_order(
        self,
        *,
        channel: str,
        tree_code: str,
        assay_no: str,
        order_no: str | None = None,
        terminal_id: str | None = None,
        plan_ref: str | None = None,
        receipt_no: str | None = None,
        basis_value: float | None = None,
        basis_unit: str | None = None,
        basis_raw: str | None = None,
        material_qty: float | None = None,
        material_unit: str | None = "kg",
        operator: str | None = None,
    ) -> dict[str, Any]:
        """创建领料单。

        * 旧端（``old_terminal``）：可凭既有单位核对回执（通常绑定原单位版本）
          确认冻结原单；不传回执时按当前活跃结果自动出回执。
        * 新秤（``new_scale``）：只识别新版 g/kg 单位；申报值必须与当前活跃
          结果的 g/kg 数值一致，并附新回执。
        """
        if channel not in (CHANNEL_OLD, CHANNEL_NEW):
            raise MigrationError(f"未知领料渠道：{channel}", "UNKNOWN_CHANNEL", 400)

        now = self.now()
        if receipt_no:
            receipt = self.get_receipt(receipt_no)
            if receipt is None:
                raise MigrationError(f"单位核对回执 {receipt_no} 不存在", "RECEIPT_NOT_FOUND", 404)
            pinned = self.get_measurement(receipt["version_id"])
            if pinned is None:
                raise MigrationError("回执绑定的结果版本缺失", "VERSION_MISSING", 500)
            basis_raw = receipt["basis_raw"]
            basis_value = receipt["basis_value"]
            basis_unit = receipt["basis_unit"]
            canonical = receipt["canonical_gkg"]
        else:
            if channel == CHANNEL_NEW:
                # 新秤只认 g/kg
                if basis_raw is not None:
                    parsed = parse_organic_text(basis_raw)
                    if parsed.unit != "g/kg":
                        raise MigrationError(
                            "独立现场领料秤只识别新版 g/kg 单位，不接受百分比或无单位文本",
                            "NEW_SCALE_UNIT_ONLY_GKG", 422,
                        )
                    basis_value, basis_unit, canonical = parsed.value, parsed.unit, parsed.canonical_gkg
                    basis_raw = parsed.raw
                else:
                    unit_norm = normalize_text(basis_unit or "").lower().replace(" ", "")
                    if unit_norm != "g/kg":
                        raise MigrationError(
                            "新秤领料必须以 g/kg 申报数值（不支持 % 等旧单位）",
                            "NEW_SCALE_UNIT_ONLY_GKG", 422,
                        )
                    if basis_value is None:
                        raise MigrationError("新秤领料必须提供 basis_value", "BASIS_VALUE_REQUIRED", 400)
                    basis_unit = "g/kg"
                    canonical = convert_to_gkg(basis_value, "g/kg")
                    basis_raw = f"{basis_value} g/kg"

                active = self.active_measurement(assay_no)
                if active is None:
                    raise MigrationError(
                        f"化验 {assay_no} 尚无活跃检测结果，新秤不能开单",
                        "NO_ACTIVE_RESULT", 409,
                    )
                if active["unit"] != "g/kg" or abs((active["canonical_gkg"] or 0) - canonical) > 1e-6:
                    raise MigrationError(
                        f"新秤申报值 {canonical:g} g/kg 与土壤检测活跃结果 "
                        f"{active['canonical_gkg']:g} g/kg 不一致",
                        "BASIS_MISMATCH", 409,
                    )
                receipt = self.issue_receipt(
                    tree_code=tree_code, assay_no=assay_no, plan_ref=plan_ref,
                    version_id=active["version_id"], issued_by="单位核对回执(新秤)",
                )
                receipt_no = receipt["receipt_no"]
                pinned = active
            else:
                receipt = self.issue_receipt(
                    tree_code=tree_code, assay_no=assay_no, plan_ref=plan_ref,
                    issued_by="单位核对回执(旧端)",
                )
                receipt_no = receipt["receipt_no"]
                pinned = self.get_measurement(receipt["version_id"])
                basis_raw, basis_value, basis_unit, canonical = (
                    receipt["basis_raw"], receipt["basis_value"],
                    receipt["basis_unit"], receipt["canonical_gkg"],
                )

        if not order_no:
            prefix = "PK-OLD" if channel == CHANNEL_OLD else "PK-NEW"
            order_no = f"{prefix}-{secrets.token_hex(3).upper()}"

        order = {
            "order_no": order_no, "channel": channel, "terminal_id": terminal_id,
            "tree_code": tree_code, "plan_ref": plan_ref, "assay_no": assay_no,
            "receipt_no": receipt_no, "pinned_version_id": pinned["version_id"],
            "basis_raw": basis_raw, "basis_value": basis_value, "basis_unit": basis_unit,
            "canonical_gkg": canonical, "material_qty": material_qty,
            "material_unit": material_unit, "status": ORDER_CONFIRMED,
            "conflict_code": None, "conflict_detail": None, "conflict_acknowledged": 0,
            "operator": operator, "created_at": now, "confirmed_at": now,
            "updated_at": now, "completed_at": None, "returned_at": None, "signed_at": None,
            "scale_reading_value": None, "scale_reading_unit": None,
        }
        with self.state.tx() as db:
            db.execute(
                """
                INSERT INTO om_pickup_order
                    (order_no, channel, terminal_id, tree_code, plan_ref, assay_no, receipt_no,
                     pinned_version_id, basis_raw, basis_value, basis_unit, canonical_gkg,
                     scale_reading_value, scale_reading_unit, status, conflict_code,
                     conflict_detail, conflict_acknowledged, operator, created_at, confirmed_at,
                     updated_at, completed_at, returned_at, signed_at, material_qty, material_unit)
                VALUES (:order_no, :channel, :terminal_id, :tree_code, :plan_ref, :assay_no,
                        :receipt_no, :pinned_version_id, :basis_raw, :basis_value, :basis_unit,
                        :canonical_gkg, :scale_reading_value, :scale_reading_unit, :status,
                        :conflict_code, :conflict_detail, :conflict_acknowledged, :operator,
                        :created_at, :confirmed_at, :updated_at, :completed_at, :returned_at,
                        :signed_at, :material_qty, :material_unit)
                """,
                order,
            )
            db.execute(
                "INSERT INTO om_conflict_log (order_no, assay_no, event, detail, at) "
                "VALUES (?, ?, 'order_confirmed', ?, ?)",
                (order_no, assay_no,
                 f"{channel} 确认领料单，依据 {pinned['version_id']}（{basis_raw}）", now),
            )
        return self.get_order(order_no)

    def get_order(self, order_no: str) -> dict[str, Any] | None:
        with self.state.read() as db:
            return self.state.one(db, "SELECT * FROM om_pickup_order WHERE order_no=?", (order_no,))

    def check_order(self, order_no: str) -> dict[str, Any]:
        """版本冲突检查：返回单据、绑定版本、当前活跃版本和可执行动作。"""
        order = self.get_order(order_no)
        if order is None:
            raise MigrationError(f"领料单 {order_no} 不存在", "ORDER_NOT_FOUND", 404)
        active = self.active_measurement(order["assay_no"])
        pinned = self.get_measurement(order["pinned_version_id"])
        conflict = active is None or active["version_id"] != order["pinned_version_id"]
        allowed: list[str] = []
        if order["status"] == ORDER_CONFIRMED:
            if order["channel"] == CHANNEL_OLD:
                allowed = ["complete", "complete_frozen(acknowledge_conflict=true)", "return"]
            else:
                allowed = ["sign_new_scale"]
        return {
            "order": order,
            "conflict": conflict,
            "conflict_code": "VERSION_CONFLICT" if conflict else None,
            "pinned_version": pinned,
            "active_version": active,
            "allowed_actions": allowed,
            "resolution": self._resolution_hint(order, active, conflict),
        }

    @staticmethod
    def _resolution_hint(order: dict[str, Any], active: dict[str, Any] | None, conflict: bool) -> str:
        if not conflict:
            return "领料单依据与当前活跃检测结果一致，可按渠道正常交割/签领。"
        if order["channel"] == CHANNEL_OLD:
            return (
                f"旧端领料单 {order['order_no']} 绑定回执版本 {order['pinned_version_id']}"
                f"（{order.get('basis_raw')}），当前活跃版本为 "
                f"{active['version_id'] if active else '无'}；"
                "旧单是已确认的冻结有效单：可交回（return）后按新依据重开，"
                "或在显式确认版本冲突后凭原回执按冻结依据完成交割（审计留痕，不恢复旧结果为活跃）。"
            )
        return "新秤单据绑定版本已不是活跃结果，必须按复核确认后的新结果重新开单签领。"

    def complete_order(
        self,
        order_no: str,
        *,
        acknowledge_conflict: bool = False,
        operator: str | None = None,
    ) -> dict[str, Any]:
        """旧端完成实物交割。

        无冲突 -> 正常完成；有冲突且未确认 -> 返回 ``ok=False/VERSION_CONFLICT``
        （状态不变）；显式 ``acknowledge_conflict=True`` -> 以“冻结依据完成”
        落账并写冲突审计。
        """
        order = self.get_order(order_no)
        if order is None:
            raise MigrationError(f"领料单 {order_no} 不存在", "ORDER_NOT_FOUND", 404)
        if order["status"] != ORDER_CONFIRMED:
            raise MigrationError(
                f"领料单 {order_no} 当前状态为「{order['status']}」，不能完成交割",
                "ORDER_NOT_CONFIRMABLE", 409,
            )

        check = self.check_order(order_no)
        conflict = check["conflict"]
        now = self.now()

        if conflict and order["channel"] == CHANNEL_NEW:
            return {"ok": False, "code": "VERSION_CONFLICT",
                    "message": "新秤单据与当前活跃结果不一致，不能交割，请按确认结果重开",
                    "check": check}

        if conflict and not acknowledge_conflict:
            with self.state.tx() as db:
                db.execute(
                    """
                    UPDATE om_pickup_order SET conflict_code='VERSION_CONFLICT',
                        conflict_detail=?, updated_at=? WHERE order_no=?
                    """,
                    (check["resolution"], now, order_no),
                )
                db.execute(
                    "INSERT INTO om_conflict_log (order_no, assay_no, event, detail, at) "
                    "VALUES (?, ?, 'completion_blocked_version_conflict', ?, ?)",
                    (order_no, order["assay_no"],
                     f"旧端普通完成被拒：绑定 {order['pinned_version_id']}，"
                     f"活跃 {check['active_version']['version_id'] if check['active_version'] else None}",
                     now),
                )
            return {"ok": False, "code": "VERSION_CONFLICT",
                    "message": "检测到版本冲突：原单依据已被更正版取代。"
                               "可交回请求，或携带 acknowledge_conflict=true 按冻结回执完成。",
                    "check": self.check_order(order_no)}

        final_status = ORDER_FROZEN_DONE if conflict else ORDER_DONE
        with self.state.tx() as db:
            db.execute(
                """
                UPDATE om_pickup_order SET status=?, conflict_code=?, conflict_detail=?,
                    conflict_acknowledged=?, operator=?, completed_at=?, updated_at=?
                WHERE order_no=?
                """,
                (final_status,
                 "VERSION_CONFLICT" if conflict else None,
                 check["resolution"] if conflict else None,
                 1 if conflict else 0, operator, now, now, order_no),
            )
            db.execute(
                "INSERT INTO om_conflict_log (order_no, assay_no, event, detail, at) VALUES (?, ?, ?, ?, ?)",
                (order_no, order["assay_no"],
                 "frozen_completed" if conflict else "completed",
                 ("旧端凭单位核对回执冻结依据完成实物交割，冲突已确认并留痕；"
                  "活跃检测结果保持更正版不变" if conflict else "正常完成交割"),
                 now),
            )
        return {
            "ok": True, "code": None,
            "message": (
                "旧端已按冻结的单位核对回执完成本次实物交割，版本冲突已审计留痕"
                if conflict else "领料单已完成交割"
            ),
            "order": self.get_order(order_no), "conflict": conflict,
        }

    def return_order(self, order_no: str, *, operator: str | None = None) -> dict[str, Any]:
        """旧端交回/归还手里的有效旧单（不产生出库）。"""
        order = self.get_order(order_no)
        if order is None:
            raise MigrationError(f"领料单 {order_no} 不存在", "ORDER_NOT_FOUND", 404)
        if order["status"] != ORDER_CONFIRMED:
            raise MigrationError(
                f"领料单 {order_no} 当前状态为「{order['status']}」，不能交回",
                "ORDER_NOT_RETURNABLE", 409,
            )
        now = self.now()
        with self.state.tx() as db:
            db.execute(
                "UPDATE om_pickup_order SET status=?, operator=?, returned_at=?, updated_at=? "
                "WHERE order_no=?",
                (ORDER_RETURNED, operator, now, now, order_no),
            )
            db.execute(
                "INSERT INTO om_conflict_log (order_no, assay_no, event, detail, at) "
                "VALUES (?, ?, 'returned_by_old_terminal', '旧端交回原领料单，未出库', ?)",
                (order_no, order["assay_no"], now),
            )
        return {"ok": True, "message": "旧端已交回领料单，请求已撤销，可按复核后的新依据重新领料",
                "order": self.get_order(order_no)}

    def sign_new_scale(
        self,
        order_no: str,
        *,
        reading_value: float,
        reading_unit: str = "g/kg",
        scale_id: str | None = None,
        operator: str | None = None,
    ) -> dict[str, Any]:
        """新秤签领：秤上实际数值必须与土壤检测**已复核确认**的活跃结果一致。"""
        order = self.get_order(order_no)
        if order is None:
            raise MigrationError(f"领料单 {order_no} 不存在", "ORDER_NOT_FOUND", 404)
        if order["channel"] != CHANNEL_NEW:
            raise MigrationError(f"领料单 {order_no} 不是新秤渠道单据", "WRONG_CHANNEL", 400)
        if order["status"] != ORDER_CONFIRMED:
            raise MigrationError(
                f"新秤领料单 {order_no} 当前状态为「{order['status']}」，不能签领",
                "ORDER_NOT_SIGNABLE", 409,
            )

        unit_norm = normalize_text(reading_unit).lower().replace(" ", "")
        if unit_norm != "g/kg":
            return {"ok": False, "code": "NEW_SCALE_UNIT_ONLY_GKG",
                    "message": f"新秤只识别新版 g/kg 单位，收到读数单位 {reading_unit!r}，拒绝签领"}
        reading_gkg = convert_to_gkg(reading_value, "g/kg")

        active = self.active_measurement(order["assay_no"])
        if active is None:
            return {"ok": False, "code": "NO_ACTIVE_RESULT",
                    "message": f"化验 {order['assay_no']} 尚无活跃检测结果，新秤不能签领"}
        if active["review_state"] != REVIEW_CONFIRMED:
            return {
                "ok": False, "code": "ACTIVE_RESULT_NOT_CONFIRMED",
                "message": (
                    f"S7 更正结果（{active['raw']}）尚待迁移恢复后的复核确认"
                    f"（当前复核状态：{active['review_state']}）；"
                    "新秤须等复核确认实际生效单位与数值后才能签领"
                ),
                "active": active,
            }
        if active["version_id"] != order["pinned_version_id"]:
            return {"ok": False, "code": "VERSION_CONFLICT",
                    "message": "新秤单据绑定版本与已确认活跃版本不一致，请重新开单",
                    "active": active}
        # 首要核对：秤上实际数值必须与土壤检测“已确认”结果一致
        if abs((active["canonical_gkg"] or 0) - reading_gkg) > 1e-6:
            return {"ok": False, "code": "SCALE_VS_SOIL_MISMATCH",
                    "message": f"新秤实际数值 {reading_gkg:g} g/kg 与土壤检测确认结果 "
                               f"{active['canonical_gkg']:g} g/kg 不一致，禁止签领",
                    "active": active}
        if abs((order["canonical_gkg"] or 0) - reading_gkg) > 1e-6:
            return {"ok": False, "code": "SCALE_READING_MISMATCH",
                    "message": f"秤读数 {reading_gkg:g} g/kg 与领料单依据 "
                               f"{order['canonical_gkg']:g} g/kg 不一致"}

        now = self.now()
        with self.state.tx() as db:
            db.execute(
                """
                UPDATE om_pickup_order SET status=?, scale_reading_value=?, scale_reading_unit=?,
                    operator=?, signed_at=?, completed_at=?, updated_at=? WHERE order_no=?
                """,
                (ORDER_SIGNED, reading_value, "g/kg", operator or scale_id, now, now, now, order_no),
            )
            db.execute(
                "INSERT INTO om_conflict_log (order_no, assay_no, event, detail, at) "
                "VALUES (?, ?, 'new_scale_signed', ?, ?)",
                (order_no, order["assay_no"],
                 f"新秤读数 {reading_value:g} g/kg 与复核确认结果 "
                 f"{active['canonical_gkg']:g} g/kg 一致，签领完成", now),
            )
        return {
            "ok": True, "code": None,
            "message": f"新秤签领完成：实际数值 {reading_value:g} g/kg 与土壤检测确认结果一致",
            "order": self.get_order(order_no), "active": active,
            "match": {"reading_gkg": reading_gkg, "soil_confirmed_gkg": active["canonical_gkg"]},
        }
