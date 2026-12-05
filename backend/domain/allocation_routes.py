"""Tray allocation planning and concurrent requisition slips (配盘 / 领料单)."""

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, Field, StringConstraints
from typing import Annotated

from core.access import allow
from core.db import transaction
from domain import requisition
from domain.workshop_catalog import Code

router = APIRouter(tags=["Tray allocation and requisitions"])

IdempotencyKey = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)
]
TableCode = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)
]
Note = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)
]


class StockItem(BaseModel):
    band: Code
    pieces_total: int = Field(ge=0, le=100_000, strict=True)


class StockUpsert(BaseModel):
    dough: Code
    study: Code
    items: list[StockItem] = Field(min_length=1, max_length=6)


class TaskInput(BaseModel):
    code: Code
    round_code: Code
    tray_positions: int = Field(ge=1, le=500, strict=True)
    required_clean: int = Field(ge=1, le=500, strict=True)
    confidence_threshold: float = Field(ge=0.0, le=1.0)
    note: Note | None = None


class PlanRequest(BaseModel):
    task_code: Code | None = None
    round_code: Code | None = None
    tray_positions: int | None = Field(default=None, ge=1, le=500, strict=True)
    required_clean: int | None = Field(default=None, ge=1, le=500, strict=True)
    confidence_threshold: float | None = Field(default=None, ge=0.0, le=1.0)
    stock: list[StockItem] | None = Field(default=None, max_length=6)


class RequisitionLineIn(BaseModel):
    band: Code
    pieces: int = Field(ge=0, le=100_000, strict=True)


class RequisitionInput(BaseModel):
    idempotency_key: IdempotencyKey
    table_code: TableCode
    task_code: Code
    lines: list[RequisitionLineIn] = Field(min_length=1, max_length=6)
    code: Code | None = None


@router.post("/allocation/stock", status_code=201)
def register_stock(data: StockUpsert, _user=Depends(allow("operator", "admin"))):
    """Register or revise the same-seal remaining pieces per gram band."""
    with transaction() as conn:
        return {"stock": requisition.upsert_stock(conn, data, _user["username"])}


@router.get("/allocation/stock")
def read_stock(dough: Code, study: Code, _user=Depends(allow())):
    with transaction() as conn:
        return {"stock": requisition.stock_rows(conn, dough, study)}


@router.post("/allocation/tasks", status_code=201)
def register_task(data: TaskInput, user=Depends(allow("operator", "admin"))):
    """Register the designated tray fill spec and the mentor's confidence floor."""
    with transaction() as conn:
        return requisition.upsert_task(conn, data, user["username"])


@router.get("/allocation/tasks/{code}")
def read_task(code: Code, _user=Depends(allow())):
    with transaction() as conn:
        return requisition.fetch_task(conn, code)


@router.post("/allocation/plan")
def plan_allocation(data: PlanRequest, _user=Depends(allow())):
    """Enumerate every feasible per-band draw, score the two metrics with the
    Beta-posterior uncertainty, prune dominated plans and flag the gate."""
    with transaction() as conn:
        return requisition.build_plan_payload(
            conn,
            task_code=data.task_code,
            round_code=data.round_code,
            tray_positions=data.tray_positions,
            required_clean=data.required_clean,
            confidence_threshold=data.confidence_threshold,
            stock_override=(
                {item.band: item.pieces_total for item in data.stock}
                if data.stock is not None else None
            ),
        )


@router.post("/requisitions", status_code=201)
def submit_requisition(
    data: RequisitionInput,
    response: Response,
    user=Depends(allow("operator", "admin")),
):
    """Submit a table's requisition slip.

    Concurrent submissions are serialised on per-band stock; the conditional
    deduction never over-issues.  Repeating the same ``idempotency_key``
    replays the original frozen plan without deducting stock again.  Replays
    return 200; a freshly issued slip returns 201.
    """
    with transaction() as conn:
        result = requisition.submit_requisition(conn, data, user["username"])
    if result.get("replayed"):
        response.status_code = 200
    return result


@router.get("/requisitions")
def list_requisitions(
    table_code: str | None = None,
    task_code: Code | None = None,
    _user=Depends(allow()),
):
    with transaction() as conn:
        return {"requisitions": requisition.list_slips(conn, table_code, task_code)}


@router.get("/requisitions/{code}")
def read_requisition(code: Code, _user=Depends(allow())):
    with transaction() as conn:
        return requisition._load_slip(conn, code)


@router.post("/requisitions/{code}/retry")
def retry_requisition(code: Code, _response: Response, user=Depends(allow("operator", "admin"))):
    """Retry an existing slip: return its original plan, never deduct again."""
    with transaction() as conn:
        result = requisition._load_slip(conn, code)
        result["replayed"] = True
        return result
