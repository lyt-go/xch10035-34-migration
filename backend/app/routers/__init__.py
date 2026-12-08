"""业务路由汇总：固定路径路由必须优先注册，避免被动态/{module}路由抢先匹配。"""
from __future__ import annotations

from app.routers import cross_module, om_migration, resource

ROUTERS = [cross_module, om_migration, resource]
