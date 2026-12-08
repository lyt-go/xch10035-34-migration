"""旧版化验 SQLite 的建库与读取。

真实场景里旧库是已经存在的文件（有机质含量以 TEXT 保存）。
这里提供两件事：

* :func:`build_legacy_database` 生成一份可复现的旧库样例，包含规约中的
  TREE-0001 / 化验 S7 = ``1.6%``，以及无单位、口径不清、已是 g/kg 等
  边界记录，供迁移引擎、脚本和测试使用；
* :class:`LegacySoilSource` 以只读方式打开任意旧库，按表结构约定读取。

旧库表结构（列名沿用旧系统风格，迁移层对缺列保持宽容）::

    CREATE TABLE legacy_soil_tests (
        assay_no       TEXT PRIMARY KEY,  -- 化验编号，如 S7
        tree_code      TEXT NOT NULL,     -- 古树编号
        organic_text   TEXT NOT NULL,     -- 有机质含量原文（文本）
        unit_hint      TEXT,               -- 旧系统单位列（可能为空/不可靠）
        caliber        TEXT,               -- 口径说明（干基/湿基等）
        inspector      TEXT,               -- 化验员
        tested_at      TEXT,               -- 化验日期
        row_order      INTEGER             -- 旧库中的处理顺序
    )
"""
from __future__ import annotations

from pathlib import Path
import sqlite3
from typing import Any

LEGACY_TABLE = "legacy_soil_tests"

# 场景样例数据。顺序即迁移批处理顺序；S7 是暂停点与更正主角。
LEGACY_ROWS: list[dict[str, Any]] = [
    {
        "assay_no": "S1", "tree_code": "TREE-0001", "organic_text": "4.8%",
        "unit_hint": None, "caliber": "干基", "inspector": "赵养护",
        "tested_at": "2026-04-10", "row_order": 1,
    },
    {
        "assay_no": "S2", "tree_code": "TREE-0002", "organic_text": "1.2%",
        "unit_hint": None, "caliber": "干基", "inspector": "赵养护",
        "tested_at": "2026-08-15", "row_order": 2,
    },
    {
        "assay_no": "S3", "tree_code": "TREE-0003", "organic_text": "0.8%",
        "unit_hint": None, "caliber": "干基", "inspector": "钱养护",
        "tested_at": "2026-09-10", "row_order": 3,
    },
    {
        "assay_no": "S4", "tree_code": "TREE-0004", "organic_text": "3.5%",
        "unit_hint": None, "caliber": "干基", "inspector": "赵养护",
        "tested_at": "2026-10-05", "row_order": 4,
    },
    {
        # 裸数字、无单位：必须保留原文转复核，不能默认成 %
        "assay_no": "S5", "tree_code": "TREE-0002", "organic_text": "1.5",
        "unit_hint": None, "caliber": "未注明", "inspector": "李化验",
        "tested_at": "2026-09-01", "row_order": 5,
    },
    {
        # 单位列明确写着 g/kg，但原文本身也是新单位文本：解析以原文为准
        "assay_no": "S6", "tree_code": "TREE-0001", "organic_text": "16 g/kg",
        "unit_hint": "g/kg", "caliber": "干基", "inspector": "赵养护",
        "tested_at": "2026-06-18", "row_order": 6,
    },
    {
        # ★ 规约主角：TREE-0001 的化验 S7 写有 1.6%（= 16 g/kg）
        "assay_no": "S7", "tree_code": "TREE-0001", "organic_text": "1.6%",
        "unit_hint": None, "caliber": "干基", "inspector": "周化验",
        "tested_at": "2026-11-20", "row_order": 7,
    },
    {
        # 口径冲突（湿基 vs 系统干基口径，原文自述口径不一致）：转复核
        "assay_no": "S8", "tree_code": "TREE-0003", "organic_text": "1.2%（湿基，口径不一致）",
        "unit_hint": None, "caliber": "湿基", "inspector": "钱养护",
        "tested_at": "2026-10-02", "row_order": 8,
    },
    {
        # 区间值，单位明确但数值不唯一：转复核
        "assay_no": "S9", "tree_code": "TREE-0002", "organic_text": "1.0-1.4%",
        "unit_hint": None, "caliber": "干基", "inspector": "李化验",
        "tested_at": "2026-10-12", "row_order": 9,
    },
    {
        # 已是新版 g/kg 文本的记录：必须原样识别为 20 g/kg，而非 20%
        "assay_no": "S10", "tree_code": "TREE-0004", "organic_text": "20 g/kg",
        "unit_hint": None, "caliber": "干基", "inspector": "赵养护",
        "tested_at": "2026-11-02", "row_order": 10,
    },
]

_CREATE_SQL = f"""
CREATE TABLE IF NOT EXISTS {LEGACY_TABLE} (
    assay_no     TEXT PRIMARY KEY,
    tree_code    TEXT NOT NULL,
    organic_text TEXT NOT NULL,
    unit_hint    TEXT,
    caliber      TEXT,
    inspector    TEXT,
    tested_at    TEXT,
    row_order    INTEGER
)
"""


def build_legacy_database(path: str | Path, rows: list[dict[str, Any]] | None = None) -> Path:
    """在 ``path`` 上创建（覆盖）旧版化验 SQLite 并写入样例数据。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    with sqlite3.connect(path) as db:
        db.execute(_CREATE_SQL)
        data = LEGACY_ROWS if rows is None else rows
        db.executemany(
            f"""
            INSERT INTO {LEGACY_TABLE}
                (assay_no, tree_code, organic_text, unit_hint, caliber,
                 inspector, tested_at, row_order)
            VALUES
                (:assay_no, :tree_code, :organic_text, :unit_hint, :caliber,
                 :inspector, :tested_at, :row_order)
            """,
            data,
        )
        db.commit()
    return path


class LegacySoilSource:
    """只读访问旧库；表/列缺失时抛出带指引的错误。"""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        if not self.path.exists():
            raise FileNotFoundError(f"旧版检测 SQLite 不存在：{self.path}")

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    def table_exists(self) -> bool:
        with self.connect() as db:
            row = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (LEGACY_TABLE,),
            ).fetchone()
        return row is not None

    def fetch_rows(self) -> list[dict[str, Any]]:
        """按 row_order（缺省按 assay_no）返回全部旧记录。"""
        with self.connect() as db:
            if not self.table_exists():
                raise RuntimeError(
                    f"旧库 {self.path} 中缺少表 {LEGACY_TABLE}；"
                    "可先用 scripts/build_legacy_db.py 生成样例旧库"
                )
            cols = {r[1] for r in db.execute(f"PRAGMA table_info({LEGACY_TABLE})")}
            order_col = "row_order" if "row_order" in cols else "assay_no"
            select_cols = [
                "assay_no", "tree_code", "organic_text",
                "unit_hint" if "unit_hint" in cols else "NULL AS unit_hint",
                "caliber" if "caliber" in cols else "NULL AS caliber",
                "inspector" if "inspector" in cols else "NULL AS inspector",
                "tested_at" if "tested_at" in cols else "NULL AS tested_at",
                order_col if order_col == "row_order" else "NULL AS row_order",
            ]
            rows = db.execute(
                f"SELECT {', '.join(select_cols)} FROM {LEGACY_TABLE} ORDER BY {order_col}"
            ).fetchall()
        return [dict(r) for r in rows]
