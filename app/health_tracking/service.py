from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.database import init_db, utc_now
from app.health_tracking.adapter import GoogleHealthV4Adapter, HealthDataSourceAdapter, SyncBatchResult
from app.health_tracking.analytics import (
    analyze_cross_metric_patterns,
    classify_confidence,
    compute_metric_windows,
)
from app.health_tracking.dedupe import (
    parse_timestamp_utc,
    resolve_metric_records_for_day,
    to_local_date,
    to_local_datetime,
)
from app.health_tracking.models import (
    InterventionCreateRequest,
    InterventionOutcomeRequest,
    METRIC_SPECS,
    MealLogRequest,
    MorningCheckinRequest,
    ProfileFactRequest,
    QuestionAnswerRequest,
    RawMetricInput,
)
from app.health_tracking.privacy import enforce_user_scope, health_audit
from app.health_tracking.repository import HealthTrackingRepository
from app.health_tracking.user_inputs import (
    load_profile_from_json_file,
    record_meal_log,
    record_morning_checkin,
    save_user_profile_fact,
)
from app.health_tracking.workflows import (
    AlertManager,
    InterventionManager,
    QuestionManager,
    build_structured_health_report,
    evaluate_health_rule,
)


TRACKED_METRICS = (
    "heart_rate",
    "resting_heart_rate",
    "hrv",
    "spo2",
    "respiratory_rate",
    "skin_temperature_delta",
    "sleep_duration",
    "steps",
    "active_zone_minutes",
    "exercise",
)


