"""有机质迁移子系统的服务层入口。

路由与脚本统一从这里取引擎单例；测试可调用 :func:`configure_engine`
注入临时库上的引擎，避免触碰默认数据文件。
"""
from __future__ import annotations

from app.migration import OrganicMatterMigration, build_default_engine

_engine: OrganicMatterMigration | None = None


def get_om_engine() -> OrganicMatterMigration:
    global _engine
    if _engine is None:
        _engine = build_default_engine()
    return _engine


def configure_engine(engine: OrganicMatterMigration | None) -> None:
    """替换进程内引擎（测试隔离用）；传 None 恢复默认懒加载。"""
    global _engine
    _engine = engine


# 便于 `from app.services.om_migration import om_migration_service` 风格调用
class OmMigrationService:
    """对引擎的薄包装，方法与 :class:`OrganicMatterMigration` 一一对应。"""

    def __getattr__(self, name: str):
        return getattr(get_om_engine(), name)


om_migration_service = OmMigrationService()
