"""HTTP surface for dual-channel repair, rig claims, receipts and dispatch board.

Canonical paths live under ``/api/louver-frame-repairs`` and
``/api/louver-dispatch``.  A small set of long-hand aliases (``/api/frame-repairs``,
``/api/dispatch-orders``, ``/api/louver-claims`` ...) expose the same service so
the workflow is reachable under the vocabulary used by the shift handoff.
"""
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Body, Depends, Header, Query

from src.cache import write_allowed
from src.enums import Role
from src.errors import Problem
from src.security import current_user, require
from src.schemas.dispatch import (
    ClaimInput,
    DatasetMeasurementInput,
    DispatchRequest,
    FrameRepairInput,
    MainMeasurementInput,
    ReceiptInput,
)
from src.services import dispatch as service

router = APIRouter(tags=["Collaborative dispatch"])
alias_router = APIRouter(tags=["Collaborative dispatch"])

IdemKey = Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=96)]


# ---------------------------------------------------------------------------
# Frame repair (主路丢帧 -> 双路校准 -> 补缺 -> 全批打分)
# ---------------------------------------------------------------------------

@router.post("/louver-frame-repairs", status_code=201)
def create_repair(
    data: FrameRepairInput,
    key: IdemKey = None,
    user=Depends(require(Role.ANALYST)),
):
    if not write_allowed(f"dispatch-repair:{user['id']}", 240):
        raise Problem(429, "repair_limited", "Frame repair quota reached.")
    return service.create_frame_repair(user, data, key)


@router.get("/louver-frame-repairs/{repair_id}")
def repair_detail(repair_id: UUID, _user=Depends(current_user)):
    return service.get_repair(_user, repair_id)


@router.post("/louver-frame-repairs/{repair_id}/main-measurements", status_code=201)
def add_main_measurements(
    repair_id: UUID,
    data: MainMeasurementInput,
    key: IdemKey = None,
    user=Depends(require(Role.ANALYST)),
):
    if not write_allowed(f"dispatch-measure:{user['id']}", 240):
        raise Problem(429, "measurement_limited", "Measurement quota reached.")
    return service.supply_main_measurements(
        user, repair_id=repair_id, rows=data.rows,
        idempotency_key=data.idempotency_key, header_key=key)


@router.post("/louver-frame-measurements", status_code=201)
def add_main_measurements_by_dataset(
    data: DatasetMeasurementInput,
    key: IdemKey = None,
    user=Depends(require(Role.ANALYST)),
):
    if not write_allowed(f"dispatch-measure:{user['id']}", 240):
        raise Problem(429, "measurement_limited", "Measurement quota reached.")
    return service.supply_main_measurements(
        user, dataset_id=data.dataset_id, rows=data.rows,
        idempotency_key=data.idempotency_key, header_key=key)


# ---------------------------------------------------------------------------
# Claims (台架先领估分异常段) and receipts (完工 / 撤单)
# ---------------------------------------------------------------------------

@router.post("/louver-dispatch/orders", status_code=201)
def claim_order(
    data: ClaimInput,
    key: IdemKey = None,
    user=Depends(require(Role.ANALYST)),
):
    if not write_allowed(f"dispatch-claim:{user['id']}", 240):
        raise Problem(429, "claim_limited", "Claim quota reached.")
    return service.create_order(user, data, key)


@router.get("/louver-dispatch/orders")
def list_orders(
    dataset_id: UUID | None = None,
    status: Annotated[str | None, Query(pattern="^(claimed|completed|cancelled)$")] = None,
    _user=Depends(current_user),
):
    return service.list_orders(_user, dataset_id, status)


@router.get("/louver-dispatch/orders/{order_id}")
def order_detail(order_id: UUID, _user=Depends(current_user)):
    return service.get_order(_user, order_id)


@router.post("/louver-dispatch/orders/{order_id}/receipts", status_code=200)
def submit_receipt(
    order_id: UUID,
    data: ReceiptInput,
    key: IdemKey = None,
    user=Depends(require(Role.ANALYST)),
):
    if not write_allowed(f"dispatch-receipt:{user['id']}", 300):
        raise Problem(429, "receipt_limited", "Receipt quota reached.")
    return service.submit_receipt(user, order_id, data, key)


# ---------------------------------------------------------------------------
# Board / dispatch / ledger (等最新重算结果再派；其他行程按新结果交接)
# ---------------------------------------------------------------------------

@router.get("/louver-dispatch/board")
def dispatch_board(
    dataset_id: UUID = Query(...),
    capacity: Annotated[int, Query(ge=0, le=500)] = 5,
    _user=Depends(current_user),
):
    return service.board(_user, dataset_id, capacity)


