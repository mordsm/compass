from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query

from app.auth import require_actions_key
from app.repository import CompassRepository
from app.schemas.agents import InvokeAgentRequest
from app.services.accountability_coach import AccountabilityCoachAdapter
from app.services.agent_permissions import evaluate_agent_permission
from app.services.assessment import AssessmentAdapter
from app.services.economic_manager import EconomicManagerAdapter
from app.services.mail_manager import MailManagerAdapter
from app.services.rules_engine import RulesEngineAdapter
from app.services.self_management import SelfManagementAdapter
from app.services.self_trainer import SelfTrainerAdapter
from app.services.task_commander import TaskCommanderAdapter
from app.services.administrative import AdministrativeAdapter

router = APIRouter(prefix="/api/agents", tags=["agents"], dependencies=[Depends(require_actions_key)])


@router.get("/self-manage/exercises", operation_id="getSelfManageExercises")
def get_self_manage_exercises(
    user_id: str = Query(default="moshe", min_length=1),
    target_date: str | None = Query(default=None, alias="date"),
    start_date: str | None = Query(default=None),
    end_date: str | None = Query(default=None),
    days: int = Query(default=7, ge=1, le=90),
) -> dict:
    """Direct read-only endpoint for Self Manage daily or historical exercises (no manual approval)."""
    adapter = SelfManagementAdapter()
    repo = CompassRepository()
    if target_date:
        plan = adapter.get_plan_by_date(target_date)
        repo.audit("agents.self_manage.read_by_date", user_id, {"date": target_date, "found": plan.get("found")})
        return {"connected": bool(plan.get("connected", True)), "mode": "by_date", "result": plan}
    if start_date or end_date or days != 7:
        hist = adapter.get_plans_history(start_date=start_date, end_date=end_date, days=days)
        repo.audit("agents.self_manage.read_history", user_id, {"start_date": hist.get("start_date"), "end_date": hist.get("end_date")})
        return {"connected": bool(hist.get("connected", True)), "mode": "history", "result": hist}
    today = adapter.get_today()
    reminder = adapter.get_hourly_reminder()
    today_items = ((today.get("result") or {}).get("items") or []) if isinstance(today, dict) else []
    extra: dict = {}
    if not today_items:
        extra["history_summary"] = adapter.get_plans_history(days=7)
    repo.audit("agents.self_manage.read_today", user_id, {"items_count": len(today_items)})
    return {
        "connected": True,
        "mode": "today",
        "result": {
            "today": today,
            "hourly_reminder": reminder,
            **extra,
        },
    }