class HealthTrackingService:
    """End-to-end Health Tracking ('מעקב בריאות') agent service inside Compass."""

    def __init__(
        self,
        *,
        adapter: HealthDataSourceAdapter | None = None,
        repo: HealthTrackingRepository | None = None,
        timezone_name: str = "Asia/Jerusalem",
        quiet_start: str = "22:00",
        quiet_end: str = "07:00",
    ) -> None:
        init_db()
        self.repo = repo or HealthTrackingRepository()
        self.adapter = adapter
        self.timezone_name = timezone_name
        self.questions = QuestionManager(self.repo)
        self.interventions = InterventionManager(self.repo)
        self.alerts = AlertManager(
            self.repo,
            timezone_name=timezone_name,
            quiet_start=quiet_start,
            quiet_end=quiet_end,
        )

    def _get_adapter(self) -> HealthDataSourceAdapter:
        if self.adapter is None:
            self.adapter = GoogleHealthV4Adapter(timezone_name=self.timezone_name)
        return self.adapter

    def get_capabilities(self) -> dict[str, Any]:
        return self._get_adapter().get_capabilities().model_dump(mode="json")

    def ingest_raw_records(
        self,
        *,
        user_id: str,
        records: list[RawMetricInput],
        now_utc: datetime | None = None,
        failed_metrics: dict[str, dict[str, Any]] | None = None,
        unavailable_metrics: dict[str, str] | None = None,
        window_days: int = 7,
        as_of_date: date | None = None,
    ) -> dict[str, Any]:
        """Store raw records (without overwriting source), resolve duplicates/conflicts, and recompute daily summaries."""
        now = now_utc or datetime.now(timezone.utc)
        today_local = as_of_date or to_local_datetime(now, tz_name=self.timezone_name).date()

        ingested = 0
        deduped = 0
        touched_pairs: set[tuple[str, str]] = set()
        for rec in records:
            _, is_new = self.repo.insert_raw_metric(rec)
            if is_new:
                ingested += 1
            else:
                deduped += 1
            # Partition local_date by Asia/Jerusalem DST-aware end_time (for sleep) or start_time
            ref_ts = rec.end_time if rec.metric_type == "sleep_duration" else rec.start_time
            if rec.metric_type == "sleep_duration" and rec.value_json.get("civil_end_date"):
                local_d = str(rec.value_json["civil_end_date"])[:10]
            else:
                local_d = to_local_date(ref_ts, tz_name=self.timezone_name)
            touched_pairs.add((local_d, rec.metric_type))

        # Recompute summaries for every touched (local_date, metric_type)
        conflicts: list[dict[str, Any]] = []
        late_updates: list[dict[str, Any]] = []

        # Group all raw metrics (including previously stored ones) by (local_date, metric_type)
        start_cut = (today_local - timedelta(days=max(window_days, 14) + 2)).isoformat()
        all_raw = self.repo.list_raw_metrics(user_id=user_id, start_time_gte=start_cut, include_superseded=True)
        grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for r in all_raw:
            m = r["metric_type"]
            if m not in TRACKED_METRICS:
                continue
            ref_ts = r["end_time"] if m == "sleep_duration" else r["start_time"]
            if m == "sleep_duration" and (r.get("value_json") or {}).get("civil_end_date"):
                ld = str(r["value_json"]["civil_end_date"])[:10]
            else:
                ld = to_local_date(ref_ts, tz_name=self.timezone_name)
            grouped.setdefault((ld, m), []).append(r)

        for ld, m in sorted(touched_pairs):
            if m not in TRACKED_METRICS:
                continue
            recs = grouped.get((ld, m), [])
            resolved = resolve_metric_records_for_day(metric_type=m, records=recs)
            for loser_id, winner_id in resolved["superseded_pairs"]:
                self.repo.mark_raw_metric_superseded(loser_id, winner_id)
            conflicts.extend(resolved["conflicts"])

            spec = METRIC_SPECS.get(m, {})
            is_today = ld == today_local.isoformat()
            local_now = to_local_datetime(now, tz_name=self.timezone_name)
            is_partial = is_today and (local_now.hour < 23) and (spec.get("is_cumulative") or m == "heart_rate")

            active_recs = resolved["active_records"]
            latest_end = max((parse_timestamp_utc(r["end_time"]) for r in active_recs), default=None)
            freshness_min = (
                round(max(0.0, (now - latest_end).total_seconds() / 60.0), 1)
                if latest_end is not None
                else None
            )
            expected = int(spec.get("expected_samples_per_day", 1))
            actual = len(active_recs)
            # For rolled-up daily single-point metrics, treat 1 daily rollup record as full day unless partial
            cov_ratio = min(1.0, round(actual / max(1, expected), 2)) if actual > 0 else 0.0
            if actual == 1 and any(str(r.get("source_record_id") or "").startswith(("steps:", "hr:", "azm:", "rhr:", "hrv:", "spo2:", "resp:", "temp:")) for r in active_recs):
                cov_ratio = 0.5 if is_partial else 1.0

            day_state = "partial_today" if is_partial else "completed"
            conf = classify_confidence(covered_days=1, window_days=1, is_partial_day=is_partial) if resolved["aggregated_value"] is not None else "insufficient"

            up = self.repo.upsert_daily_summary(
                {
                    "user_id": user_id,
                    "local_date": ld,
                    "timezone": self.timezone_name,
                    "metric_type": m,
                    "value": resolved["aggregated_value"],
                    "value_json": {
                        "active_record_count": len(active_recs),
                        "superseded_count": len(resolved["superseded_pairs"]),
                        "conflicts": resolved["conflicts"],
                        "union_minutes": resolved["union_minutes"],
                    },
                    "measurement_method": spec.get("method", "measured"),
                    "source_priority_used": resolved["source_priority_used"],
                    "day_state": day_state,
                    "is_partial_day": is_partial,
                    "expected_samples": expected,
                    "actual_samples": actual,
                    "coverage_ratio": cov_ratio,
                    "freshness_minutes": freshness_min,
                    "confidence_level": conf,
                    "baseline_version": "mad-v1",
                    "last_source_sync_at": now.isoformat().replace("+00:00", "Z"),
                }
            )
            if up.get("late_update"):
                late_updates.append({"local_date": ld, "metric_type": m, "revision": up["revision"]})

        # Explicitly mark failed or unavailable metrics on today's summary without overwriting existing valid data with 0
        for m, err_info in (failed_metrics or {}).items():
            if m not in TRACKED_METRICS:
                continue
            existing = self.repo.list_daily_summaries(
                user_id=user_id,
                metric_type=m,
                start_date=today_local.isoformat(),
                end_date=today_local.isoformat(),
            )
            if not existing:
                self.repo.upsert_daily_summary(
                    {
                        "user_id": user_id,
                        "local_date": today_local.isoformat(),
                        "timezone": self.timezone_name,
                        "metric_type": m,
                        "value": None,
                        "value_json": {"error_category": err_info.get("error_category")},
                        "measurement_method": METRIC_SPECS.get(m, {}).get("method", "measured"),
                        "day_state": "api_failed",
                        "is_partial_day": True,
                        "expected_samples": int(METRIC_SPECS.get(m, {}).get("expected_samples_per_day", 1)),
                        "actual_samples": 0,
                        "coverage_ratio": 0.0,
                        "confidence_level": "insufficient",
                        "last_source_sync_at": now.isoformat().replace("+00:00", "Z"),
                    }
                )

        for m, reason in (unavailable_metrics or {}).items():
            if m not in TRACKED_METRICS:
                continue
            existing = self.repo.list_daily_summaries(
                user_id=user_id,
                metric_type=m,
                start_date=today_local.isoformat(),
                end_date=today_local.isoformat(),
            )
            if not existing:
                self.repo.upsert_daily_summary(
                    {
                        "user_id": user_id,
                        "local_date": today_local.isoformat(),
                        "timezone": self.timezone_name,
                        "metric_type": m,
                        "value": None,
                        "value_json": {"unavailable_reason": reason},
                        "measurement_method": METRIC_SPECS.get(m, {}).get("method", "measured"),
                        "day_state": "unavailable",
                        "is_partial_day": True,
                        "expected_samples": int(METRIC_SPECS.get(m, {}).get("expected_samples_per_day", 1)),
                        "actual_samples": 0,
                        "coverage_ratio": 0.0,
                        "confidence_level": "insufficient",
                        "last_source_sync_at": now.isoformat().replace("+00:00", "Z"),
                    }
                )

        return {
            "records_ingested": ingested,
            "records_deduped": deduped,
            "conflicts": conflicts,
            "late_updates": late_updates,
        }

    def sync_and_evaluate(
        self,
        *,
        user_id: str = "moshe",
        actor_user_id: str | None = None,
        days: int = 7,
        end_date: date | None = None,
        metrics: list[str] | None = None,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        enforce_user_scope(actor_user_id=actor_user_id, target_user_id=user_id, action="health.sync")
        now = now_utc or datetime.now(timezone.utc)
        started_at = now.isoformat().replace("+00:00", "Z")
        adapter = self._get_adapter()

        batch: SyncBatchResult = adapter.fetch_metrics(
            user_id=user_id,
            days=days,
            end_date=end_date or to_local_datetime(now, tz_name=self.timezone_name).date(),
            metrics=metrics,
        )

        # Record read-only consent status cleanly
        caps = adapter.get_capabilities()
        if caps.scopes_granted:
            if not self.repo.list_consents(user_id=user_id):
                self.repo.record_consent(
                    user_id=user_id,
                    source_system=adapter.source_system,
                    scopes=caps.scopes_granted,
                    status="active",
                )

        ingest_res = self.ingest_raw_records(
            user_id=user_id,
            records=batch.records,
            now_utc=now,
            failed_metrics=batch.metrics_failed,
            unavailable_metrics=batch.metrics_unavailable,
            window_days=days,
            as_of_date=end_date or to_local_datetime(now, tz_name=self.timezone_name).date(),
        )

        finished_at = utc_now()
        run_id = self.repo.save_sync_run(
            {
                "user_id": user_id,
                "source_system": batch.source_system,
                "window_start": batch.window_start,
                "window_end": batch.window_end,
                "status": batch.status,
                "metrics_succeeded": batch.metrics_succeeded,
                "metrics_failed": batch.metrics_failed,
                "error_category": batch.error_category,
                "error_summary_redacted": batch.error_summary_redacted,
                "records_ingested": ingest_res["records_ingested"],
                "records_deduped": ingest_res["records_deduped"],
                "late_updates_count": len(ingest_res["late_updates"]),
                "fallback_short_window_used": batch.fallback_short_window_used,
                "started_at": started_at,
                "finished_at": finished_at,
            }
        )

        # Run deterministic Rules Engine evaluation
        rule_eval = evaluate_health_rule(
            event_type="health.sync_completed",
            user_id=user_id,
            payload={
                "status": batch.status,
                "records_ingested": ingest_res["records_ingested"],
                "failed_count": len(batch.metrics_failed),
            },
        )

        emitted_alerts: list[dict[str, Any]] = []
        if batch.status == "auth_expired":
            emitted_alerts.append(
                self.alerts.emit_alert(
                    user_id=user_id,
                    alert_key=f"auth_expired:{user_id}:{batch.window_end}",
                    rule_id="HEALTH-002",
                    severity="attention",
                    category="stale_sync",
                    title_he="נדרש חידוש הרשאת Google Health",
                    body_he="פג תוקף ההרשאה באמצע סנכרון; המערכת נשענת כרגע על נתונים שמורים עד לאישור מחדש.",
                    now_utc=now,
                )
            )
        elif batch.status in {"transient_error", "rate_limited", "permanent_error"}:
            emitted_alerts.append(
                self.alerts.emit_alert(
                    user_id=user_id,
                    alert_key=f"sync_fail:{user_id}:{batch.window_end}",
                    rule_id="HEALTH-002",
                    severity="info",
                    category="no_data",
                    title_he="כשל זמני בשליפת נתוני בריאות",
                    body_he="שליפת חלק או כל הנתונים נכשלה; אין בכך אינדיקציה לחריגה במדדים. המערכת נשענת על הנתונים השמורים.",
                    now_utc=now,
                )
            )

        health_audit(
            "sync.completed",
            user_id,
            {
                "run_id": run_id,
                "status": batch.status,
                "succeeded_count": len(batch.metrics_succeeded),
                "failed_count": len(batch.metrics_failed),
                "fallback_short_window_used": batch.fallback_short_window_used,
            },
        )
        return {
            "ok": batch.status in {"success", "partial_failure"},
            "run_id": run_id,
            "status": batch.status,
            "metrics_succeeded": batch.metrics_succeeded,
            "metrics_unavailable": batch.metrics_unavailable,
            "metrics_failed": batch.metrics_failed,
            "fallback_short_window_used": batch.fallback_short_window_used,
            "records_ingested": ingest_res["records_ingested"],
            "records_deduped": ingest_res["records_deduped"],
            "conflicts": ingest_res["conflicts"],
            "late_updates": ingest_res["late_updates"],
            "rule_evaluation": rule_eval,
            "alerts": emitted_alerts,
            "using_cached_data_fallback": batch.status != "success",
        }

    def generate_report(
        self,
        *,
        user_id: str = "moshe",
        actor_user_id: str | None = None,
        as_of_date: date | None = None,
        now_utc: datetime | None = None,
        max_questions: int = 1,
        raw_llm_output: str | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        enforce_user_scope(actor_user_id=actor_user_id, target_user_id=user_id, action="health.report")
        now = now_utc or datetime.now(timezone.utc)
        ref_date = as_of_date or to_local_datetime(now, tz_name=self.timezone_name).date()

        # Check recent morning checkins for acute symptoms (last 24h)
        since_24h = (now - timedelta(hours=24)).isoformat().replace("+00:00", "Z")
        recent_checkins = self.repo.list_raw_metrics(
            user_id=user_id,
            metric_type="morning_checkin",
            start_time_gte=since_24h,
        )
        acute_event = next(
            (r["value_json"] for r in reversed(recent_checkins) if (r.get("value_json") or {}).get("is_acute")),
            None,
        )

        start_90 = (ref_date - timedelta(days=89)).isoformat()
        summaries = self.repo.list_daily_summaries(
            user_id=user_id,
            start_date=start_90,
            end_date=ref_date.isoformat(),
        )
        metric_analyses = {
            m: compute_metric_windows(metric_type=m, daily_summaries=summaries, as_of_date=ref_date)
            for m in TRACKED_METRICS
        }

        profile_facts = self.repo.list_profile_facts(user_id=user_id)
        recent_symptoms_payloads = [r["value_json"] for r in recent_checkins if isinstance(r.get("value_json"), dict)]
        cross_findings = analyze_cross_metric_patterns(
            metric_analyses=metric_analyses,
            recent_symptoms=recent_symptoms_payloads,
            profile_facts=profile_facts,
        )

        # Incorporate recently answered questions into interpretation!
        answered_qs = [
            {
                "question_id": q["question_id"],
                "topic_key": q["topic_key"],
                "answer_type": q["answer_type"],
                "answer_value": q["answer_value"],
            }
            for q in self.repo.list_questions(user_id=user_id, statuses=("answered",))
            if q.get("answer_type") in {"choice", "correction"}
        ]
        if answered_qs:
            cross_findings.append(
                {
                    "finding_id": "user_answer_context_applied",
                    "status_label": "reported",
                    "summary_he": f"הפרשנות עודכנה לפי תשובתך ({answered_qs[0]['topic_key']}): {answered_qs[0]['answer_value']}.",
                    "alternative_explanations": ["הקשר מדווח מסייע להבדיל בין שינוי אורח חיים לשינוי מתמשך."],
                    "limitations": ["מבוסס על דיווח עצמי."],
                    "what_cannot_be_inferred": ["אינו מהווה אישור או שלילה רפואית."],
                }
            )

        # Build candidate conditional questions (only when answer changes interpretation/decision!)
        candidate_questions: list[dict[str, Any]] = []
        sleep_7 = metric_analyses["sleep_duration"]["windows"]["weekly_7v7"]["current_7d"]
        if int(sleep_7.get("covered_days", 0)) < 5:
            candidate_questions.append(
                {
                    "topic_key": "missing_sleep_nights_reason",
                    "question_text_he": "בכמה מהלילות האחרונים אין תיעוד שינה — האם הצמיד לא היה על היד או שהיה סנכרון מאוחר? (לא נענד / עיכוב סנכרון / לא יודע)",
                    "trigger_reason": "sleep_coverage_below_5_of_7",
                    "missing_info": "wear_vs_sync_gap",
                    "decision_impacted": "distinguish_no_wear_from_sync_issue",
                    "urgency": "low",
                    "cooldown_hours": 72,
                }
            )
        if any(f["finding_id"] == "cross_physiological_load" for f in cross_findings):
            candidate_questions.append(
                {
                    "topic_key": "sustained_load_context",
                    "question_text_he": "ביומיים האחרונים יש שינוי מתמשך במדדי התאוששות — האם היה עומס חריג, נסיעה או תחושה פיזית שונה? (עומס / נסיעה / תסמין / לא)",
                    "trigger_reason": "cross_physiological_load",
                    "missing_info": "confounder_context",
                    "decision_impacted": "adjust_baseline_confounder_annotation",
                    "urgency": "medium",
                    "cooldown_hours": 48,
                }
            )

        selected_questions = (
            []
            if acute_event
            else self.questions.select_questions_for_turn(
                user_id=user_id,
                candidates=candidate_questions,
                now_utc=now,
                max_questions=max_questions,
            )
        )

        # Trigger HEALTH-003 alert if any metric has sustained shift >= 2 days
        for m_type, analysis in metric_analyses.items():
            shift = analysis["shift"]
            if shift["classification"] == "sustained_shift":
                evaluate_health_rule(
                    event_type="health.metric_anomaly",
                    user_id=user_id,
                    payload={"metric_type": m_type, "sustained_days": shift["sustained_days"], "has_data": True},
                )
                self.alerts.emit_alert(
                    user_id=user_id,
                    alert_key=f"shift:{user_id}:{m_type}:{ref_date.isoformat()}",
                    rule_id="HEALTH-003",
                    severity="attention",
                    category="metric_anomaly",
                    title_he=f"שינוי מתמשך במדד {m_type}",
                    body_he=f"זוהה שינוי מתמשך ({shift['sustained_days']} ימים) מול קו הבסיס האישי. לא מדובר באבחנה רפואית.",
                    now_utc=now,
                )

        latest_sync = self.repo.latest_sync_run(user_id=user_id)
        caps = self.get_capabilities()
        active_interventions = self.repo.list_interventions(user_id=user_id, active_only=True)

        report = build_structured_health_report(
            user_id=user_id,
            as_of_date=ref_date,
            metric_analyses=metric_analyses,
            capabilities=caps,
            cross_findings=cross_findings,
            active_interventions=active_interventions,
            questions=selected_questions,
            latest_sync=latest_sync,
            acute_symptom_event=acute_event,
            answered_context=answered_qs,
            raw_llm_output=raw_llm_output,
            sync_lag_minutes=caps.get("typical_sync_lag_minutes"),
        )
        health_audit("report.generated", user_id, {"mode": report["mode"], "as_of_date": ref_date.isoformat()})
        return report

    # Thin delegators for clean API & agent wiring
    def add_profile_fact(self, req: ProfileFactRequest) -> dict[str, Any]:
        return save_user_profile_fact(self.repo, req)

    def load_profile_file(self, *, file_path: Path, user_id: str, actor_user_id: str | None = None) -> dict[str, Any]:
        return load_profile_from_json_file(self.repo, file_path=file_path, user_id=user_id, actor_user_id=actor_user_id)

    def log_meal(self, req: MealLogRequest) -> dict[str, Any]:
        return record_meal_log(self.repo, req)

    def log_morning_checkin(self, req: MorningCheckinRequest) -> dict[str, Any]:
        res = record_morning_checkin(self.repo, req)
        if res.get("is_acute"):
            evaluate_health_rule(
                event_type="health.acute_symptom",
                user_id=req.user_id,
                payload={"is_acute": True, "matched_terms": res.get("acute_red_flags_matched") or []},
            )
            self.alerts.emit_alert(
                user_id=req.user_id,
                alert_key=f"acute:{req.user_id}:{res['record_id']}",
                rule_id="HEALTH-004",
                severity="needs_review",
                category="acute_symptom",
                title_he="תסמין חריף דווח — קדימות להערכה רפואית",
                body_he=res["spoken_summary_he"],
            )
        return res

    def answer_question(self, req: QuestionAnswerRequest, *, now_utc: datetime | None = None) -> dict[str, Any]:
        return self.questions.answer_question(req, now_utc=now_utc)

    def create_intervention(self, req: InterventionCreateRequest) -> dict[str, Any]:
        return self.interventions.create_intervention(req)

    def record_intervention_outcome(self, req: InterventionOutcomeRequest) -> dict[str, Any]:
        return self.interventions.record_outcome(req)

    def erase_user_data(self, *, user_id: str, actor_user_id: str | None = None, reason: str = "user_erasure_request") -> dict[str, Any]:
        enforce_user_scope(actor_user_id=actor_user_id, target_user_id=user_id, action="privacy.erase")
        return self.repo.erase_user_data(user_id=user_id, reason=reason)