@router.post("/louver-dispatch/dispatch")
def dispatch_now(data: DispatchRequest, user=Depends(require(Role.ANALYST))):
    return service.dispatch_now(user, data)


@router.get("/louver-dispatch/ledger")
def dispatch_ledger(dataset_id: UUID = Query(...), _user=Depends(current_user)):
    return service.ledger_view(_user, dataset_id)


# ---------------------------------------------------------------------------
# Compatibility aliases for alternate resource vocabularies.
# ---------------------------------------------------------------------------

alias_router.post("/frame-repairs", status_code=201)(create_repair)
alias_router.get("/frame-repairs/{repair_id}")(repair_detail)
alias_router.post("/frame-repairs/{repair_id}/main-measurements", status_code=201)(add_main_measurements)


@alias_router.post("/louver-motion-samples/{dataset_id}/frame-repairs", status_code=201)
def nested_frame_repair(
    dataset_id: UUID,
    data: FrameRepairInput | None = Body(default=None),
    key: IdemKey = None,
    user=Depends(require(Role.ANALYST)),
):
    payload = data or FrameRepairInput(dataset_id=dataset_id)
    payload = payload.model_copy(update={"dataset_id": dataset_id})
    if not write_allowed(f"dispatch-repair:{user['id']}", 240):
        raise Problem(429, "repair_limited", "Frame repair quota reached.")
    return service.create_frame_repair(user, payload, key)


@alias_router.post("/dispatch-orders", status_code=201)
def alias_claim(data: ClaimInput, key: IdemKey = None, user=Depends(require(Role.ANALYST))):
    return service.create_order(user, data, key)


@alias_router.get("/dispatch-orders")
def alias_list_orders(dataset_id: UUID | None = None,
                      status: Annotated[str | None, Query(pattern="^(claimed|completed|cancelled)$")] = None,
                      _user=Depends(current_user)):
    return service.list_orders(_user, dataset_id, status)


@alias_router.get("/dispatch-orders/{order_id}")
def alias_order_detail(order_id: UUID, _user=Depends(current_user)):
    return service.get_order(_user, order_id)


@alias_router.post("/dispatch-orders/{order_id}/receipts", status_code=200)
def alias_receipt(order_id: UUID, data: ReceiptInput, key: IdemKey = None,
                  user=Depends(require(Role.ANALYST))):
    return service.submit_receipt(user, order_id, data, key)


@alias_router.post("/louver-claims", status_code=201)
def alias_claim_vocab(data: ClaimInput, key: IdemKey = None,
                      user=Depends(require(Role.ANALYST))):
    return service.create_order(user, data, key)


@alias_router.get("/louver-claims")
def alias_list_claims(dataset_id: UUID | None = None, _user=Depends(current_user)):
    return service.list_orders(_user, dataset_id)


@alias_router.get("/louver-claims/{order_id}")
def alias_claim_detail(order_id: UUID, _user=Depends(current_user)):
    return service.get_order(_user, order_id)


@alias_router.post("/louver-claims/{order_id}/receipts", status_code=200)
def alias_claim_receipt(order_id: UUID, data: ReceiptInput, key: IdemKey = None,
                        user=Depends(require(Role.ANALYST))):
    return service.submit_receipt(user, order_id, data, key)


@alias_router.get("/louver-dispatch-plan")
def alias_plan(dataset_id: UUID = Query(...),
               capacity: Annotated[int, Query(ge=0, le=500)] = 5,
               _user=Depends(current_user)):
    return service.board(_user, dataset_id, capacity)


# ---------------------------------------------------------------------------
# Additional vocabulary aliases: claims / orders / rig-orders and the board root.
# Reuse the canonical handlers so every spelling shares one state machine.
# ---------------------------------------------------------------------------

alias_router.get("/louver-dispatch")(dispatch_board)

alias_router.post("/louver-dispatch/claims", status_code=201)(claim_order)
alias_router.get("/louver-dispatch/claims")(list_orders)
alias_router.get("/louver-dispatch/claims/{order_id}")(order_detail)
alias_router.post("/louver-dispatch/claims/{order_id}/receipts", status_code=200)(submit_receipt)

alias_router.post("/louver-orders", status_code=201)(claim_order)
alias_router.get("/louver-orders")(list_orders)
alias_router.get("/louver-orders/{order_id}")(order_detail)
alias_router.post("/louver-orders/{order_id}/receipts", status_code=200)(submit_receipt)

alias_router.post("/rig-orders", status_code=201)(claim_order)
alias_router.get("/rig-orders")(list_orders)
alias_router.get("/rig-orders/{order_id}")(order_detail)
alias_router.post("/rig-orders/{order_id}/receipts", status_code=200)(submit_receipt)

alias_router.post("/louver-motion-samples/frame-repairs", status_code=201)(create_repair)