@router.post("/invoke", operation_id="invokeAgent")
def invoke_agent(request: InvokeAgentRequest) -> dict:
    repo = CompassRepository()
    decision = evaluate_agent_permission(
        agent_id=request.agent_id,
        task=request.task,
        context=request.context,
        action=request.action,
        operation_type=request.operation_type,
        risk_level=request.risk_level,
    )

    # Central fail-closed approval policy:
    # 1. Delete ALWAYS requires approval (even if risk_level='low' or require_approval=False).
    # 2. Action Gateway / voice channel: ONLY verified read operations run directly; create/update/delete/execute/unknown require approval.
    # 3. Direct internal Compass calls: verified reads run directly; non-delete writes respect explicit request.require_approval.
    if decision.operation_category == "delete":
        effective_require_approval = True
    elif request.caller_channel == "action_gateway":
        effective_require_approval = decision.requires_approval
    elif decision.operation_category == "read" and not decision.requires_approval:
        effective_require_approval = False
    else:
        effective_require_approval = bool(request.require_approval)

    if effective_require_approval:
        result = repo.create_approval_request(
            {
                "user_id": request.user_id,
                "title": f"Approve {request.agent_id}: {request.task}",
                "description": request.expected_output,
                "requested_by": request.agent_id,
                "action_type": f"agent.{request.agent_id}.{decision.canonical_action}",
                "risk_level": "high" if decision.operation_category == "delete" else request.risk_level,
                "proposed_action": {
                    "agent_id": request.agent_id,
                    "task": request.task,
                    "action": decision.canonical_action,
                    "operation_category": decision.operation_category,
                    "policy_reason": decision.policy_reason,
                    "policy_version": decision.policy_version,
                    "context": request.context,
                    "expected_output": request.expected_output,
                },
                "rule_result": {
                    "operation_category": decision.operation_category,
                    "policy_reason": decision.policy_reason,
                    "policy_version": decision.policy_version,
                },
            }
        )
        repo.audit(
            "agents.propose",
            request.user_id,
            {
                "agent_id": request.agent_id,
                "action": decision.canonical_action,
                "operation_category": decision.operation_category,
                "policy_reason": decision.policy_reason,
                "policy_version": decision.policy_version,
                "caller_channel": request.caller_channel,
                **result,
            },
        )
        return {
            "connected": True,
            "status": "approval_required",
            "approval_request_id": result["resource_id"],
            "policy_reason": decision.policy_reason,
            "operation_category": decision.operation_category,
            "policy_version": decision.policy_version,
            "result": result,
        }

    is_read_only = decision.operation_category == "read" and not decision.requires_approval
    if is_read_only:
        repo.audit(
            "agents.read.allowed",
            request.user_id,
            {
                "agent_id": request.agent_id,
                "canonical_action": decision.canonical_action,
                "policy_reason": decision.policy_reason,
                "policy_version": decision.policy_version,
                "caller_channel": request.caller_channel,
            },
        )

    if request.agent_id == "rules_engine":
        rules_adapter = RulesEngineAdapter()
        if is_read_only and decision.canonical_action in {"list_rules", "get_rules", "rules_catalog", "catalog", "status", "read", "list", "summary"}:
            catalog = rules_adapter.get_catalog()
            return {
                "connected": True,
                "action": "list_rules",
                "operation_category": "read",
                "policy_version": decision.policy_version,
                "result": {
                    "rules_count": len(catalog),
                    "rules": catalog,
                    "recent_evaluations": repo.list_recent_rule_evaluations(user_id=request.user_id, limit=10),
                },
            }
        context = {**request.context, "task": request.task, "user_id": request.user_id}
        return rules_adapter.evaluate(context=context, actor=request.user_id)
    if request.agent_id == "self_manage":
        sm = SelfManagementAdapter()
        if decision.canonical_action == "get_plan_by_date" and decision.extracted_date:
            plan_by_date = sm.get_plan_by_date(decision.extracted_date)
            return {
                "connected": bool(plan_by_date.get("connected", True)),
                "action": "get_plan_by_date",
                "operation_category": "read",
                "result": {
                    "plan_by_date": plan_by_date,
                    "hourly_reminder": sm.get_hourly_reminder(),
                },
            }
        if decision.canonical_action in {"get_history", "get_weekly_history", "history", "search_history"} or (
            request.context.get("start_date") or request.context.get("end_date") or request.context.get("days")
        ):
            history = sm.get_plans_history(
                start_date=request.context.get("start_date"),
                end_date=request.context.get("end_date"),
                days=int(request.context.get("days") or 7),
            )
            return {
                "connected": bool(history.get("connected", True)),
                "action": "get_history",
                "operation_category": "read",
                "result": {
                    "history": history,
                },
            }
        if decision.canonical_action == "list_exercises":
            return {"connected": True, "action": "list_exercises", "operation_category": "read", "result": sm.list_exercises()}
        if decision.canonical_action == "list_domains":
            return {"connected": True, "action": "list_domains", "operation_category": "read", "result": sm.list_domains()}
        today_res = sm.get_today()
        today_items = ((today_res.get("result") or {}).get("items") or []) if isinstance(today_res, dict) else []
        extra_sm: dict = {}
        if not today_items:
            extra_sm["recent_history"] = sm.get_plans_history(days=7)
        return {
            "connected": True,
            "action": "get_today",
            "operation_category": "read",
            "result": {
                "today": today_res,
                "hourly_reminder": sm.get_hourly_reminder(),
                **extra_sm,
            },
        }
    if request.agent_id == "self_trainer":
        trainer = SelfTrainerAdapter()
        if request.task == "save_session":
            return trainer.save_session({**request.context, "user_id": request.user_id})
        if request.task == "search_history":
            return trainer.search_history({**request.context, "user_id": request.user_id})
        return {
            "connected": True,
            "action": decision.canonical_action,
            "operation_category": "read",
            "result": {
                "compass_weekly_progress": repo.get_weekly_progress(
                    user_id=request.user_id,
                    week_start=request.context.get("week_start"),
                ),
                "context": trainer.context(user_id=request.user_id),
                "progress": trainer.progress(
                    user_id=request.user_id,
                    period=str(request.context.get("period", "last_30_days")),
                ),
            },
        }
    if request.agent_id == "assessment":
        assessment = AssessmentAdapter()
        if is_read_only:
            recent = assessment.list_recent()
            objective = assessment.list_objective_results()
            return {
                "connected": bool(recent.get("connected") or objective.get("connected")),
                "action": decision.canonical_action,
                "operation_category": "read",
                "policy_version": decision.policy_version,
                "result": {
                    "recent": recent,
                    "objective_results": objective,
                },
            }
        payload = {
            "task": request.task,
            "user_id": request.user_id,
            "context": request.context,
            "expected_output": request.expected_output,
            "risk_level": request.risk_level,
        }
        result = assessment.invoke_agent(payload)
        if result.get("connected"):
            return result
        return {
            "connected": True,
            "warning": result.get("warning", "assessment agent endpoint unavailable; using raw assessment context"),
            "result": {
                "recent": assessment.list_recent(),
                "objective_results": assessment.list_objective_results(),
            },
        }
    if request.agent_id == "mail_manager":
        mail = MailManagerAdapter()
        return {
            "connected": True,
            "result": {
                "health": mail.health(),
                "recent_emails": mail.recent_emails(limit=10),
                "financial_items": mail.financial_items(limit=20),
            },
        }
    if request.agent_id == "economic_manager":
        if request.task == "sync_mail_financial_items":
            mail = MailManagerAdapter()
            economic = EconomicManagerAdapter()
            if request.context.get("ingest_mail"):
                mail.ingest(
                    query=request.context.get("mail_query"),
                    max_results=request.context.get("mail_max_results"),
                )
            financial_items = mail.financial_items(
                limit=int(request.context.get("limit", 50)),
                status=request.context.get("status"),
            )
            items = financial_items.get("items") or financial_items.get("result", {}).get("items", [])
            result = economic.import_financial_items(
                {
                    "household_id": request.context.get("household_id", f"{request.user_id}_household"),
                    "user_id": request.user_id,
                    "items": items,
                    "source": "email",
                    "default_category": request.context.get("default_category", "bills"),
                }
            )
            CompassRepository().audit(
                "agents.invoke.economic_manager.sync_mail_financial_items",
                request.user_id,
                {
                    "connected": True,
                    "items_seen": len(items),
                    "created": result.get("created"),
                    "duplicates": result.get("duplicates"),
                },
            )
            return {
                "connected": True,
                "mail_financial_items": financial_items,
                "result": result,
            }
        result = EconomicManagerAdapter().invoke_agent(
            {
                "task": request.task,
                "user_id": request.user_id,
                "context": request.context,
                "expected_output": request.expected_output,
                "risk_level": request.risk_level,
            }
        )
        CompassRepository().audit(
            "agents.invoke.economic_manager",
            request.user_id,
            {
                "requested_agent_id": request.agent_id,
                "task": request.task,
                "connected": bool(result.get("connected")),
            },
        )
        return result
    if request.agent_id == "task_commander":
        task_commander = TaskCommanderAdapter()
        if not is_read_only:
            if request.task == "create_task":
                return task_commander.create_task({**request.context, "source": "compass"})
            if request.task == "generate_instances":
                return task_commander.generate_instances(days=int(request.context.get("days", 2)))
            if request.task == "mark_done":
                return task_commander.mark_done(str(request.context["instance_id"]))
            if request.task == "snooze":
                return task_commander.snooze(
                    str(request.context["instance_id"]),
                    int(request.context.get("minutes", 60)),
                )
            if request.task == "skip":
                return task_commander.skip(str(request.context["instance_id"]))
        return {
            "connected": True,
            "action": decision.canonical_action,
            "operation_category": "read",
            "policy_version": decision.policy_version,
            "result": {
                "compass_open_tasks": repo.list_open_tasks(user_id=request.user_id, limit=50),
                "compass_recent_events": repo.list_recent_events(user_id=request.user_id, limit=30),
                "health": task_commander.health(),
                "status": task_commander.status(limit=10),
                "today": task_commander.today(limit=20),
                "overdue": task_commander.overdue(limit=20),
            },
        }
    if request.agent_id == "administrative":
        administrative = AdministrativeAdapter()
        if not is_read_only:
            if request.task == "record_obligation":
                return administrative.record_obligation({**request.context, "user_id": request.user_id})
            if request.task == "open_case":
                return administrative.open_case({**request.context, "user_id": request.user_id})
            if request.task == "add_case_event":
                return administrative.add_case_event(str(request.context["case_id"]), request.context.get("event", {}))
            if request.task == "add_case_document":
                return administrative.add_case_document(str(request.context["case_id"]), request.context.get("document", {}))
            if request.task == "add_case_checklist_item":
                return administrative.add_case_checklist_item(str(request.context["case_id"]), request.context.get("item", {}))
            if request.task == "draft_case_communication":
                return administrative.draft_case_communication(str(request.context["case_id"]), request.context.get("draft", {}))
        return {
            "connected": True,
            "action": decision.canonical_action,
            "operation_category": "read",
            "policy_version": decision.policy_version,
            "result": {
                "health": administrative.health(),
                "obligations": administrative.obligations(user_id=request.user_id),
                "cases": administrative.cases(user_id=request.user_id),
            },
        }
    if request.agent_id == "accountability_coach":
        coach = AccountabilityCoachAdapter()
        if not is_read_only and request.task in ("mark_item_done", "done"):
            return coach.mark_item_done(user_id=request.user_id, context=request.context)
        if request.task in ("morning_briefing", "morning"):
            return coach.morning_briefing(user_id=request.user_id, context=request.context)
        if request.task in ("intraday_check", "checkin", "intraday"):
            return coach.intraday_check(user_id=request.user_id, context=request.context)
        if request.task in ("evening_debrief", "evening"):
            return coach.evening_debrief(user_id=request.user_id, context=request.context)
        return coach.morning_briefing(user_id=request.user_id, context=request.context)
    if request.agent_id == "health_tracking":
        from app.health_tracking.models import MealLogRequest, MorningCheckinRequest, QuestionAnswerRequest
        from app.health_tracking.service import HealthTrackingService

        svc = HealthTrackingService()
        if request.task in ("sync", "sync_and_evaluate"):
            return {
                "connected": True,
                "result": svc.sync_and_evaluate(
                    user_id=request.user_id,
                    days=int(request.context.get("days", 7)),
                    metrics=request.context.get("metrics"),
                ),
            }
        if request.task == "capabilities":
            return {"connected": True, "result": svc.get_capabilities()}
        if request.task == "log_meal":
            return {
                "connected": True,
                "result": svc.log_meal(MealLogRequest(user_id=request.user_id, **request.context)),
            }
        if request.task == "morning_checkin":
            return {
                "connected": True,
                "result": svc.log_morning_checkin(MorningCheckinRequest(user_id=request.user_id, **request.context)),
            }
        if request.task == "answer_question":
            return {
                "connected": True,
                "result": svc.answer_question(QuestionAnswerRequest(user_id=request.user_id, **request.context)),
            }
        return {
            "connected": True,
            "result": svc.generate_report(
                user_id=request.user_id,
                max_questions=int(request.context.get("max_questions", 1)),
            ),
        }
    raise HTTPException(status_code=400, detail="unknown-agent")
