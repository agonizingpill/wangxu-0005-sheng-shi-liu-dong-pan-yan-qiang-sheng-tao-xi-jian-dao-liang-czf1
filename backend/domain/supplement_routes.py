"""Mid-shift stocktakes and supplemental station allocations."""

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Query

from core.access import allow
from core.db import transaction
from domain import supplements
from domain.contracts import Stocktake, SupplementRequest, SupplementSlot

router = APIRouter(tags=["Shift supplement"])


@router.post("/stops/{stop_id}/stocktakes", status_code=201)
def add_stocktake(
    stop_id: int, body: Stocktake, user=Depends(allow("operator", "admin"))
):
    with transaction() as conn:
        return supplements.add_stocktake(
            conn,
            stop_id,
            body.work_on,
            body.minutes_into_shift,
            body.counted_sleeves,
            user["id"],
        )


@router.get("/stops/{stop_id}/stocktakes")
def list_stocktakes(
    stop_id: int,
    work_on: Annotated[date | None, Query()] = None,
    _=Depends(allow()),
):
    with transaction() as conn:
        return {"items": supplements.stocktakes(conn, stop_id, work_on)}


@router.post("/stops/{stop_id}/supplements", status_code=201)
def submit_supplement(
    stop_id: int, body: SupplementRequest, user=Depends(allow("operator", "admin"))
):
    with transaction() as conn:
        return supplements.submit(conn, stop_id, body, user["id"])


@router.get("/stops/{stop_id}/supplements/{work_on}")
def supplement_day(stop_id: int, work_on: date, _=Depends(allow())):
    with transaction() as conn:
        return supplements.day_status(conn, stop_id, work_on)


@router.get("/supplement-plans/{plan_id}")
def get_supplement(plan_id: int, _=Depends(allow())):
    with transaction() as conn:
        return supplements.preview(conn, plan_id)


@router.put("/supplement-plans/{plan_id}/stations/{station_id}")
def put_supplement_slot(
    plan_id: int,
    station_id: int,
    body: SupplementSlot,
    user=Depends(allow("operator", "admin")),
):
    with transaction() as conn:
        supplements.put_allocation(conn, plan_id, station_id, body.sleeves, user["id"])


@router.post("/supplement-plans/{plan_id}/confirm")
def confirm_supplement(plan_id: int, user=Depends(allow("admin"))):
    with transaction() as conn:
        return supplements.confirm(conn, plan_id, user["id"])
