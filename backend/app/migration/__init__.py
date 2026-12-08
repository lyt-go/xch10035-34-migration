"""有机质含量文本迁移子系统。

把旧 SQLite 中以文本保存的有机质含量迁移为「数值 + 单位 + 原文」的新版检测格式，
并提供单位核对回执、旧端/新秤领料冲突裁决与可恢复的迁移检查点。

公共入口：

* :class:`OrganicMatterMigration` —— 领域引擎（路由、脚本、测试共用）；
* :func:`parse_organic_text` / :func:`convert_to_gkg` —— 纯解析换算；
* :func:`build_legacy_database` —— 生成 S7 场景旧库样例。
"""
from __future__ import annotations

import os
from pathlib import Path

from app.migration.engine import (
    CHANNEL_NEW,
    CHANNEL_OLD,
    MigrationError,
    OrganicMatterMigration,
)
from app.migration.legacy_fixture import LEGACY_ROWS, LegacySoilSource, build_legacy_database
from app.migration.units import (
    UNIT_FACTOR_TO_GKG,
    ParsedMeasurement,
    convert_to_gkg,
    normalize_text,
    parse_organic_text,
)

BACKEND_DIR = Path(__file__).resolve().parents[2]
DEFAULT_LEGACY_DB = BACKEND_DIR / "data" / "legacy_soil.sqlite3"
DEFAULT_STATE_DB = BACKEND_DIR / "runtime" / "om_migration.sqlite3"


def default_state_db() -> Path:
    """状态库默认位置：优先 ``OM_STATE_DB``，否则复用 ``WORKBENCH_DB``。"""
    env = os.environ.get("OM_STATE_DB")
    if env:
        return Path(env)
    workbench = os.environ.get("WORKBENCH_DB")
    if workbench:
        return Path(workbench)
    return DEFAULT_STATE_DB


def default_legacy_db() -> Path | None:
    env = os.environ.get("OM_LEGACY_DB")
    if env:
        return Path(env)
    return DEFAULT_LEGACY_DB


def build_default_engine() -> OrganicMatterMigration:
    """按环境变量构造单例引擎（供 HTTP 路由使用）。"""
    legacy = default_legacy_db()
    if legacy is not None and not legacy.exists():
        # 首次启动且样例旧库不存在时自动生成，保证 S7 场景开箱可跑。
        build_legacy_database(legacy)
    return OrganicMatterMigration(default_state_db(), legacy_db=legacy)


__all__ = [
    "OrganicMatterMigration",
    "MigrationError",
    "parse_organic_text",
    "convert_to_gkg",
    "normalize_text",
    "ParsedMeasurement",
    "UNIT_FACTOR_TO_GKG",
    "build_legacy_database",
    "LegacySoilSource",
    "LEGACY_ROWS",
    "CHANNEL_OLD",
    "CHANNEL_NEW",
    "build_default_engine",
    "default_state_db",
    "default_legacy_db",
    "BACKEND_DIR",
]
