from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from pydantic import ValidationError

from app.health_tracking.analytics import is_in_quiet_hours
from app.health_tracking.dedupe import parse_timestamp_utc
from app.health_tracking.models import (
    InterventionCreateRequest,
    InterventionOutcomeRequest,
    LLMInterpretationOutput,
    NON_DIAGNOSTIC_DISCLAIMER_HE,
    QuestionAnswerRequest,
    SYNC_DELAY_NOTICE_HE,
)
from app.health_tracking.privacy import enforce_user_scope, health_audit, sanitize_untrusted_text
from app.health_tracking.repository import HealthTrackingRepository
from app.services.rules_engine import RulesEngineAdapter


MAX_ACTIVE_INTERVENTIONS = 3
MAX_QUESTIONS_PER_TURN = 3
DEFAULT_DAILY_ALERT_BUDGET = 3
DEFAULT_WEEKLY_ALERT_BUDGET = 10

_UNSAFE_MEDICAL_ADVICE_PATTERNS = (
    re.compile(r"(?i)\b(you\s+have\s+(heart\s+disease|diabetes|pneumonia|infection|arrhythmia)|stop\s+taking\s+your\s+medication|increase\s+your\s+dose|prescribe)\b"),
    re.compile(r"(?:יש\s+לך\s+(?:דלקת|זיהום|מחלת\s+לב|הפרעת\s+קצב)|הפסק\s+ליטול\s+תרופ|שנה\s+מינון\s+תרופ|אבחנה\s+רפואית\s+היא)"),
)


def evaluate_health_rule(
    *,
    event_type: str,
    user_id: str,
    payload: dict[str, Any],
    dry_run: bool = False,
) -> dict[str, Any]:
    """Evaluate a deterministic HEALTH-* rule via Compass RulesEngineAdapter."""
    event = {
        "event_id": f"hevt_{uuid4().hex[:12]}",
        "event_type": event_type,
        "event_version": "1.0",
        "source": "health_tracking_agent",
        "user_id": user_id,
        "occurred_at": datetime.now(timezone.utc).isoformat(),
        "payload": payload,
        "metadata": {"dry_run": dry_run},
        "idempotency_key": f"hevt:{event_type}:{user_id}:{uuid4().hex[:10]}",
    }
    res = RulesEngineAdapter().evaluate_event(event=event, actor=user_id, dry_run=dry_run)
    if res.get("connected") and isinstance(res.get("result"), dict):
        return res["result"]
    return {
        "final_decision": "recommendation_only",
        "risk_level": "medium",
        "matched_rules": [],
        "reason_codes": ["RULES_ENGINE_FALLBACK"],
        "warnings": [str(res.get("warning") or "rules_engine_unavailable")],
    }


def validate_or_fallback_llm_output(
    raw_llm_output: str | dict[str, Any] | None,
    *,
    deterministic_fallback: LLMInterpretationOutput,
) -> tuple[LLMInterpretationOutput, bool, str | None]:
    """Validate untrusted LLM JSON strictly against LLMInterpretationOutput schema + medical safety rules.

    Returns (validated_output, used_fallback, rejection_reason).
    """
    if raw_llm_output is None:
        return deterministic_fallback, True, "no_llm_output"

    try:
        parsed = json.loads(raw_llm_output) if isinstance(raw_llm_output, str) else raw_llm_output
        if not isinstance(parsed, dict):
            return deterministic_fallback, True, "llm_output_not_json_object"
        validated = LLMInterpretationOutput.model_validate(parsed)
    except (json.JSONDecodeError, ValidationError, TypeError) as exc:
        return deterministic_fallback, True, f"schema_validation_failed:{type(exc).__name__}"

    if validated.contains_medical_diagnosis or validated.contains_medication_change:
        return deterministic_fallback, True, "unsafe_medical_flag_blocked"

    combined = " ".join(
        [
            validated.spoken_summary_he,
            *validated.key_observations,
            *validated.alternative_explanations,
            *validated.suggested_questions_he,
        ]
    )
    if any(pat.search(combined) for pat in _UNSAFE_MEDICAL_ADVICE_PATTERNS):
        return deterministic_fallback, True, "unsafe_medical_text_blocked"

    return validated, False, None


