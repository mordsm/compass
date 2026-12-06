from __future__ import annotations

import hashlib
from typing import Any

from app.database import db, json_dump, json_load, resource_id, utc_now
from app.health_tracking.models import RawMetricInput
from app.health_tracking.privacy import health_audit


def compute_dedupe_key(
    *,
    user_id: str,
    source_system: str,
    source_device: str | None,
    metric_type: str,
    start_time: str,
    end_time: str,
    source_record_id: str | None = None,
) -> str:
    raw = "|".join(
        [
            user_id.strip(),
            source_system.strip().lower(),
            (source_device or "").strip().lower(),
            metric_type.strip().lower(),
            start_time.strip(),
            end_time.strip(),
            (source_record_id or "").strip(),
        ]
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


class HealthTrackingRepository:
    """Deterministic persistence layer for the Compass Health Tracking agent."""

    # --- raw_metrics ---
    def insert_raw_metric(self, item: RawMetricInput) -> tuple[str, bool]:
        """Append raw metric without overwriting source; returns (id, inserted_new)."""
        dkey = item.dedupe_key or compute_dedupe_key(
            user_id=item.user_id,
            source_system=item.source_system,
            source_device=item.source_device,
            metric_type=item.metric_type,
            start_time=item.start_time,
            end_time=item.end_time,
            source_record_id=item.source_record_id,
        )
        with db() as conn:
            existing = conn.execute(
                "select id from raw_metrics where dedupe_key = ?",
                (dkey,),
            ).fetchone()
            if existing:
                return str(existing["id"]), False
            rec_id = resource_id("rm")
            conn.execute(
                """
                insert into raw_metrics
                (id, user_id, source_system, source_device, source_record_id, metric_type, unit,
                 start_time, end_time, value, value_json, measurement_method, quality_flag,
                 raw_payload, ingested_at, dedupe_key, superseded_by)
                values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rec_id,
                    item.user_id,
                    item.source_system,
                    item.source_device,
                    item.source_record_id,
                    item.metric_type,
                    item.unit,
                    item.start_time,
                    item.end_time,
                    item.value,
                    json_dump(item.value_json),
                    item.measurement_method,
                    item.quality_flag,
                    json_dump(item.raw_payload),
                    utc_now(),
                    dkey,
                    None,
                ),
            )
        return rec_id, True

    def mark_raw_metric_superseded(self, superseded_id: str, winner_id: str) -> None:
        if superseded_id == winner_id:
            return
        with db() as conn:
            conn.execute(
                "update raw_metrics set superseded_by = ? where id = ? and (superseded_by is null or superseded_by != ?)",
                (winner_id, superseded_id, winner_id),
            )

    def list_raw_metrics(
        self,
        *,
        user_id: str,
        metric_type: str | None = None,
        start_time_gte: str | None = None,
        include_superseded: bool = False,
    ) -> list[dict[str, Any]]:
        clauses = ["user_id = ?"]
        params: list[Any] = [user_id]
        if metric_type:
            clauses.append("metric_type = ?")
            params.append(metric_type)
        if start_time_gte:
            clauses.append("end_time >= ?")
            params.append(start_time_gte)
        if not include_superseded:
            clauses.append("superseded_by is null")
        sql = f"select * from raw_metrics where {' and '.join(clauses)} order by start_time asc"
        with db() as conn:
            rows = conn.execute(sql, params).fetchall()
        result: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["value_json"] = json_load(d.get("value_json"), {})
            d["raw_payload"] = json_load(d.get("raw_payload"), {})
            result.append(d)
        return result

    # --- daily_summaries ---
    def upsert_daily_summary(self, summary: dict[str, Any]) -> dict[str, Any]:
        """Upsert daily summary and detect late-arriving material updates to existing summaries."""
        now = utc_now()
        user_id = summary["user_id"]
        local_date = summary["local_date"]
        metric_type = summary["metric_type"]

        with db() as conn:
            existing = conn.execute(
                "select * from daily_summaries where user_id = ? and local_date = ? and metric_type = ?",
                (user_id, local_date, metric_type),
            ).fetchone()
            if existing:
                old_val = existing["value"]
                new_val = summary.get("value")
                changed = (old_val != new_val) or (
                    json_dump(summary.get("value_json", {})) != existing["value_json"]
                )
                revision = int(existing["revision"]) + (1 if changed else 0)
                day_state = summary.get("day_state", existing["day_state"])
                if changed and existing["day_state"] in {"completed", "device_not_worn_unverified", "api_failed"} and summary.get("is_partial_day", 0) == 0:
                    day_state = "late_arrived"
                conn.execute(
                    """
                    update daily_summaries
                    set timezone = ?, value = ?, value_json = ?, measurement_method = ?,
                        source_priority_used = ?, day_state = ?, is_partial_day = ?,
                        expected_samples = ?, actual_samples = ?, coverage_ratio = ?,
                        freshness_minutes = ?, confidence_level = ?, baseline_version = ?,
                        last_source_sync_at = ?, revision = ?, updated_at = ?
                    where id = ?
                    """,
                    (
                        summary.get("timezone", "Asia/Jerusalem"),
                        new_val,
                        json_dump(summary.get("value_json", {})),
                        summary.get("measurement_method", "measured"),
                        summary.get("source_priority_used"),
                        day_state,
                        1 if summary.get("is_partial_day") else 0,
                        int(summary.get("expected_samples", 1)),
                        int(summary.get("actual_samples", 0)),
                        float(summary.get("coverage_ratio", 0.0)),
                        summary.get("freshness_minutes"),
                        summary.get("confidence_level", "low"),
                        summary.get("baseline_version", "mad-v1"),
                        summary.get("last_source_sync_at"),
                        revision,
                        now,
                        existing["id"],
                    ),
                )
                return {
                    "id": existing["id"],
                    "changed": changed,
                    "late_update": day_state == "late_arrived" and changed,
                    "revision": revision,
                    "day_state": day_state,
                }

            sid = resource_id("ds")
            conn.execute(
                """
                insert into daily_summaries
                (id, user_id, local_date, timezone, metric_type, value, value_json,
                 measurement_method, source_priority_used, day_state, is_partial_day,
                 expected_samples, actual_samples, coverage_ratio, freshness_minutes,
                 confidence_level, baseline_version, last_source_sync_at, revision, updated_at)
                values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sid,
                    user_id,
                    local_date,
                    summary.get("timezone", "Asia/Jerusalem"),
                    metric_type,
                    summary.get("value"),
                    json_dump(summary.get("value_json", {})),
                    summary.get("measurement_method", "measured"),
                    summary.get("source_priority_used"),
                    summary.get("day_state", "completed"),
                    1 if summary.get("is_partial_day") else 0,
                    int(summary.get("expected_samples", 1)),
                    int(summary.get("actual_samples", 0)),
                    float(summary.get("coverage_ratio", 0.0)),
                    summary.get("freshness_minutes"),
                    summary.get("confidence_level", "low"),
                    summary.get("baseline_version", "mad-v1"),
                    summary.get("last_source_sync_at"),
                    1,
                    now,
                ),
            )
            return {
                "id": sid,
                "changed": True,
                "late_update": False,
                "revision": 1,
                "day_state": summary.get("day_state", "completed"),
            }

    def list_daily_summaries(
        self,
        *,
        user_id: str,
        metric_type: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses = ["user_id = ?"]
        params: list[Any] = [user_id]
        if metric_type:
            clauses.append("metric_type = ?")
            params.append(metric_type)
        if start_date:
            clauses.append("local_date >= ?")
            params.append(start_date)
        if end_date:
            clauses.append("local_date <= ?")
            params.append(end_date)
        sql = f"select * from daily_summaries where {' and '.join(clauses)} order by local_date asc, metric_type asc"
        with db() as conn:
            rows = conn.execute(sql, params).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["value_json"] = json_load(d.get("value_json"), {})
            d["is_partial_day"] = bool(d.get("is_partial_day"))
            out.append(d)
        return out

    # --- user_profile ---
    def save_profile_fact(self, fact: dict[str, Any]) -> dict[str, Any]:
        now = utc_now()
        fid = fact.get("id") or resource_id("pf")
        with db() as conn:
            conn.execute(
                """
                insert into user_profile
                (id, user_id, fact_type, fact_key, fact_value, source, recorded_at,
                 verified_by, verification_level, subject_verified_self, expires_at,
                 deleted_at, updated_at)
                values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    fid,
                    fact["user_id"],
                    fact["fact_type"],
                    fact["fact_key"],
                    fact["fact_value"],
                    fact.get("source", "user_manual"),
                    fact.get("recorded_at") or now,
                    fact.get("verified_by", "user"),
                    fact.get("verification_level", "user_confirmed"),
                    1 if fact.get("subject_verified_self", True) else 0,
                    fact.get("expires_at"),
                    None,
                    now,
                ),
            )
        health_audit(
            "profile.fact_saved",
            fact["user_id"],
            {
                "fact_id": fid,
                "fact_type": fact["fact_type"],
                "fact_key": fact["fact_key"],
                "verification_level": fact.get("verification_level", "user_confirmed"),
            },
        )
        return {"id": fid, "status": "saved"}

    def list_profile_facts(self, *, user_id: str, fact_type: str | None = None) -> list[dict[str, Any]]:
        clauses = ["user_id = ?", "deleted_at is null"]
        params: list[Any] = [user_id]
        if fact_type:
            clauses.append("fact_type = ?")
            params.append(fact_type)
        sql = f"select * from user_profile where {' and '.join(clauses)} order by recorded_at desc"
        with db() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    # --- question_state ---
    def upsert_question(self, q: dict[str, Any]) -> dict[str, Any]:
        now = utc_now()
        with db() as conn:
            existing = conn.execute(
                "select * from question_state where user_id = ? and topic_key = ? and status in ('open', 'asked', 'snoozed')",
                (q["user_id"], q["topic_key"]),
            ).fetchone()
            if existing:
                return dict(existing)
            qid = q.get("question_id") or resource_id("hq")
            conn.execute(
                """
                insert into question_state
                (question_id, user_id, topic_key, question_text_he, trigger_reason, missing_info,
                 decision_impacted, urgency, status, answer_value, answer_type, answer_valid_until,
                 cooldown_hours, last_asked_at, answered_at, asked_count, created_at, updated_at)
                values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    qid,
                    q["user_id"],
                    q["topic_key"],
                    q["question_text_he"],
                    q["trigger_reason"],
                    q["missing_info"],
                    q["decision_impacted"],
                    q.get("urgency", "medium"),
                    q.get("status", "open"),
                    None,
                    None,
                    None,
                    int(q.get("cooldown_hours", 48)),
                    q.get("last_asked_at"),
                    None,
                    int(q.get("asked_count", 0)),
                    now,
                    now,
                ),
            )
            row = conn.execute("select * from question_state where question_id = ?", (qid,)).fetchone()
            return dict(row)

    def mark_question_asked(self, question_id: str, *, asked_at: str) -> None:
        with db() as conn:
            conn.execute(
                """
                update question_state
                set status = 'asked', last_asked_at = ?, asked_count = asked_count + 1, updated_at = ?
                where question_id = ?
                """,
                (asked_at, utc_now(), question_id),
            )

    def answer_question(
        self,
        *,
        user_id: str,
        question_id: str,
        answer_type: str,
        answer_value: str | None,
        valid_until: str | None,
    ) -> dict[str, Any] | None:
        now = utc_now()
        status_map = {
            "choice": "answered",
            "correction": "answered",
            "unknown": "answered",
            "not_now": "snoozed",
        }
        new_status = status_map.get(answer_type, "answered")
        with db() as conn:
            existing = conn.execute(
                "select * from question_state where question_id = ? and user_id = ?",
                (question_id, user_id),
            ).fetchone()
            if not existing:
                return None
            conn.execute(
                """
                update question_state
                set status = ?, answer_type = ?, answer_value = ?, answer_valid_until = ?,
                    answered_at = ?, updated_at = ?
                where question_id = ? and user_id = ?
                """,
                (new_status, answer_type, answer_value, valid_until, now, now, question_id, user_id),
            )
            row = conn.execute("select * from question_state where question_id = ?", (question_id,)).fetchone()
            return dict(row)

    def list_questions(self, *, user_id: str, statuses: tuple[str, ...] | None = None) -> list[dict[str, Any]]:
        clauses = ["user_id = ?"]
        params: list[Any] = [user_id]
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            clauses.append(f"status in ({placeholders})")
            params.extend(statuses)
        sql = f"select * from question_state where {' and '.join(clauses)} order by created_at desc"
        with db() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    # --- active_interventions ---
    def create_intervention(self, item: dict[str, Any]) -> dict[str, Any]:
        now = utc_now()
        iid = item.get("intervention_id") or resource_id("hi")
        with db() as conn:
            conn.execute(
                """
                insert into active_interventions
                (intervention_id, user_id, title, justifying_finding, baseline_snapshot_json,
                 micro_action, frequency, success_metric, evaluation_due_at, stop_conditions_json,
                 status, execution_outcome, notes, created_at, updated_at)
                values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    iid,
                    item["user_id"],
                    item["title"],
                    item["justifying_finding"],
                    json_dump(item.get("baseline_snapshot", {})),
                    item["micro_action"],
                    item["frequency"],
                    item["success_metric"],
                    item["evaluation_due_at"],
                    json_dump(item.get("stop_conditions", [])),
                    item.get("status", "active"),
                    item.get("execution_outcome", "not_done"),
                    item.get("notes"),
                    now,
                    now,
                ),
            )
            row = conn.execute("select * from active_interventions where intervention_id = ?", (iid,)).fetchone()
        return self._decode_intervention(dict(row))

    def update_intervention_outcome(
        self,
        *,
        user_id: str,
        intervention_id: str,
        outcome: str,
        notes: str | None = None,
    ) -> dict[str, Any] | None:
        now = utc_now()
        new_status = "stopped_side_effect" if outcome == "stopped_side_effect" else (
            "stopped_ineffective" if outcome == "done_no_effect" else (
                "completed" if outcome == "done_helpful" else "active"
            )
        )
        with db() as conn:
            existing = conn.execute(
                "select * from active_interventions where intervention_id = ? and user_id = ?",
                (intervention_id, user_id),
            ).fetchone()
            if not existing:
                return None
            conn.execute(
                """
                update active_interventions
                set execution_outcome = ?, status = ?, notes = ?, updated_at = ?
                where intervention_id = ? and user_id = ?
                """,
                (outcome, new_status, notes, now, intervention_id, user_id),
            )
            row = conn.execute(
                "select * from active_interventions where intervention_id = ?",
                (intervention_id,),
            ).fetchone()
        return self._decode_intervention(dict(row))

    def list_interventions(self, *, user_id: str, active_only: bool = True) -> list[dict[str, Any]]:
        sql = "select * from active_interventions where user_id = ?"
        params: list[Any] = [user_id]
        if active_only:
            sql += " and status = 'active'"
        sql += " order by created_at asc"
        with db() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._decode_intervention(dict(r)) for r in rows]

    @staticmethod
    def _decode_intervention(row: dict[str, Any]) -> dict[str, Any]:
        row["baseline_snapshot"] = json_load(row.get("baseline_snapshot_json"), {})
        row["stop_conditions"] = json_load(row.get("stop_conditions_json"), [])
        return row

    # --- sync_runs ---
    def save_sync_run(self, run: dict[str, Any]) -> str:
        rid = run.get("run_id") or resource_id("hsync")
        with db() as conn:
            conn.execute(
                """
                insert into sync_runs
                (run_id, user_id, source_system, window_start, window_end, status,
                 metrics_succeeded_json, metrics_failed_json, error_category,
                 error_summary_redacted, records_ingested, records_deduped,
                 late_updates_count, fallback_short_window_used, started_at, finished_at)
                values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rid,
                    run["user_id"],
                    run["source_system"],
                    run["window_start"],
                    run["window_end"],
                    run["status"],
                    json_dump(run.get("metrics_succeeded", [])),
                    json_dump(run.get("metrics_failed", {})),
                    run.get("error_category"),
                    run.get("error_summary_redacted"),
                    int(run.get("records_ingested", 0)),
                    int(run.get("records_deduped", 0)),
                    int(run.get("late_updates_count", 0)),
                    1 if run.get("fallback_short_window_used") else 0,
                    run["started_at"],
                    run["finished_at"],
                ),
            )
        return rid

    def latest_sync_run(self, *, user_id: str) -> dict[str, Any] | None:
        with db() as conn:
            row = conn.execute(
                "select * from sync_runs where user_id = ? order by finished_at desc limit 1",
                (user_id,),
            ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["metrics_succeeded"] = json_load(d.get("metrics_succeeded_json"), [])
        d["metrics_failed"] = json_load(d.get("metrics_failed_json"), {})
        return d

    # --- alert_log ---
    def save_alert(self, alert: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        now = utc_now()
        with db() as conn:
            existing = conn.execute(
                "select * from alert_log where alert_key = ?",
                (alert["alert_key"],),
            ).fetchone()
            if existing:
                return dict(existing), False
            aid = alert.get("alert_id") or resource_id("halert")
            conn.execute(
                """
                insert into alert_log
                (alert_id, user_id, alert_key, rule_id, severity, category,
                 title_he, body_he, status, snoozed_until, acknowledged_at, created_at)
                values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    aid,
                    alert["user_id"],
                    alert["alert_key"],
                    alert["rule_id"],
                    alert["severity"],
                    alert["category"],
                    alert["title_he"],
                    alert["body_he"],
                    alert["status"],
                    alert.get("snoozed_until"),
                    None,
                    now,
                ),
            )
            row = conn.execute("select * from alert_log where alert_id = ?", (aid,)).fetchone()
        return dict(row), True

    def list_alerts(self, *, user_id: str, since_iso: str | None = None) -> list[dict[str, Any]]:
        clauses = ["user_id = ?"]
        params: list[Any] = [user_id]
        if since_iso:
            clauses.append("created_at >= ?")
            params.append(since_iso)
        sql = f"select * from alert_log where {' and '.join(clauses)} order by created_at desc"
        with db() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def update_alert_status(
        self,
        *,
        user_id: str,
        alert_id: str,
        status: str,
        snoozed_until: str | None = None,
    ) -> dict[str, Any] | None:
        now = utc_now()
        ack_at = now if status == "acknowledged" else None
        with db() as conn:
            existing = conn.execute(
                "select * from alert_log where alert_id = ? and user_id = ?",
                (alert_id, user_id),
            ).fetchone()
            if not existing:
                return None
            conn.execute(
                "update alert_log set status = ?, snoozed_until = ?, acknowledged_at = coalesce(?, acknowledged_at) where alert_id = ?",
                (status, snoozed_until, ack_at, alert_id),
            )
            row = conn.execute("select * from alert_log where alert_id = ?", (alert_id,)).fetchone()
        return dict(row)

    # --- consent_registry ---
    def record_consent(
        self,
        *,
        user_id: str,
        source_system: str,
        scopes: list[str],
        status: str = "active",
        notes: str | None = None,
    ) -> dict[str, Any]:
        now = utc_now()
        cid = resource_id("hcons")
        with db() as conn:
            conn.execute(
                """
                insert into consent_registry
                (consent_id, user_id, source_system, scope_list_json, access_mode,
                 status, granted_at, revoked_at, last_verified_at, notes)
                values (?, ?, ?, ?, 'read_only', ?, ?, ?, ?, ?)
                """,
                (
                    cid,
                    user_id,
                    source_system,
                    json_dump(scopes),
                    status,
                    now,
                    now if status in {"revoked", "erased"} else None,
                    now,
                    notes,
                ),
            )
        health_audit("consent.recorded", user_id, {"consent_id": cid, "source_system": source_system, "status": status})
        return {"consent_id": cid, "status": status}

    def list_consents(self, *, user_id: str) -> list[dict[str, Any]]:
        with db() as conn:
            rows = conn.execute(
                "select * from consent_registry where user_id = ? order by granted_at desc",
                (user_id,),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["scopes"] = json_load(d.get("scope_list_json"), [])
            out.append(d)
        return out

    # --- Right to be forgotten ---
    def erase_user_data(self, *, user_id: str, reason: str = "user_erasure_request") -> dict[str, Any]:
        """Permanently delete all stored health tracking data for a user and mark consent erased."""
        now = utc_now()
        tables = (
            "raw_metrics",
            "daily_summaries",
            "user_profile",
            "question_state",
            "active_interventions",
            "sync_runs",
            "alert_log",
        )
        deleted_counts: dict[str, int] = {}
        with db() as conn:
            for tbl in tables:
                cur = conn.execute(f"delete from {tbl} where user_id = ?", (user_id,))
                deleted_counts[tbl] = int(getattr(cur, "rowcount", 0) or 0)
            conn.execute(
                "update consent_registry set status = 'erased', revoked_at = ? where user_id = ? and status != 'erased'",
                (now, user_id),
            )
        health_audit(
            "privacy.erasure_completed",
            user_id,
            {"reason": reason, "deleted_counts": deleted_counts},
        )
        return {"ok": True, "user_id": user_id, "erased_at": now, "deleted_counts": deleted_counts}
