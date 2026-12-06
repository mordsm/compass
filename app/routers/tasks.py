from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from app.auth import require_actions_key
from app.repository import CompassRepository
from app.schemas.common import WriteResult
from app.schemas.tasks import UpsertTaskRequest

router = APIRouter(prefix="/api/tasks", tags=["tasks"], dependencies=[Depends(require_actions_key)])


@router.get("/open", operation_id="listOpenTasks")
def list_open_tasks(
    user_id: str = Query(default="moshe", min_length=1),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict:
    repo = CompassRepository()
    tasks = repo.list_open_tasks(user_id=user_id, limit=limit)
    repo.audit("tasks.list_open", user_id, {"count": len(tasks), "limit": limit})
    return {"user_id": user_id, "count": len(tasks), "tasks": tasks}


@router.get("/events", operation_id="listRecentEvents")
def list_recent_events(
    user_id: str = Query(default="moshe", min_length=1),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict:
    repo = CompassRepository()
    events = repo.list_recent_events(user_id=user_id, limit=limit)
    repo.audit("events.list_recent", user_id, {"count": len(events), "limit": limit})
    return {"user_id": user_id, "count": len(events), "events": events}


@router.post("/upsert", response_model=WriteResult, operation_id="upsertTask")
def upsert_task(request: UpsertTaskRequest) -> dict:
    repo = CompassRepository()
    if request.idempotency_key and (cached := repo.get_idempotent_response(request.idempotency_key)):
        return {**cached, "already_existed": True}
    payload = request.model_dump(mode="json")
    result = repo.upsert_task(payload)
    repo.audit("tasks.upsert", request.user_id, payload)
    repo.remember_idempotent_response(request.idempotency_key, "tasks.upsert", result)
    return result
