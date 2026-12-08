#!/usr/bin/env python3
"""生成（或重建）S7 迁移场景使用的旧版化验 SQLite。

用法：
    python3 scripts/build_legacy_db.py [输出路径]

默认输出 backend/data/legacy_soil.sqlite3。
"""
from __future__ import annotations

import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(BACKEND))

from app.migration import build_legacy_database  # noqa: E402


def main() -> int:
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else BACKEND / "data" / "legacy_soil.sqlite3"
    path = build_legacy_database(target)
    print(f"已创建旧版化验 SQLite：{path}")
    print("表 legacy_soil_tests 含 S1..S10，其中 S7 = TREE-0001 / 有机质 '1.6%'")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
