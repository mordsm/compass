from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from app.auth import require_actions_key
from app.health_tracking.models import (
    InterventionCreateRequest,
    InterventionOutcomeRequest,
    MealLogRequest,
    MorningCheckinRequest,
    ProfileFactRequest,
    QuestionAnswerRequest,
)
from app.health_tracking.privacy import enforce_user_scope
from app.health_tracking.service import HealthTrackingService


router = APIRouter(
    prefix="/api/health-tracking",
    tags=["health-tracking"],
    dependencies=[Depends(require_actions_key)],
)


class SyncRequest(BaseModel):
    user_id: str = "moshe"
    actor_user_id: str | None = None
    days: int = Field(default=7, ge=1, le=90)
    metrics: list[str] | None = None


class EraseRequest(BaseModel):
    user_id: str = "moshe"
    actor_user_id: str | None = None
    confirm_erasure: bool = False
    reason: str = "user_erasure_request"


class AlertActionRequest(BaseModel):
    user_id: str = "moshe"
    actor_user_id: str | None = None
    snooze_hours: int = Field(default=6, ge=1, le=168)


class LoadProfileFileRequest(BaseModel):
    user_id: str = "moshe"
    actor_user_id: str | None = None
    file_path: str = "data/health_profile.local.json"


def _handle_perm(exc: PermissionError) -> HTTPException:
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))


@router.get("/capabilities", operation_id="getHealthTrackingCapabilities")
def get_capabilities() -> dict[str, Any]:
    return HealthTrackingService().get_capabilities()


@router.post("/sync-and-evaluate", operation_id="syncAndEvaluateHealthTracking")
def sync_and_evaluate(request: SyncRequest) -> dict[str, Any]:
    try:
        return HealthTrackingService().sync_and_evaluate(
            user_id=request.user_id,
            actor_user_id=request.actor_user_id,
            days=request.days,
            metrics=request.metrics,
        )
    except PermissionError as exc:
        raise _handle_perm(exc) from exc


@router.get("/report", operation_id="getHealthTrackingReport")
def get_report(
    user_id: str = "moshe",
    actor_user_id: str | None = None,
    max_questions: int = 1,
) -> dict[str, Any]:
    try:
        return HealthTrackingService().generate_report(
            user_id=user_id,
            actor_user_id=actor_user_id,
            max_questions=max_questions,
        )
    except PermissionError as exc:
        raise _handle_perm(exc) from exc


@router.post("/profile/facts", operation_id="saveHealthProfileFact")
def save_profile_fact(request: ProfileFactRequest) -> dict[str, Any]:
    try:
        return HealthTrackingService().add_profile_fact(request)
    except PermissionError as exc:
        raise _handle_perm(exc) from exc


@router.get("/profile/facts", operation_id="listHealthProfileFacts")
def list_profile_facts(user_id: str = "moshe", actor_user_id: str | None = None) -> dict[str, Any]:
    try:
        enforce_user_scope(actor_user_id=actor_user_id, target_user_id=user_id, action="user_profile.read")
        svc = HealthTrackingService()
        return {"ok": True, "facts": svc.repo.list_profile_facts(user_id=user_id)}
    except PermissionError as exc:
        raise _handle_perm(exc) from exc


@router.post("/profile/load-file", operation_id="loadHealthProfileFile")
def load_profile_file(request: LoadProfileFileRequest) -> dict[str, Any]:
    try:
        return HealthTrackingService().load_profile_file(
            file_path=Path(request.file_path),
            user_id=request.user_id,
            actor_user_id=request.actor_user_id,
        )
    except PermissionError as exc:
        raise _handle_perm(exc) from exc


@router.post("/inputs/meal", operation_id="logHealthMeal")
def log_meal(request: MealLogRequest) -> dict[str, Any]:
    try:
        return HealthTrackingService().log_meal(request)
    except PermissionError as exc:
        raise _handle_perm(exc) from exc


@router.post("/inputs/morning-checkin", operation_id="logHealthMorningCheckin")
def log_morning_checkin(request: MorningCheckinRequest) -> dict[str, Any]:
    try:
        return HealthTrackingService().log_morning_checkin(request)
    except PermissionError as exc:
        raise _handle_perm(exc) from exc


@router.post("/questions/answer", operation_id="answerHealthQuestion")
def answer_question(request: QuestionAnswerRequest) -> dict[str, Any]:
    try:
        return HealthTrackingService().answer_question(request)
    except PermissionError as exc:
        raise _handle_perm(exc) from exc


@router.post("/interventions", operation_id="createHealthIntervention")
def create_intervention(request: InterventionCreateRequest) -> dict[str, Any]:
    try:
        return HealthTrackingService().create_intervention(request)
    except PermissionError as exc:
        raise _handle_perm(exc) from exc


@router.post("/interventions/outcome", operation_id="recordHealthInterventionOutcome")
def record_intervention_outcome(request: InterventionOutcomeRequest) -> dict[str, Any]:
    try:
        return HealthTrackingService().record_intervention_outcome(request)
    except PermissionError as exc:
        raise _handle_perm(exc) from exc


@router.get("/alerts", operation_id="listHealthAlerts")
def list_alerts(user_id: str = "moshe", actor_user_id: str | None = None) -> dict[str, Any]:
    try:
        enforce_user_scope(actor_user_id=actor_user_id, target_user_id=user_id, action="alerts.read")
        svc = HealthTrackingService()
        return {"ok": True, "alerts": svc.repo.list_alerts(user_id=user_id)}
    except PermissionError as exc:
        raise _handle_perm(exc) from exc


@router.post("/alerts/{alert_id}/ack", operation_id="acknowledgeHealthAlert")
def acknowledge_alert(alert_id: str, request: AlertActionRequest) -> dict[str, Any]:
    try:
        enforce_user_scope(actor_user_id=request.actor_user_id, target_user_id=request.user_id, action="alerts.ack")
        updated = HealthTrackingService().repo.update_alert_status(
            user_id=request.user_id,
            alert_id=alert_id,
            status="acknowledged",
        )
        if not updated:
            raise HTTPException(status_code=404, detail="alert-not-found")
        return {"ok": True, "alert": updated}
    except PermissionError as exc:
        raise _handle_perm(exc) from exc


@router.post("/alerts/{alert_id}/snooze", operation_id="snoozeHealthAlert")
def snooze_alert(alert_id: str, request: AlertActionRequest) -> dict[str, Any]:
    try:
        enforce_user_scope(actor_user_id=request.actor_user_id, target_user_id=request.user_id, action="alerts.snooze")
        until = (datetime.now(timezone.utc) + timedelta(hours=request.snooze_hours)).isoformat().replace("+00:00", "Z")
        updated = HealthTrackingService().repo.update_alert_status(
            user_id=request.user_id,
            alert_id=alert_id,
            status="snoozed",
            snoozed_until=until,
        )
        if not updated:
            raise HTTPException(status_code=404, detail="alert-not-found")
        return {"ok": True, "alert": updated}
    except PermissionError as exc:
        raise _handle_perm(exc) from exc


@router.post("/privacy/erase", operation_id="eraseHealthTrackingUserData")
def erase_user_data(request: EraseRequest) -> dict[str, Any]:
    if not request.confirm_erasure:
        raise HTTPException(status_code=400, detail="confirm_erasure_must_be_true")
    try:
        return HealthTrackingService().erase_user_data(
            user_id=request.user_id,
            actor_user_id=request.actor_user_id,
            reason=request.reason,
        )
    except PermissionError as exc:
        raise _handle_perm(exc) from exc