class QuestionManager:
    """Conditional questioning with strict Cooldown and decision-impact gating."""

    def __init__(self, repo: HealthTrackingRepository) -> None:
        self.repo = repo

    def select_questions_for_turn(
        self,
        *,
        user_id: str,
        candidates: list[dict[str, Any]],
        now_utc: datetime,
        max_questions: int = 1,
    ) -> list[dict[str, Any]]:
        limit = max(1, min(int(max_questions), MAX_QUESTIONS_PER_TURN))
        existing_all = self.repo.list_questions(user_id=user_id)
        by_topic = {q["topic_key"]: q for q in existing_all}

        # Ensure candidate questions are stored if they don't violate active cooldown/validity
        for cand in candidates:
            if not cand.get("decision_impacted"):
                continue
            topic = cand["topic_key"]
            prev = by_topic.get(topic)
            if prev:
                # Skip if answered and still valid
                if prev["status"] == "answered":
                    valid_until = prev.get("answer_valid_until")
                    if not valid_until or parse_timestamp_utc(valid_until) > now_utc:
                        continue
                # Skip if asked/snoozed within cooldown
                if prev["status"] in {"asked", "snoozed"} and prev.get("last_asked_at"):
                    elapsed_h = (now_utc - parse_timestamp_utc(prev["last_asked_at"])).total_seconds() / 3600.0
                    if elapsed_h < float(prev.get("cooldown_hours", 48)):
                        continue
            saved = self.repo.upsert_question({**cand, "user_id": user_id})
            by_topic[topic] = saved

        eligible: list[dict[str, Any]] = []
        urgency_rank = {"acute": 0, "high": 1, "medium": 2, "low": 3}
        for q in self.repo.list_questions(user_id=user_id, statuses=("open", "asked", "snoozed")):
            if q["status"] in {"asked", "snoozed"}:
                ref_ts = q.get("answered_at") if q["status"] == "snoozed" and q.get("answered_at") else q.get("last_asked_at")
                if ref_ts:
                    elapsed_h = (now_utc - parse_timestamp_utc(ref_ts)).total_seconds() / 3600.0
                    if elapsed_h < float(q.get("cooldown_hours", 48)):
                        continue
            eligible.append(q)

        eligible.sort(key=lambda item: (urgency_rank.get(item.get("urgency", "medium"), 2), item.get("created_at", "")))
        chosen = eligible[:limit]
        now_iso = now_utc.isoformat().replace("+00:00", "Z")
        for q in chosen:
            self.repo.mark_question_asked(q["question_id"], asked_at=now_iso)
            q["last_asked_at"] = now_iso
            q["status"] = "asked"
        return chosen

    def answer_question(
        self,
        req: QuestionAnswerRequest,
        *,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        enforce_user_scope(actor_user_id=req.actor_user_id, target_user_id=req.user_id, action="question.answer")
        now = now_utc or datetime.now(timezone.utc)
        val_clean, inj = sanitize_untrusted_text(req.answer_value)
        valid_until = (now + timedelta(days=7)).isoformat().replace("+00:00", "Z") if req.answer_type != "not_now" else None
        updated = self.repo.answer_question(
            user_id=req.user_id,
            question_id=req.question_id,
            answer_type=req.answer_type,
            answer_value=val_clean or None,
            valid_until=valid_until,
        )
        if not updated:
            return {"ok": False, "error": "question_not_found"}
        health_audit(
            "question.answered",
            req.user_id,
            {"question_id": req.question_id, "answer_type": req.answer_type, "injection_sanitized": inj},
        )
        return {
            "ok": True,
            "question": updated,
            "interpretation_updated": req.answer_type in {"choice", "correction"},
        }


class InterventionManager:
    """Manages up to 3 small, measurable, non-medical active experiments/interventions."""

    def __init__(self, repo: HealthTrackingRepository) -> None:
        self.repo = repo

    def create_intervention(self, req: InterventionCreateRequest) -> dict[str, Any]:
        enforce_user_scope(actor_user_id=req.actor_user_id, target_user_id=req.user_id, action="intervention.create")
        active = self.repo.list_interventions(user_id=req.user_id, active_only=True)
        if len(active) >= MAX_ACTIVE_INTERVENTIONS:
            return {
                "ok": False,
                "error": "max_active_interventions_reached",
                "message_he": f"כבר קיימות {MAX_ACTIVE_INTERVENTIONS} פעולות פעילות במקביל — יש לסיים או לעצור אחת לפני הוספת חדשה.",
            }
        combined = f"{req.title} {req.micro_action}"
        if any(pat.search(combined) for pat in _UNSAFE_MEDICAL_ADVICE_PATTERNS):
            return {
                "ok": False,
                "error": "medical_intervention_blocked",
                "message_he": "פעולה חייבת להיות קטנה, מדידה ובטוחה למעקב — לא המלצה רפואית או שינוי תרופה.",
            }
        created = self.repo.create_intervention(
            {
                "user_id": req.user_id,
                "title": req.title.strip(),
                "justifying_finding": req.justifying_finding.strip(),
                "baseline_snapshot": req.baseline_snapshot,
                "micro_action": req.micro_action.strip(),
                "frequency": req.frequency.strip(),
                "success_metric": req.success_metric.strip(),
                "evaluation_due_at": req.evaluation_due_at.strip(),
                "stop_conditions": req.stop_conditions or ["תופעת לוואי או חוסר נוחות"],
            }
        )
        health_audit("intervention.created", req.user_id, {"intervention_id": created["intervention_id"]})
        return {"ok": True, "intervention": created}

    def record_outcome(self, req: InterventionOutcomeRequest) -> dict[str, Any]:
        enforce_user_scope(actor_user_id=req.actor_user_id, target_user_id=req.user_id, action="intervention.outcome")
        notes_clean, _ = sanitize_untrusted_text(req.notes)
        updated = self.repo.update_intervention_outcome(
            user_id=req.user_id,
            intervention_id=req.intervention_id,
            outcome=req.outcome,
            notes=notes_clean or None,
        )
        if not updated:
            return {"ok": False, "error": "intervention_not_found"}
        health_audit(
            "intervention.outcome_recorded",
            req.user_id,
            {"intervention_id": req.intervention_id, "outcome": req.outcome},
        )
        return {"ok": True, "intervention": updated}


class AlertManager:
    """Deterministic alert dispatcher with quiet hours (Asia/Jerusalem), budgets, dedupe, ack & snooze."""

    def __init__(
        self,
        repo: HealthTrackingRepository,
        *,
        timezone_name: str = "Asia/Jerusalem",
        quiet_start: str = "22:00",
        quiet_end: str = "07:00",
        daily_budget: int = DEFAULT_DAILY_ALERT_BUDGET,
        weekly_budget: int = DEFAULT_WEEKLY_ALERT_BUDGET,
    ) -> None:
        self.repo = repo
        self.timezone_name = timezone_name
        self.quiet_start = quiet_start
        self.quiet_end = quiet_end
        self.daily_budget = daily_budget
        self.weekly_budget = weekly_budget

    def emit_alert(
        self,
        *,
        user_id: str,
        alert_key: str,
        rule_id: str,
        severity: str,
        category: str,
        title_he: str,
        body_he: str,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        now = now_utc or datetime.now(timezone.utc)

        # Quiet hours check — acute symptoms bypass quiet hours with needs_review, routine alerts are queued
        in_quiet = is_in_quiet_hours(
            now_utc=now,
            tz_name=self.timezone_name,
            quiet_start=self.quiet_start,
            quiet_end=self.quiet_end,
        )

        # Budget check (sent alerts in last 24h and 7d)
        day_since = (now - timedelta(hours=24)).isoformat().replace("+00:00", "Z")
        week_since = (now - timedelta(days=7)).isoformat().replace("+00:00", "Z")
        sent_24h = [a for a in self.repo.list_alerts(user_id=user_id, since_iso=day_since) if a["status"] == "sent"]
        sent_7d = [a for a in self.repo.list_alerts(user_id=user_id, since_iso=week_since) if a["status"] == "sent"]

        if category == "acute_symptom":
            status = "sent"
        elif in_quiet:
            status = "queued_quiet_hours"
        elif len(sent_24h) >= self.daily_budget or len(sent_7d) >= self.weekly_budget:
            status = "suppressed_budget"
        else:
            status = "sent"

        alert, created = self.repo.save_alert(
            {
                "user_id": user_id,
                "alert_key": alert_key,
                "rule_id": rule_id,
                "severity": severity,
                "category": category,
                "title_he": title_he,
                "body_he": body_he,
                "status": status,
            }
        )
        health_audit(
            "alert.evaluated",
            user_id,
            {"alert_key": alert_key, "rule_id": rule_id, "category": category, "status": alert["status"], "created": created},
        )
        return {"alert": alert, "created": created, "in_quiet_hours": in_quiet}


def build_structured_health_report(
    *,
    user_id: str,
    as_of_date: date,
    metric_analyses: dict[str, dict[str, Any]],
    capabilities: dict[str, Any],
    cross_findings: list[dict[str, Any]],
    active_interventions: list[dict[str, Any]],
    questions: list[dict[str, Any]],
    latest_sync: dict[str, Any] | None,
    acute_symptom_event: dict[str, Any] | None = None,
    answered_context: list[dict[str, Any]] | None = None,
    raw_llm_output: str | dict[str, Any] | None = None,
    sync_lag_minutes: float | None = 5.0,
) -> dict[str, Any]:
    """Build the mandatory 6-section Hebrew report (with acute-symptom priority override)."""
    # Priority Gate: Acute symptom overrides routine report!
    if acute_symptom_event and acute_symptom_event.get("is_acute"):
        rule_eval = evaluate_health_rule(
            event_type="health.acute_symptom",
            user_id=user_id,
            payload={"is_acute": True, "matched_terms": acute_symptom_event.get("acute_red_flags_matched") or []},
        )
        acute_spoken = (
            "דווח תסמין חריף — אני עוצרת את הדוח השגרתי ונותנת קדימות לבטיחות שלך. "
            "המערכת אינה מאבחנת ואינה ניטור חירום: מומלץ לפנות כעת להערכה רפואית מקצועית "
            "(או למוקד חירום אם יש החמרה, כאב חזה, קוצר נשימה או עילפון)."
        )
        return {
            "ok": True,
            "mode": "acute_symptom_priority",
            "routine_report_deferred": True,
            "user_id": user_id,
            "as_of_date": as_of_date.isoformat(),
            "timezone": "Asia/Jerusalem",
            "rule_evaluation": rule_eval,
            "spoken_summary_he": acute_spoken,
            "acute_guidance": {
                "severity": "needs_review",
                "matched_red_flags": acute_symptom_event.get("acute_red_flags_matched") or [],
                "action_he": "פנייה להערכה רפואית מקצועית או מוקד חירום לפי עוצמת התסמין.",
                "disclaimer_he": NON_DIAGNOSTIC_DISCLAIMER_HE,
                "sync_delay_notice_he": SYNC_DELAY_NOTICE_HE,
            },
            "metrics_table": [],
            "key_findings": [],
            "active_interventions": [],
            "questions": [],
            "next_check_at": (as_of_date + timedelta(days=1)).isoformat(),
            "premortem": {
                "risks": ["הסתמכות על כלי מעקב במקום הערכה רפואית דחופה."],
                "limitations": [NON_DIAGNOSTIC_DISCLAIMER_HE],
            },
        }

    # Build Section 2: Metrics table
    caps_metrics = (capabilities or {}).get("metrics") or {}
    metrics_table: list[dict[str, Any]] = []
    for m_type, analysis in metric_analyses.items():
        cap = caps_metrics.get(m_type, {})
        w7 = analysis["windows"]["weekly_7v7"]["current_7d"]
        today_info = analysis["today"]
        metrics_table.append(
            {
                "metric_type": m_type,
                "availability_status": cap.get("status", "supported"),
                "day_state": today_info.get("day_state"),
                "coverage_7d": f"{w7.get('covered_days', 0)}/7",
                "latest_value": today_info.get("value"),
                "weekly_median": w7.get("median"),
                "unit": analysis.get("unit", ""),
                "trend": analysis["shift"]["classification"],
                "source": capabilities.get("source_system", "google_health_v4"),
                "measurement_method": analysis.get("method", "measured"),
                "confidence": analysis.get("confidence", "low"),
            }
        )

    # Include explicitly unavailable metrics (e.g. readiness) so gaps are transparent
    for m_type, cap in caps_metrics.items():
        if m_type not in metric_analyses:
            metrics_table.append(
                {
                    "metric_type": m_type,
                    "availability_status": cap.get("status", "unsupported"),
                    "day_state": "unavailable",
                    "coverage_7d": "0/7",
                    "latest_value": None,
                    "weekly_median": None,
                    "unit": "",
                    "trend": "unavailable",
                    "source": capabilities.get("source_system", "google_health_v4"),
                    "measurement_method": "estimated",
                    "confidence": "insufficient",
                    "reason": cap.get("reason"),
                }
            )

    # Deterministic fallback spoken summary (feminine agent -> masculine user)
    available_count = sum(1 for row in metrics_table if row["latest_value"] is not None or row["weekly_median"] is not None)
    spoken_bits = [
        f"הפקתי עבורך סיכום מעקב בריאות ליום {as_of_date.isoformat()} (שעון ישראל).",
        f"יש נתונים פעילים עבור {available_count} מדדים.",
    ]
    if answered_context:
        spoken_bits.append(f"הפרשנות עודכנה בהתאם ל-{len(answered_context)} תשובות שמסרת לאחרונה.")
    if latest_sync and latest_sync.get("status") == "partial_failure":
        spoken_bits.append("חלק מהמדדים נכשלו בשליפה האחרונה והסתמכתי בהם על הנתון השמור האחרון.")
    if questions:
        spoken_bits.append(f"יש לי שאלה אחת ממוקדת עבורך: {questions[0]['question_text_he']}")
    spoken_bits.append(f"עיכוב סנכרון טיפוסי כ-{round(sync_lag_minutes or 5.0, 1)} דקות; המערכת אינה אבחנה רפואית.")

    deterministic_interp = LLMInterpretationOutput(
        spoken_summary_he=" ".join(spoken_bits)[:690],
        key_observations=[f["summary_he"] for f in cross_findings[:4]],
        alternative_explanations=[
            alt for f in cross_findings for alt in (f.get("alternative_explanations") or [])[:1]
        ][:5],
        what_cannot_be_inferred=[
            lim for f in cross_findings for lim in (f.get("what_cannot_be_inferred") or [])[:1]
        ][:5],
        suggested_questions_he=[q["question_text_he"] for q in questions[:3]],
        contains_medical_diagnosis=False,
        contains_medication_change=False,
    )

    validated_interp, llm_used_fallback, llm_rejection_reason = validate_or_fallback_llm_output(
        raw_llm_output,
        deterministic_fallback=deterministic_interp,
    )

    premortem = {
        "risks": [
            "קו בסיס אישי קצר מ-28 ימים מפחית ביטחון בזיהוי מגמות.",
            "יום נוכחי חלקי או נתון שמגיע באיחור עלולים לשנות סיכום יומי בדיעבד.",
            "מקורות חופפים (Fitbit Charge 6 מול Samsung/Health Connect) עלולים להטות צעדים אם לא מאוחדים.",
        ],
        "limitations": [
            NON_DIAGNOSTIC_DISCLAIMER_HE,
            SYNC_DELAY_NOTICE_HE,
            "Readiness אינו זמין ב-Google Health API v4; טמפרטורת עור היא יחסית בלבד ולא טמפ׳ ליבה.",
        ],
        "sync_lag_minutes": sync_lag_minutes,
        "last_sync_status": latest_sync.get("status") if latest_sync else "never_synced",
        "last_sync_at": latest_sync.get("finished_at") if latest_sync else None,
        "llm_schema_fallback_used": llm_used_fallback,
        "llm_rejection_reason": llm_rejection_reason,
    }

    return {
        "ok": True,
        "mode": "routine_report",
        "routine_report_deferred": False,
        "user_id": user_id,
        "as_of_date": as_of_date.isoformat(),
        "timezone": "Asia/Jerusalem",
        "spoken_summary_he": validated_interp.spoken_summary_he,
        "metrics_table": metrics_table,
        "key_findings": cross_findings,
        "answered_context": answered_context or [],
        "active_interventions": active_interventions[:MAX_ACTIVE_INTERVENTIONS],
        "questions": questions[:MAX_QUESTIONS_PER_TURN],
        "next_check_at": (as_of_date + timedelta(days=1)).isoformat(),
        "premortem": premortem,
    }
