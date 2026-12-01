"""FastAPI service: shim allocation for exhibition-stand feet.

Run via Docker Compose (see docker-compose.yml) or locally:

    uvicorn app.main:app --reload
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import Depends, FastAPI, HTTPException, Path, Query, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from . import solver
from .db import get_db, init_db
from .models import (
    Foot,
    HeightRecord,
    SheetLine,
    ShimSheet,
    ShimType,
    StockCount,
    StockCountEvent,
    TighteningRecord,
    utcnow,
)
from .schemas import (
    DeletedOut,
    FootCreate,
    FootDetailOut,
    FootOut,
    HeightCorrection,
    HeightRecordOut,
    SheetLineOut,
    SheetSummaryOut,
    ShimSheetOut,
    ShimTypeCreate,
    ShimTypeOut,
    ShimTypeUpdate,
    StackPieceOut,
    StockCountCreate,
    StockCountOut,
    StockCountRoundSubmit,
    StockCountSummaryOut,
    TighteningRecordOut,
    TighteningUpdate,
)

MAX_SHIM_TYPES = 4


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="展台调平配垫服务",
    summary="为展台板脚配垫：少返工、少用片；保留实装记录。",
    description=(
        "尺寸一律以**十分之一毫米**（0.1 mm）为单位。\n\n"
        "典型流程：\n"
        "1. 登记 2～6 个板脚的未垫高度（`POST /feet`）\n"
        "2. 登记至多 4 种垫片及其总片数（`POST /shim-types`）\n"
        "3. 需要时登记已拧紧的脚与实际叠法（`POST /feet/{id}/tightening`）\n"
        "4. 开配垫单（`POST /sheets`）——每脚最多两片，垫后同高，"
        "各厚度用量不超过总片数；先少返工，再少用片\n"
        "5. 发现未垫高度记错时更正（`POST /feet/{id}/height-correction`），"
        "再开单即可得到返工单\n"
        "6. 盘点某型号垫片：开盘点单（`POST /stock-counts`）→ 交第一轮散片数 → "
        "交第二轮 → 结盘列出两轮共同实存数与账面的差额\n\n"
        "开单只生成建议，不会改动实装记录；无解时也照常留单并说明原因。"
        "盘点期间照常登记实装，每次只开一张盘点单。"
    ),
    lifespan=lifespan,
)


# ------------------------------------------------------------------ helpers


@app.get("/health", tags=["运维"])
def health():
    """存活探针。"""
    return {"status": "ok"}


def _get_or_404(db: Session, model, obj_id: int, what: str):
    obj = db.get(model, obj_id)
    if obj is None:
        raise HTTPException(status_code=404, detail=f"{what} {obj_id} 不存在")
    return obj


def _check_labels_free(db: Session, label: str, exclude_id: int | None = None) -> None:
    stmt = select(ShimType).where(ShimType.label == label)
    existing = db.scalar(stmt)
    if existing is not None and existing.id != exclude_id:
        raise HTTPException(status_code=409, detail=f"垫片型号名称 {label!r} 已存在")


def _check_thickness_free(
    db: Session, thickness: int, exclude_id: int | None = None
) -> None:
    existing = db.scalar(
        select(ShimType).where(ShimType.thickness_dmm == thickness)
    )
    if existing is not None and existing.id != exclude_id:
        raise HTTPException(
            status_code=409,
            detail=f"厚度 {thickness}（十分之一毫米）已登记为 {existing.label!r}",
        )


def _check_foot_labels_free(db: Session, label: str) -> None:
    if db.scalar(select(Foot).where(Foot.label == label)) is not None:
        raise HTTPException(status_code=409, detail=f"板脚名称 {label!r} 已存在")


def _validate_stack_ids(db: Session, stack: list[int]) -> None:
    if not stack:
        return
    ids = set(stack)
    found = set(db.scalars(select(ShimType.id).where(ShimType.id.in_(ids))))
    missing = sorted(ids - found)
    if missing:
        raise HTTPException(
            status_code=422,
            detail=f"实际叠法引用了不存在的垫片型号 id: {missing}",
        )


def _foot_spec(foot: Foot) -> solver.FootSpec:
    return solver.FootSpec(
        id=foot.id,
        label=foot.label,
        unshimmed_height_dmm=foot.unshimmed_height_dmm,
        tightened=foot.tightened,
        actual_stack=tuple(sorted(foot.actual_stack or [])),
    )


def _shim_specs(db: Session) -> tuple[solver.ShimTypeSpec, ...]:
    shims = db.scalars(select(ShimType).order_by(ShimType.id)).all()
    return tuple(
        solver.ShimTypeSpec(
            id=s.id,
            label=s.label,
            thickness_dmm=s.thickness_dmm,
            total_pieces=s.total_pieces,
        )
        for s in shims
    )


def _as_utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _decorate_sheet(sheet: ShimSheet) -> dict:
    """Turn a stored sheet into the response dict with per-line detail."""
    types = {int(t["id"]): t for t in sheet.shim_types}
    lines = []
    rework_feet = []
    for line in sheet.lines:
        detail = [
            StackPieceOut(
                shim_type_id=type_id,
                label=types.get(type_id, {}).get("label", f"#{type_id}"),
                thickness_dmm=types.get(type_id, {}).get("thickness_dmm", 0),
            )
            for type_id in line.stack
        ]
        if line.rework:
            rework_feet.append(line.foot_label)
        lines.append(SheetLineOut(
            id=line.id,
            foot_id=line.foot_id,
            foot_label=line.foot_label,
            tightened=line.tightened,
            actual_stack=list(line.actual_stack or []),
            required_add_dmm=line.required_add_dmm,
            stack=list(line.stack or []),
            stack_detail=detail,
            rework=line.rework,
        ))
    return {
        "id": sheet.id,
        "created_at": _as_utc(sheet.created_at),
        "feasible": sheet.feasible,
        "reason": sheet.reason,
        "target_height_dmm": sheet.target_height_dmm,
        "rework_count": sheet.rework_count,
        "rework_feet": rework_feet,
        "total_pieces": sheet.total_pieces,
        "candidate_heights_dmm": list(sheet.candidate_heights_dmm or []),
        "shim_types": list(sheet.shim_types or []),
        "usage": dict(sheet.usage or {}),
        "kept_usage": dict(sheet.kept_usage or {}),
        "new_usage": dict(sheet.new_usage or {}),
        "foot_states": list(sheet.foot_states or []),
        "lines": [line.model_dump() for line in lines],
    }


def _load_sheet(db: Session, sheet_id: int) -> dict:
    sheet = db.scalar(
        select(ShimSheet)
        .where(ShimSheet.id == sheet_id)
        .options(selectinload(ShimSheet.lines))
    )
    if sheet is None:
        raise HTTPException(status_code=404, detail=f"配垫单 {sheet_id} 不存在")
    return _decorate_sheet(sheet)


# ----------------------------------------------------------- stock counting


def _in_use_pieces(db: Session, shim_type_id: int) -> int:
    """Pieces of one shim type currently installed on tightened feet."""
    feet = db.scalars(select(Foot).where(Foot.tightened.is_(True))).all()
    return sum((foot.actual_stack or []).count(shim_type_id) for foot in feet)


def _open_stock_count(db: Session) -> StockCount | None:
    """The single in-progress stock count sheet, if any."""
    return db.scalar(
        select(StockCount)
        .where(StockCount.status.in_(["round1", "round2"]))
        .order_by(StockCount.id.desc())
    )


def _record_count_event(db: Session, kind: str, detail: str) -> None:
    """Checkpoint the in-use pieces on the open stock count, if any.

    Called after a committed tightening submission or foot deletion; the
    caller must flush first so the in-use count reflects the operation.
    """
    sheet = _open_stock_count(db)
    if sheet is None:
        return
    db.add(
        StockCountEvent(
            count_id=sheet.id,
            round=1 if sheet.status == "round1" else 2,
            kind=kind,
            detail=detail,
            in_use=_in_use_pieces(db, sheet.shim_type_id),
        )
    )


def _round_candidates(
    loose: int, start_in_use: int, events: list[StockCountEvent]
) -> list[int]:
    """Possible actual totals for one round.

    The loose pieces were counted at some unknown moment of the round, so the
    in-use figure at that moment may be the round-start value or the value
    after any committed stock movement of the round.
    """
    checkpoints = [start_in_use, *(event.in_use for event in events)]
    return sorted({loose + in_use for in_use in checkpoints})


def _event_dict(event: StockCountEvent) -> dict:
    return {
        "id": event.id,
        "round": event.round,
        "kind": event.kind,
        "detail": event.detail,
        "in_use": event.in_use,
        "created_at": _as_utc(event.created_at),
    }


def _round_dict(
    round_no: int,
    start_in_use: int | None,
    loose: int | None,
    candidates: list[int],
    submitted_at: datetime | None,
    events: list[StockCountEvent],
) -> dict:
    return {
        "round": round_no,
        "start_in_use": start_in_use,
        "loose_count": loose,
        "candidates": list(candidates or []),
        "submitted_at": _as_utc(submitted_at) if submitted_at else None,
        "events": [_event_dict(e) for e in events],
    }


def _decorate_count(sheet: StockCount) -> dict:
    events_by_round: dict[int, list[StockCountEvent]] = {1: [], 2: []}
    for event in sheet.events:
        events_by_round.setdefault(event.round, []).append(event)
    rounds = [
        _round_dict(
            1,
            sheet.round1_start_in_use,
            sheet.round1_loose,
            sheet.round1_candidates,
            sheet.round1_submitted_at,
            events_by_round.get(1, []),
        )
    ]
    if sheet.round2_start_in_use is not None:
        rounds.append(
            _round_dict(
                2,
                sheet.round2_start_in_use,
                sheet.round2_loose,
                sheet.round2_candidates,
                sheet.round2_submitted_at,
                events_by_round.get(2, []),
            )
        )
    message = None
    if sheet.status == "closed":
        if sheet.result == "recount":
            message = "两轮没有共同的实存数，请重新盘点"
        else:
            message = f"盘点完成：两轮共有 {len(sheet.common or [])} 个可能的实存数"
    return {
        "id": sheet.id,
        "shim_type_id": sheet.shim_type_id,
        "shim_label": sheet.shim_label,
        "thickness_dmm": sheet.thickness_dmm,
        "book_total": sheet.book_total,
        "status": sheet.status,
        "result": sheet.result,
        "message": message,
        "rounds": rounds,
        "common": list(sheet.common or []),
        "created_at": _as_utc(sheet.created_at),
        "closed_at": _as_utc(sheet.closed_at) if sheet.closed_at else None,
    }


def _load_count(db: Session, count_id: int) -> dict:
    sheet = db.scalar(
        select(StockCount)
        .where(StockCount.id == count_id)
        .options(selectinload(StockCount.events))
    )
    if sheet is None:
        raise HTTPException(status_code=404, detail=f"盘点单 {count_id} 不存在")
    return _decorate_count(sheet)


# --------------------------------------------------------------- shim types


@app.post(
    "/shim-types",
    response_model=ShimTypeOut,
    status_code=status.HTTP_201_CREATED,
    tags=["垫片"],
)
def create_shim_type(payload: ShimTypeCreate, db: Session = Depends(get_db)):
    """登记一种垫片。至多 4 种。"""
    existing_count = db.scalar(select(func.count()).select_from(ShimType)) or 0
    if existing_count >= MAX_SHIM_TYPES:
        raise HTTPException(
            status_code=409, detail=f"垫片型号至多 {MAX_SHIM_TYPES} 种"
        )
    _check_labels_free(db, payload.label)
    _check_thickness_free(db, payload.thickness_dmm)
    shim = ShimType(
        label=payload.label,
        thickness_dmm=payload.thickness_dmm,
        total_pieces=payload.total_pieces,
    )
    db.add(shim)
    db.commit()
    db.refresh(shim)
    return shim


@app.get("/shim-types", response_model=list[ShimTypeOut], tags=["垫片"])
def list_shim_types(db: Session = Depends(get_db)):
    """列出全部垫片型号。"""
    return db.scalars(select(ShimType).order_by(ShimType.id)).all()


@app.patch("/shim-types/{shim_id}", response_model=ShimTypeOut, tags=["垫片"])
def update_shim_type(
    shim_id: int, payload: ShimTypeUpdate, db: Session = Depends(get_db)
):
    """更正垫片厚度或总片数。"""
    shim = _get_or_404(db, ShimType, shim_id, "垫片型号")
    if payload.label is not None:
        _check_labels_free(db, payload.label, exclude_id=shim.id)
        shim.label = payload.label
    if payload.thickness_dmm is not None:
        _check_thickness_free(db, payload.thickness_dmm, exclude_id=shim.id)
        shim.thickness_dmm = payload.thickness_dmm
    if payload.total_pieces is not None:
        shim.total_pieces = payload.total_pieces
    db.commit()
    db.refresh(shim)
    return shim


@app.delete(
    "/shim-types/{shim_id}",
    response_model=DeletedOut,
    tags=["垫片"],
)
def delete_shim_type(shim_id: int, db: Session = Depends(get_db)):
    """删除一种垫片（其历史单据快照不受影响）。盘点中的型号须先结盘。"""
    shim = _get_or_404(db, ShimType, shim_id, "垫片型号")
    open_count = _open_stock_count(db)
    if open_count is not None and open_count.shim_type_id == shim.id:
        raise HTTPException(
            status_code=409,
            detail=(
                f"垫片型号 {shim.label!r} 正在盘点（盘点单 {open_count.id}），"
                "结盘后才能删除"
            ),
        )
    db.delete(shim)
    db.commit()
    return DeletedOut()


# --------------------------------------------------------------------- feet


@app.post(
    "/feet",
    response_model=FootOut,
    status_code=status.HTTP_201_CREATED,
    tags=["板脚"],
)
def create_foot(payload: FootCreate, db: Session = Depends(get_db)):
    """登记一个板脚及其未垫高度。总脚数 2～6。"""
    foot_count = db.scalar(select(func.count()).select_from(Foot)) or 0
    if foot_count >= 6:
        raise HTTPException(status_code=409, detail="板脚至多 6 个")
    _check_foot_labels_free(db, payload.label)
    foot = Foot(label=payload.label, unshimmed_height_dmm=payload.unshimmed_height_dmm)
    db.add(foot)
    db.flush()
    db.add(HeightRecord(foot_id=foot.id, height_dmm=payload.unshimmed_height_dmm))
    db.commit()
    db.refresh(foot)
    return foot


@app.get("/feet", response_model=list[FootOut], tags=["板脚"])
def list_feet(db: Session = Depends(get_db)):
    """列出全部板脚的最新状态。"""
    return db.scalars(select(Foot).order_by(Foot.id)).all()


@app.get("/feet/{foot_id}", response_model=FootDetailOut, tags=["板脚"])
def get_foot(foot_id: int, db: Session = Depends(get_db)):
    """查看一个板脚及其高度、紧固历史（最新在前）。"""
    foot = db.scalar(
        select(Foot)
        .where(Foot.id == foot_id)
        .options(
            selectinload(Foot.height_records),
            selectinload(Foot.tightening_records),
        )
    )
    if foot is None:
        raise HTTPException(status_code=404, detail=f"板脚 {foot_id} 不存在")
    foot.height_records.sort(key=lambda r: (r.recorded_at, r.id), reverse=True)
    foot.tightening_records.sort(key=lambda r: (r.recorded_at, r.id), reverse=True)
    return foot


@app.delete("/feet/{foot_id}", response_model=DeletedOut, tags=["板脚"])
def delete_foot(foot_id: int, db: Session = Depends(get_db)):
    """删除一个板脚（历史单据保留快照）；实装垫片视为归还盒中。"""
    foot = _get_or_404(db, Foot, foot_id, "板脚")
    label = foot.label
    db.delete(foot)
    db.flush()
    _record_count_event(db, "foot_deleted", f"脚 {label} 被删除，实装垫片归还盒中")
    db.commit()
    return DeletedOut()


@app.post(
    "/feet/{foot_id}/height-correction",
    response_model=FootOut,
    tags=["板脚"],
)
def correct_height(
    foot_id: int, payload: HeightCorrection, db: Session = Depends(get_db)
):
    """更正未垫高度：更新最新状态并追加一条高度记录。"""
    foot = _get_or_404(db, Foot, foot_id, "板脚")
    foot.unshimmed_height_dmm = payload.unshimmed_height_dmm
    foot.updated_at = utcnow()
    db.add(HeightRecord(foot_id=foot.id, height_dmm=payload.unshimmed_height_dmm))
    db.commit()
    db.refresh(foot)
    return foot


@app.post(
    "/feet/{foot_id}/tightening",
    response_model=FootOut,
    tags=["板脚"],
)
def record_tightening(
    foot_id: int, payload: TighteningUpdate, db: Session = Depends(get_db)
):
    """登记脚已拧紧及实际叠法；也可传 tightened=false 撤销紧固。"""
    foot = _get_or_404(db, Foot, foot_id, "板脚")
    _validate_stack_ids(db, payload.actual_stack)
    if not payload.tightened and payload.actual_stack:
        raise HTTPException(
            status_code=422, detail="未拧紧的脚不应登记实际叠法"
        )
    foot.tightened = payload.tightened
    foot.actual_stack = sorted(payload.actual_stack)
    foot.updated_at = utcnow()
    db.add(
        TighteningRecord(
            foot_id=foot.id,
            tightened=payload.tightened,
            actual_stack=sorted(payload.actual_stack),
        )
    )
    db.flush()
    if payload.tightened:
        detail = f"脚 {foot.label} 提交实装叠法 {sorted(payload.actual_stack)}"
    else:
        detail = f"脚 {foot.label} 撤销紧固，垫片归还盒中"
    _record_count_event(db, "tightening", detail)
    db.commit()
    db.refresh(foot)
    return foot


@app.get(
    "/feet/{foot_id}/records",
    tags=["板脚"],
)
def list_records(foot_id: int, db: Session = Depends(get_db)):
    """按时间倒序列出一个脚的更正与紧固记录。"""
    foot = _get_or_404(db, Foot, foot_id, "板脚")
    heights = db.scalars(
        select(HeightRecord)
        .where(HeightRecord.foot_id == foot.id)
        .order_by(HeightRecord.recorded_at.desc(), HeightRecord.id.desc())
    ).all()
    tightenings = db.scalars(
        select(TighteningRecord)
        .where(TighteningRecord.foot_id == foot.id)
        .order_by(TighteningRecord.recorded_at.desc(), TighteningRecord.id.desc())
    ).all()
    return {
        "foot_id": foot.id,
        "foot_label": foot.label,
        "height_records": [HeightRecordOut.model_validate(r) for r in heights],
        "tightening_records": [
            TighteningRecordOut.model_validate(r) for r in tightenings
        ],
    }


# ------------------------------------------------------------------- sheets


@app.post(
    "/sheets",
    response_model=ShimSheetOut,
    status_code=status.HTTP_201_CREATED,
    tags=["配垫单"],
)
def create_sheet(db: Session = Depends(get_db)):
    """按最新记录开一张配垫单。

    * 每脚至多两片，垫后同高，各厚度用量不超过总片数
    * 目标：先尽量减少返工脚数，再尽量减少垫片总片数
    * 保留原叠法的紧固脚继续占用其已实装垫片
    * 只出建议，不改实装记录；无解时同样保留单据并说明原因
    """
    feet = db.scalars(select(Foot).order_by(Foot.id)).all()
    shims = _shim_specs(db)

    sheet = ShimSheet(
        feasible=False,
        shim_types=[
            {
                "id": s.id,
                "label": s.label,
                "thickness_dmm": s.thickness_dmm,
                "total_pieces": s.total_pieces,
            }
            for s in shims
        ],
        foot_states=[
            {
                "foot_id": f.id,
                "label": f.label,
                "unshimmed_height_dmm": f.unshimmed_height_dmm,
                "tightened": f.tightened,
                "actual_stack": list(f.actual_stack or []),
            }
            for f in feet
        ],
    )

    reason: str | None = None
    if len(feet) < 2 or len(feet) > 6:
        reason = f"板脚数量须为 2～6 个，当前 {len(feet)} 个"
        candidate_heights: tuple[int, ...] = ()
        outcome: solver.SolveOutcome | None = None
    else:
        try:
            outcome = solver.solve([_foot_spec(f) for f in feet], shims)
        except ValueError as exc:  # malformed stored data should not 500
            outcome = None
            reason = f"数据不完整，无法配垫：{exc}"
        candidate_heights = outcome.candidate_heights_dmm if outcome else ()
        if outcome is not None and outcome.plan is None:
            reason = outcome.reason

    label_by_id = {s.id: s.label for s in shims}
    if outcome is not None and outcome.plan is not None:
        plan = outcome.plan
        sheet.feasible = True
        sheet.target_height_dmm = plan.target_height_dmm
        sheet.rework_count = plan.rework_count
        sheet.total_pieces = plan.total_pieces
        sheet.usage = {label_by_id[k]: v for k, v in plan.usage.items()}
        sheet.kept_usage = {label_by_id[k]: v for k, v in plan.kept_usage.items()}
        sheet.new_usage = {label_by_id[k]: v for k, v in plan.new_usage.items()}
        by_id = {f.id: f for f in feet}
        for foot_plan in plan.feet:
            foot = by_id[foot_plan.foot_id]
            sheet.lines.append(
                SheetLine(
                    foot_id=foot.id,
                    foot_label=foot.label,
                    tightened=foot.tightened,
                    actual_stack=list(foot.actual_stack or []),
                    required_add_dmm=foot_plan.required_add_dmm,
                    stack=list(foot_plan.stack),
                    rework=foot_plan.rework,
                )
            )
    else:
        sheet.feasible = False
        sheet.rework_count = 0
        sheet.total_pieces = 0
        sheet.usage = {}
        sheet.kept_usage = {}
        sheet.new_usage = {}
        # Even with no solution, keep one line per current foot so the
        # tightened/actual records remain visible on the sheet.
        for foot in feet:
            sheet.lines.append(
                SheetLine(
                    foot_id=foot.id,
                    foot_label=foot.label,
                    tightened=foot.tightened,
                    actual_stack=list(foot.actual_stack or []),
                    required_add_dmm=None,  # no suggestion was possible
                    stack=[],
                    rework=False,
                )
            )
    sheet.reason = reason
    sheet.candidate_heights_dmm = list(candidate_heights)
    db.add(sheet)
    db.commit()
    return _load_sheet(db, sheet.id)


@app.get("/sheets", response_model=list[SheetSummaryOut], tags=["配垫单"])
def list_sheets(
    limit: int = Query(50, ge=1, le=200), db: Session = Depends(get_db)
):
    """列出配垫单（最新在前）。"""
    return db.scalars(
        select(ShimSheet).order_by(ShimSheet.id.desc()).limit(limit)
    ).all()


@app.get("/sheets/{sheet_id}", response_model=ShimSheetOut, tags=["配垫单"])
def get_sheet(sheet_id: int, db: Session = Depends(get_db)):
    """查看一张配垫单的完整内容。"""
    return _load_sheet(db, sheet_id)


# ------------------------------------------------------------- stock counts


@app.post(
    "/stock-counts",
    response_model=StockCountOut,
    status_code=status.HTTP_201_CREATED,
    tags=["盘点"],
)
def create_stock_count(payload: StockCountCreate, db: Session = Depends(get_db)):
    """为一个垫片型号开一张两轮盘点单。

    * 同时只能有一张进行中的盘点单
    * 开单时记下账面总片数与当前在用片数，随后开始第一轮计数
    * 盘点期间照常登记实装；盒中散片只随实装领退变动
    """
    shim = _get_or_404(db, ShimType, payload.shim_type_id, "垫片型号")
    open_count = _open_stock_count(db)
    if open_count is not None:
        raise HTTPException(
            status_code=409,
            detail=(
                f"已有进行中的盘点单 {open_count.id}（{open_count.shim_label}），"
                "结盘后才能再开"
            ),
        )
    sheet = StockCount(
        shim_type_id=shim.id,
        shim_label=shim.label,
        thickness_dmm=shim.thickness_dmm,
        book_total=shim.total_pieces,
        status="round1",
        round1_start_in_use=_in_use_pieces(db, shim.id),
    )
    db.add(sheet)
    db.commit()
    return _load_count(db, sheet.id)


@app.get("/stock-counts", response_model=list[StockCountSummaryOut], tags=["盘点"])
def list_stock_counts(
    limit: int = Query(50, ge=1, le=200), db: Session = Depends(get_db)
):
    """列出盘点单（最新在前）。"""
    return db.scalars(
        select(StockCount).order_by(StockCount.id.desc()).limit(limit)
    ).all()


@app.get("/stock-counts/{count_id}", response_model=StockCountOut, tags=["盘点"])
def get_stock_count(count_id: int, db: Session = Depends(get_db)):
    """查看一张盘点单的完整内容（轮次、候选实存数、共同值与差额）。"""
    return _load_count(db, count_id)


@app.post(
    "/stock-counts/{count_id}/rounds/{round_no}",
    response_model=StockCountOut,
    tags=["盘点"],
)
def submit_stock_count_round(
    count_id: int,
    payload: StockCountRoundSubmit,
    round_no: int = Path(ge=1, le=2),
    db: Session = Depends(get_db),
):
    """交一轮数到的散片数。

    * 交第一轮后立即开始第二轮；交第二轮后结盘
    * 每轮可能的实存数 = 散片数 + 轮初及本轮每笔实装变动后的在用片数
    * 结盘时列出两轮共有的实存数及实存减账面的差额；无共同值则提示重盘
    * 同一轮用原片数重报返回原结果；报不同片数则退回（409）
    """
    sheet = db.scalar(
        select(StockCount)
        .where(StockCount.id == count_id)
        .options(selectinload(StockCount.events))
    )
    if sheet is None:
        raise HTTPException(status_code=404, detail=f"盘点单 {count_id} 不存在")

    recorded_loose = sheet.round1_loose if round_no == 1 else sheet.round2_loose
    if recorded_loose is not None:
        # This round was already submitted: an identical report is a retry,
        # a different one is a conflict.
        if recorded_loose == payload.loose_count:
            return _decorate_count(sheet)
        raise HTTPException(
            status_code=409,
            detail=(
                f"第 {round_no} 轮已交数 {recorded_loose} 片，"
                f"不能改报 {payload.loose_count} 片"
            ),
        )

    current_round = {"round1": 1, "round2": 2}.get(sheet.status)
    if current_round is None or round_no != current_round:
        raise HTTPException(
            status_code=409,
            detail=(
                f"盘点单 {sheet.id} 当前状态为 {sheet.status}，"
                f"不能提交第 {round_no} 轮"
            ),
        )

    now = utcnow()
    if round_no == 1:
        events = [e for e in sheet.events if e.round == 1]
        sheet.round1_loose = payload.loose_count
        sheet.round1_candidates = _round_candidates(
            payload.loose_count, sheet.round1_start_in_use, events
        )
        sheet.round1_submitted_at = now
        # The second round starts the moment the first count is handed in.
        sheet.round2_start_in_use = _in_use_pieces(db, sheet.shim_type_id)
        sheet.status = "round2"
    else:
        events = [e for e in sheet.events if e.round == 2]
        sheet.round2_loose = payload.loose_count
        sheet.round2_candidates = _round_candidates(
            payload.loose_count, sheet.round2_start_in_use or 0, events
        )
        sheet.round2_submitted_at = now
        common_values = sorted(
            set(sheet.round1_candidates or []) & set(sheet.round2_candidates)
        )
        sheet.common = [
            {"actual_pieces": value, "diff": value - sheet.book_total}
            for value in common_values
        ]
        sheet.result = "matched" if common_values else "recount"
        sheet.status = "closed"
        sheet.closed_at = now
    db.commit()
    return _load_count(db, sheet.id)
