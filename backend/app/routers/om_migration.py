"""有机质迁移与领料核对 HTTP 接口。

主路径前缀 ``/api/om-migration``，同时挂载 ``/api/migration`` 别名，
便于不同调用方（迁移脚本、旧端、新秤、复核台）接入。

业务失败沿用工作台约定：HTTP 200 + ``{"ok": false, "code": ...}``；
资源不存在/参数非法等硬错误返回对应 4xx。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.migration.engine import MigrationError
from app.services.om_migration import get_om_engine

router = APIRouter(prefix="/api", tags=["有机质迁移与单位核对"])


# ---------------------------------------------------------------- 请求模型
class StartMigrationPayload(BaseModel):
    pause_after: str | None = Field(default=None, description="处理完该化验编号后暂停，如 S7")
    run_id: str | None = None
    sync_source: bool = True


class CorrectionPayload(BaseModel):
    assay_no: str
    raw: str | None = Field(default=None, description="更正原文，如 '21 g/kg'")
    value: float | None = None
    unit: str | None = None
    inspector: str = "化验员"
    note: str | None = None


class ResolveReviewPayload(BaseModel):
    decision: str
    reviewer: str = "复核员"
    finding: str | None = None
    value: float | None = None
    unit: str | None = None


class AssayReviewPayload(BaseModel):
    decision: str  # confirm_correction | revert_original
    reviewer: str = "复核员"
    finding: str | None = None


class ReceiptPayload(BaseModel):
    tree_code: str
    assay_no: str
    plan_ref: str | None = None
    version_id: str | None = None
    issued_by: str = "单位核对回执"


class PickupOrderPayload(BaseModel):
    channel: str  # old_terminal | new_scale
    tree_code: str
    assay_no: str
    order_no: str | None = None
    terminal_id: str | None = None
    plan_ref: str | None = None
    receipt_no: str | None = None
    basis_value: float | None = None
    basis_unit: str | None = None
    basis_raw: str | None = None
    material_qty: float | None = None
    material_unit: str | None = "kg"
    operator: str | None = None


class CompleteOrderPayload(BaseModel):
    acknowledge_conflict: bool = False
    operator: str | None = None


class ReturnOrderPayload(BaseModel):
    operator: str | None = None


class NewScaleSignPayload(BaseModel):
    order_no: str
    reading_value: float
    reading_unit: str = "g/kg"
    scale_id: str | None = None
    operator: str | None = None


# ---------------------------------------------------------------- 工具
def engine():
    return get_om_engine()


def run_safely(fn, *args, **kwargs) -> dict[str, Any]:
    try:
        return fn(*args, **kwargs)
    except MigrationError as exc:
        raise HTTPException(
            status_code=exc.http_status,
            detail={"ok": False, "code": exc.code, "message": str(exc)},
        ) from exc


# ---------------------------------------------------------------- 迁移运行
@router.get("/om-migration/state")
@router.get("/migration/state")
def migration_state() -> dict[str, Any]:
    """迁移批次、检查点、活跃结果、复核与领料单总览。"""
    return run_safely(engine().migration_summary)


@router.get("/om-migration/rows")
@router.get("/migration/rows")
def migration_rows() -> dict[str, Any]:
    """旧库来源行与其迁移检查点状态。"""
    rows = run_safely(engine().list_rows)
    return {"items": rows, "total": len(rows)}


@router.post("/om-migration/start")
@router.post("/migration/start")
def start_migration(payload: StartMigrationPayload) -> dict[str, Any]:
    """启动/继续一批迁移；可在指定化验编号后优雅暂停（模拟中断点）。"""
    report = run_safely(
        engine().run_migration,
        pause_after=payload.pause_after or None,
        run_id=payload.run_id,
        sync_source=payload.sync_source,
    )
    return {"ok": True, "message": f"迁移批次 {report['run_id']} 状态：{report['status']}", **report}


@router.post("/om-migration/resume")
@router.post("/migration/resume")
def resume_migration() -> dict[str, Any]:
    """从暂停/中断处恢复；已转换行按检查点跳过，不重复解析换算。"""
    report = run_safely(engine().resume)
    return {"ok": True, "message": f"迁移恢复完成，批次状态：{report['status']}", **report}


@router.post("/om-migration/import-workbench-soil")
@router.post("/migration/import-workbench-soil")
def import_workbench_soil() -> dict[str, Any]:
    """把工作台 soil_test 模块中以文本保存的有机质含量纳入迁移流。"""
    count = run_safely(engine().import_workbench_soil_texts)
    return {"ok": True, "message": f"已纳入工作台土壤检测文本 {count} 条", "imported": count}


# ---------------------------------------------------------------- 追踪与复核
@router.get("/om-migration/assay/{assay_no}")
@router.get("/migration/assay/{assay_no}")
def assay_trace(assay_no: str) -> dict[str, Any]:
    """某化验编号的原文、版本链、复核、回执、领料与冲突全链路回查。"""
    trace = run_safely(engine().trace, assay_no)
    if trace["source"] is None and not trace["versions"]:
        raise HTTPException(status_code=404, detail={"ok": False, "code": "ASSAY_NOT_FOUND",
                                                    "message": f"化验编号 {assay_no} 不存在"})
    return trace


@router.post("/om-migration/corrections")
@router.post("/migration/corrections")
def submit_correction(payload: CorrectionPayload) -> dict[str, Any]:
    """化验员提交单位明确的更正（如 S7 的 21 g/kg），原子切换唯一活跃版本。"""
    result = run_safely(
        engine().submit_correction,
        payload.assay_no,
        raw=payload.raw,
        value=payload.value,
        unit=payload.unit,
        inspector=payload.inspector,
        note=payload.note,
    )
    return {"ok": True, "message": f"更正已录入并成为 {payload.assay_no} 的唯一活跃结果（待复核）", **result}


@router.get("/om-migration/reviews")
@router.get("/migration/reviews")
def review_queue(status: str = "open") -> dict[str, Any]:
    items = run_safely(engine().list_reviews, status)
    return {"items": items, "total": len(items)}


@router.post("/om-migration/reviews/{review_id}/resolve")
@router.post("/migration/reviews/{review_id}/resolve")
def resolve_review(review_id: str, payload: ResolveReviewPayload) -> dict[str, Any]:
    result = run_safely(
        engine().resolve_review,
        review_id,
        payload.decision,
        reviewer=payload.reviewer,
        finding=payload.finding,
        value=payload.value,
        unit=payload.unit,
    )
    return {"ok": True, "message": "复核已处理", **result}


@router.post("/om-migration/assay/{assay_no}/review")
@router.post("/migration/assay/{assay_no}/review")
def review_assay(assay_no: str, payload: AssayReviewPayload) -> dict[str, Any]:
    """复核某化验的最新更正项：confirm_correction / revert_original。"""
    result = run_safely(
        engine().review_assay,
        assay_no,
        payload.decision,
        reviewer=payload.reviewer,
        finding=payload.finding,
    )
    return {"ok": True, "message": f"{assay_no} 复核结论：{payload.decision}", **result}


# ---------------------------------------------------------------- 单位核对回执
@router.post("/om-migration/receipts")
@router.post("/migration/receipts")
def issue_receipt(payload: ReceiptPayload) -> dict[str, Any]:
    receipt = run_safely(
        engine().issue_receipt,
        tree_code=payload.tree_code,
        assay_no=payload.assay_no,
        plan_ref=payload.plan_ref,
        version_id=payload.version_id,
        issued_by=payload.issued_by,
    )
    return {"ok": True, "message": "单位核对回执已出具", "receipt": receipt}


@router.get("/om-migration/receipts/{receipt_no}")
@router.get("/migration/receipts/{receipt_no}")
def get_receipt(receipt_no: str) -> dict[str, Any]:
    receipt = run_safely(engine().get_receipt, receipt_no)
    if receipt is None:
        raise HTTPException(status_code=404, detail={"ok": False, "code": "RECEIPT_NOT_FOUND",
                                                    "message": f"回执 {receipt_no} 不存在"})
    return {"ok": True, "receipt": receipt}


# ---------------------------------------------------------------- 领料单与双端
@router.post("/om-migration/pickup-orders")
@router.post("/migration/pickup-orders")
def create_pickup_order(payload: PickupOrderPayload) -> dict[str, Any]:
    order = run_safely(
        engine().create_pickup_order,
        channel=payload.channel,
        tree_code=payload.tree_code,
        assay_no=payload.assay_no,
        order_no=payload.order_no,
        terminal_id=payload.terminal_id,
        plan_ref=payload.plan_ref,
        receipt_no=payload.receipt_no,
        basis_value=payload.basis_value,
        basis_unit=payload.basis_unit,
        basis_raw=payload.basis_raw,
        material_qty=payload.material_qty,
        material_unit=payload.material_unit,
        operator=payload.operator,
    )
    return {"ok": True, "message": f"领料单 {order['order_no']} 已由{('旧端' if payload.channel == 'old_terminal' else '新秤')}确认",
            "order": order}


@router.get("/om-migration/pickup-orders/{order_no}")
@router.get("/migration/pickup-orders/{order_no}")
def get_pickup_order(order_no: str) -> dict[str, Any]:
    order = run_safely(engine().get_order, order_no)
    if order is None:
        raise HTTPException(status_code=404, detail={"ok": False, "code": "ORDER_NOT_FOUND",
                                                    "message": f"领料单 {order_no} 不存在"})
    return {"ok": True, "order": order}


@router.post("/om-migration/pickup-orders/{order_no}/check")
@router.post("/migration/pickup-orders/{order_no}/check")
def check_pickup_order(order_no: str) -> dict[str, Any]:
    return {"ok": True, **run_safely(engine().check_order, order_no)}


@router.post("/om-migration/pickup-orders/{order_no}/complete")
@router.post("/migration/pickup-orders/{order_no}/complete")
def complete_pickup_order(order_no: str, payload: CompleteOrderPayload) -> dict[str, Any]:
    result = run_safely(
        engine().complete_order,
        order_no,
        acknowledge_conflict=payload.acknowledge_conflict,
        operator=payload.operator,
    )
    return result


@router.post("/om-migration/pickup-orders/{order_no}/return")
@router.post("/migration/pickup-orders/{order_no}/return")
def return_pickup_order(order_no: str, payload: ReturnOrderPayload) -> dict[str, Any]:
    return run_safely(engine().return_order, order_no, operator=payload.operator)


@router.post("/om-migration/new-scale/sign")
@router.post("/migration/new-scale/sign")
def new_scale_sign(payload: NewScaleSignPayload) -> dict[str, Any]:
    return run_safely(
        engine().sign_new_scale,
        payload.order_no,
        reading_value=payload.reading_value,
        reading_unit=payload.reading_unit,
        scale_id=payload.scale_id,
        operator=payload.operator,
    )
