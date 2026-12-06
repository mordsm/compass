from __future__ import annotations

import sys
import time
from abc import ABC, abstractmethod
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from app.health_tracking.models import (
    METRIC_SPECS,
    MetricCapability,
    RawMetricInput,
    SourceCapabilities,
)
from app.health_tracking.privacy import redact_secrets


WORKSPACE_ROOT = Path(r"C:\workspace")
if str(WORKSPACE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_ROOT))


class AuthExpiredDuringSyncError(RuntimeError):
    """Raised when OAuth authorization expires or is revoked mid-sync."""


class RateLimitSyncError(RuntimeError):
    """Raised when upstream API returns HTTP 429 after bounded retries."""


class TransientSyncError(RuntimeError):
    """Raised on temporary network/5xx/range failures."""


@dataclass
class MetricFetchResult:
    metric_type: str
    ok: bool
    status: str  # ok | unavailable | auth_expired | rate_limited | transient_error | permanent_error
    records: list[RawMetricInput] = field(default_factory=list)
    error_category: str | None = None
    error_redacted: str | None = None
    fallback_short_window_used: bool = False
    window_days_used: int = 7
    reason: str | None = None


@dataclass
class SyncBatchResult:
    source_system: str
    status: str  # success | partial_failure | auth_expired | rate_limited | transient_error | permanent_error
    window_start: str
    window_end: str
    records: list[RawMetricInput] = field(default_factory=list)
    metrics_succeeded: list[str] = field(default_factory=list)
    metrics_unavailable: dict[str, str] = field(default_factory=dict)
    metrics_failed: dict[str, dict[str, Any]] = field(default_factory=dict)
    fallback_short_window_used: bool = False
    error_category: str | None = None
    error_summary_redacted: str | None = None


class HealthDataSourceAdapter(ABC):
    """Unified source adapter boundary for Google Health API v4 (MVP) or future Fitbit Web API."""

    source_system: str

    @abstractmethod
    def get_capabilities(self) -> SourceCapabilities:
        raise NotImplementedError

    @abstractmethod
    def fetch_metrics(
        self,
        *,
        user_id: str,
        days: int = 7,
        end_date: date | None = None,
        metrics: list[str] | None = None,
    ) -> SyncBatchResult:
        raise NotImplementedError


def classify_http_error(status_code: int, error_text: str | None) -> str:
    low = (error_text or "").lower()
    if status_code == 401 or "invalid_grant" in low or "token" in low and "expired" in low:
        return "auth_expired"
    if status_code == 403:
        if "scope" in low or "permission" in low:
            return "missing_scope"
        return "permanent_error"
    if status_code == 429 or "rate" in low or "quota" in low:
        return "rate_limited"
    if status_code in {0, 408, 500, 502, 503, 504} or "timeout" in low or "network_error" in low:
        return "transient_error"
    if status_code == 400 and ("range" in low or "maximum" in low or "window" in low):
        return "range_exceeded"
    return "permanent_error"


class GoogleHealthV4Adapter(HealthDataSourceAdapter):
    """Read-only adapter wrapping voice_mcp_hub.google_health.GoogleHealthClient."""

    source_system = "google_health_v4"

    def __init__(
        self,
        *,
        client: Any | None = None,
        timezone_name: str = "Asia/Jerusalem",
        max_retries: int = 2,
        backoff_seconds: float = 0.25,
        sleep_fn: Callable[[float], None] = time.sleep,
        spo2_region_supported: bool = True,
    ) -> None:
        if client is None:
            from voice_mcp_hub.google_health.client import GoogleHealthClient

            client = GoogleHealthClient(timezone_name=timezone_name)
        self.client = client
        self.timezone_name = timezone_name
        self.max_retries = max(0, int(max_retries))
        self.backoff_seconds = max(0.0, float(backoff_seconds))
        self._sleep = sleep_fn
        self.spo2_region_supported = spo2_region_supported

    def _granted_scopes(self) -> list[str]:
        try:
            summary = self.client.token_manager.status_summary()
            return list(summary.get("granted_scopes") or [])
        except Exception:
            return []

    def get_capabilities(self) -> SourceCapabilities:
        granted = set(self._granted_scopes())
        scope_sleep = "https://www.googleapis.com/auth/googlehealth.sleep.readonly"
        scope_act = "https://www.googleapis.com/auth/googlehealth.activity_and_fitness.readonly"
        scope_metrics = "https://www.googleapis.com/auth/googlehealth.health_metrics_and_measurements.readonly"

        def _scope_status(req_scope: str, default_status: str) -> str:
            if granted and req_scope not in granted:
                return "missing_scope"
            return default_status

        spo2_status = _scope_status(scope_metrics, "partially_supported" if self.spo2_region_supported else "unsupported")
        spo2_reason = (
            "זמין יומית ותוך-יומית במהלך שינה (Charge 6); כיסוי תלוי ענידה לילית."
            if self.spo2_region_supported
            else "SpO2 אינו זמין באזור/הגדרת החשבון הנוכחית."
        )

        metrics_caps: dict[str, MetricCapability] = {
            "heart_rate": MetricCapability(
                metric_type="heart_rate",
                status=_scope_status(scope_metrics, "supported"),
                endpoint="/v4/users/me/dataTypes/heart-rate/dataPoints:dailyRollUp",
                required_scope=scope_metrics,
                resolution="daily+intraday(2-3s)",
                historical_window_days=14,
            ),
            "resting_heart_rate": MetricCapability(
                metric_type="resting_heart_rate",
                status=_scope_status(scope_metrics, "partially_supported"),
                endpoint="/v4/users/me/dataTypes/daily-resting-heart-rate/dataPoints",
                required_scope=scope_metrics,
                resolution="daily",
                historical_window_days=90,
                reason="זמין ותקין בימי ענידה; חלון היסטורי בחשבון קצר מ-28 יום בתחילת המעקב.",
            ),
            "hrv": MetricCapability(
                metric_type="hrv",
                status=_scope_status(scope_metrics, "partially_supported"),
                endpoint="/v4/users/me/dataTypes/daily-heart-rate-variability/dataPoints",
                required_scope=scope_metrics,
                resolution="daily+intraday(sleep)",
                historical_window_days=90,
            ),
            "spo2": MetricCapability(
                metric_type="spo2",
                status=spo2_status,
                endpoint="/v4/users/me/dataTypes/daily-oxygen-saturation/dataPoints",
                required_scope=scope_metrics,
                resolution="daily+intraday(sleep)",
                historical_window_days=90,
                region_restricted=not self.spo2_region_supported,
                reason=spo2_reason,
            ),
            "respiratory_rate": MetricCapability(
                metric_type="respiratory_rate",
                status=_scope_status(scope_metrics, "partially_supported"),
                endpoint="/v4/users/me/dataTypes/daily-respiratory-rate/dataPoints",
                required_scope=scope_metrics,
                resolution="daily+sleep_stages",
                historical_window_days=90,
            ),
            "skin_temperature_delta": MetricCapability(
                metric_type="skin_temperature_delta",
                status=_scope_status(scope_metrics, "partially_supported"),
                endpoint="/v4/users/me/dataTypes/daily-sleep-temperature-derivations/dataPoints",
                required_scope=scope_metrics,
                resolution="daily(relative_skin_temp)",
                historical_window_days=90,
                reason="שינוי יחסי בטמפרטורת עור לילית מול בסיס 30 יום — לא טמפרטורת גוף ליבתית.",
            ),
            "sleep_duration": MetricCapability(
                metric_type="sleep_duration",
                status=_scope_status(scope_sleep, "partially_supported"),
                endpoint="/v4/users/me/dataTypes/sleep/dataPoints:reconcile",
                required_scope=scope_sleep,
                resolution="per_session+stages",
                historical_window_days=90,
            ),
            "steps": MetricCapability(
                metric_type="steps",
                status=_scope_status(scope_act, "supported"),
                endpoint="/v4/users/me/dataTypes/steps/dataPoints:dailyRollUp",
                required_scope=scope_act,
                resolution="daily+intraday",
                historical_window_days=90,
            ),
            "active_zone_minutes": MetricCapability(
                metric_type="active_zone_minutes",
                status=_scope_status(scope_act, "partially_supported"),
                endpoint="/v4/users/me/dataTypes/active-zone-minutes/dataPoints:dailyRollUp",
                required_scope=scope_act,
                resolution="daily",
                historical_window_days=90,
            ),
            "exercise": MetricCapability(
                metric_type="exercise",
                status=_scope_status(scope_act, "supported"),
                endpoint="/v4/users/me/dataTypes/exercise/dataPoints:reconcile",
                required_scope=scope_act,
                resolution="per_workout",
                historical_window_days=90,
            ),
            "readiness": MetricCapability(
                metric_type="readiness",
                status="unsupported",
                endpoint=None,
                required_scope=None,
                resolution="unavailable",
                historical_window_days=None,
                reason="Readiness מופיע באפליקציית Fitbit אך אינו קיים ב-Google Health API v4 (HTTP 400 Invalid data type ID).",
            ),
        }

        return SourceCapabilities(
            source_system=self.source_system,
            access_mode="read_only",
            scopes_required=[scope_sleep, scope_act, scope_metrics],
            scopes_granted=sorted(granted),
            rate_limit_note="Not stress-tested against HTTP 429; bounded retry+backoff enabled. Rollup range max 14d (heart-rate/active-minutes) / 90d (other).",
            typical_sync_lag_minutes=5.0,
            metrics=metrics_caps,
        )

    def _call_with_retry_and_fallback(
        self,
        *,
        fn: Callable[[int], dict[str, Any]],
        days: int,
    ) -> tuple[dict[str, Any], bool, int]:
        """Execute read-only fetch with bounded retry/backoff and short-window fallback."""
        fallback_used = False
        windows = [max(1, int(days))]
        if days > 3:
            windows.append(3)
        if days > 1:
            windows.append(1)

        last_res: dict[str, Any] = {"ok": False, "status_code": 0, "error": "unknown"}
        for w_idx, w_days in enumerate(windows):
            if w_idx > 0:
                fallback_used = True
            for attempt in range(self.max_retries + 1):
                try:
                    res = fn(w_days)
                except Exception as exc:
                    err_txt = redact_secrets(f"{type(exc).__name__}: {exc}")
                    cat = classify_http_error(401 if "auth" in type(exc).__name__.lower() else 0, err_txt)
                    if cat == "auth_expired":
                        return {"ok": False, "status_code": 401, "error": err_txt, "error_category": "auth_expired"}, fallback_used, w_days
                    last_res = {"ok": False, "status_code": 0, "error": err_txt, "error_category": cat}
                    if attempt < self.max_retries:
                        self._sleep(self.backoff_seconds * (2**attempt))
                        continue
                    break

                if isinstance(res, dict) and res.get("ok"):
                    return res, fallback_used, w_days

                status_code = int(res.get("status_code", 0) or 0) if isinstance(res, dict) else 0
                err_txt = redact_secrets(str(res.get("error") or "upstream_error")) if isinstance(res, dict) else "invalid_response"
                cat = classify_http_error(status_code, err_txt)
                last_res = {"ok": False, "status_code": status_code, "error": err_txt, "error_category": cat}

                if cat in {"auth_expired", "missing_scope", "permanent_error"}:
                    return last_res, fallback_used, w_days
                if cat in {"transient_error", "rate_limited"} and attempt < self.max_retries:
                    self._sleep(self.backoff_seconds * (2**attempt))
                    continue
                if cat in {"range_exceeded", "transient_error"}:
                    # Try shorter window next
                    break
                return last_res, fallback_used, w_days

        return last_res, fallback_used, windows[-1]

    def fetch_metrics(
        self,
        *,
        user_id: str,
        days: int = 7,
        end_date: date | None = None,
        metrics: list[str] | None = None,
    ) -> SyncBatchResult:
        today = end_date or date.today()
        start = today - timedelta(days=max(1, int(days)) - 1)
        caps = self.get_capabilities()
        requested = metrics or [
            "sleep_duration",
            "steps",
            "active_zone_minutes",
            "exercise",
            "heart_rate",
            "resting_heart_rate",
            "hrv",
            "spo2",
            "respiratory_rate",
            "skin_temperature_delta",
            "readiness",
        ]

        batch = SyncBatchResult(
            source_system=self.source_system,
            status="success",
            window_start=start.isoformat(),
            window_end=today.isoformat(),
        )

        # Readiness is explicitly unsupported in Google Health API v4 (not a failure!)
        if "readiness" in requested:
            batch.metrics_unavailable["readiness"] = caps.metrics["readiness"].reason or "unsupported"

        # Run all requested read-only streams concurrently (each into an isolated sub-batch, merged deterministically)
        tasks: list[tuple[str, Callable[[SyncBatchResult], None]]] = []
        if "sleep_duration" in requested:
            tasks.append(("sleep", lambda b: self._ingest_sleep(b, user_id=user_id, days=days, end_date=today)))
        if any(m in requested for m in ("steps", "active_zone_minutes", "exercise")):
            tasks.append(
                ("activity", lambda b: self._ingest_activity(b, user_id=user_id, days=days, end_date=today, requested=requested))
            )
        if any(m in requested for m in ("heart_rate", "resting_heart_rate", "hrv")):
            tasks.append(
                ("heart_rate", lambda b: self._ingest_heart_rate(b, user_id=user_id, days=days, end_date=today, requested=requested))
            )
        if any(m in requested for m in ("spo2", "respiratory_rate", "skin_temperature_delta")):
            tasks.append(
                (
                    "vitals",
                    lambda b: self._ingest_vitals(
                        b, user_id=user_id, days=days, end_date=today, requested=requested, caps=caps
                    ),
                )
            )

        def _run_sub(fn: Callable[[SyncBatchResult], None]) -> SyncBatchResult:
            sub = SyncBatchResult(
                source_system=self.source_system,
                status="success",
                window_start=start.isoformat(),
                window_end=today.isoformat(),
            )
            fn(sub)
            return sub

        if len(tasks) > 1:
            with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
                futures = [pool.submit(_run_sub, fn) for _, fn in tasks]
                sub_batches = [f.result() for f in futures]
        else:
            sub_batches = [_run_sub(fn) for _, fn in tasks]

        for sub in sub_batches:
            batch.records.extend(sub.records)
            batch.metrics_succeeded.extend(sub.metrics_succeeded)
            batch.metrics_unavailable.update(sub.metrics_unavailable)
            batch.metrics_failed.update(sub.metrics_failed)
            batch.fallback_short_window_used = batch.fallback_short_window_used or sub.fallback_short_window_used
            if sub.error_category == "auth_expired":
                batch.error_category = "auth_expired"
                batch.error_summary_redacted = sub.error_summary_redacted

        # Finalize batch status cleanly
        if batch.error_category == "auth_expired":
            batch.status = "auth_expired"
        elif batch.metrics_failed and batch.metrics_succeeded:
            batch.status = "partial_failure"
        elif batch.metrics_failed and not batch.metrics_succeeded:
            first_err = next(iter(batch.metrics_failed.values()))
            batch.status = first_err.get("error_category", "transient_error")
            batch.error_category = batch.status
            batch.error_summary_redacted = first_err.get("error")
        else:
            batch.status = "success"

        return batch

    def _record_stream_failure(self, batch: SyncBatchResult, metric_names: list[str], res: dict[str, Any]) -> None:
        cat = str(res.get("error_category") or "transient_error")
        err = redact_secrets(str(res.get("error") or "fetch_failed"))
        if cat == "auth_expired":
            batch.error_category = "auth_expired"
            batch.error_summary_redacted = err
        for m in metric_names:
            batch.metrics_failed[m] = {"error_category": cat, "error": err}

    def _ingest_sleep(self, batch: SyncBatchResult, *, user_id: str, days: int, end_date: date) -> None:
        res, fb, _ = self._call_with_retry_and_fallback(
            fn=lambda w: self.client.get_sleep(days=w, end_date=end_date),
            days=days,
        )
        batch.fallback_short_window_used = batch.fallback_short_window_used or fb
        if not res.get("ok"):
            self._record_stream_failure(batch, ["sleep_duration"], res)
            return
        batch.metrics_succeeded.append("sleep_duration")
        for idx, s in enumerate(res.get("sessions") or []):
            st = str(s.get("start_time") or f"{s.get('civil_end_date')}T00:00:00Z")
            et = str(s.get("end_time") or st)
            mins = s.get("minutes_asleep")
            batch.records.append(
                RawMetricInput(
                    user_id=user_id,
                    source_system=self.source_system,
                    source_device="Fitbit Charge 6",
                    source_record_id=f"sleep:{st}:{et}:{idx}",
                    metric_type="sleep_duration",
                    unit="minutes",
                    start_time=st,
                    end_time=et,
                    value=float(mins) if mins is not None else None,
                    value_json={
                        "minutes_asleep": mins,
                        "minutes_awake": s.get("minutes_awake"),
                        "minutes_in_bed": s.get("minutes_in_bed"),
                        "sleep_type": s.get("sleep_type"),
                        "stages_minutes": s.get("stages_minutes") or {},
                        "civil_end_date": s.get("civil_end_date"),
                    },
                    measurement_method="estimated",
                    quality_flag="ok" if mins is not None else "missing",
                    raw_payload=s,
                )
            )

    def _ingest_activity(
        self,
        batch: SyncBatchResult,
        *,
        user_id: str,
        days: int,
        end_date: date,
        requested: list[str],
    ) -> None:
        res, fb, _ = self._call_with_retry_and_fallback(
            fn=lambda w: self.client.get_activity(days=w, end_date=end_date),
            days=days,
        )
        batch.fallback_short_window_used = batch.fallback_short_window_used or fb
        target_metrics = [m for m in ("steps", "active_zone_minutes", "exercise") if m in requested]
        if not res.get("ok"):
            self._record_stream_failure(batch, target_metrics, res)
            return
        for m in target_metrics:
            batch.metrics_succeeded.append(m)
        for row in res.get("daily") or []:
            d_iso = row.get("date")
            if not d_iso:
                continue
            st = f"{d_iso}T00:00:00+02:00"
            et = f"{d_iso}T23:59:59+02:00"
            if "steps" in requested and row.get("steps") is not None:
                batch.records.append(
                    RawMetricInput(
                        user_id=user_id,
                        source_system=self.source_system,
                        source_device="Fitbit Charge 6",
                        source_record_id=f"steps:{d_iso}",
                        metric_type="steps",
                        unit="count",
                        start_time=st,
                        end_time=et,
                        value=float(row["steps"]),
                        value_json={"date": d_iso, "steps": row["steps"]},
                        measurement_method="measured",
                        quality_flag="ok",
                        raw_payload=row,
                    )
                )
            if "active_zone_minutes" in requested and row.get("active_zone_minutes") is not None:
                batch.records.append(
                    RawMetricInput(
                        user_id=user_id,
                        source_system=self.source_system,
                        source_device="Fitbit Charge 6",
                        source_record_id=f"azm:{d_iso}",
                        metric_type="active_zone_minutes",
                        unit="minutes",
                        start_time=st,
                        end_time=et,
                        value=float(row["active_zone_minutes"]),
                        value_json={"date": d_iso, "active_zone_minutes": row["active_zone_minutes"]},
                        measurement_method="estimated",
                        quality_flag="ok",
                        raw_payload=row,
                    )
                )
        if "exercise" in requested:
            for idx, ex in enumerate(res.get("exercises") or []):
                st = str(ex.get("start_time") or f"{end_date.isoformat()}T12:00:00Z")
                dur_str = str(ex.get("active_duration") or "0s")
                dur_sec = float(dur_str[:-1]) if dur_str.endswith("s") and dur_str[:-1].replace(".", "", 1).isdigit() else 0.0
                dur_min = round(dur_sec / 60.0, 2)
                batch.records.append(
                    RawMetricInput(
                        user_id=user_id,
                        source_system=self.source_system,
                        source_device="Fitbit Charge 6",
                        source_record_id=f"exercise:{st}:{idx}",
                        metric_type="exercise",
                        unit="minutes",
                        start_time=st,
                        end_time=st,
                        value=dur_min,
                        value_json=ex,
                        measurement_method="measured",
                        quality_flag="ok",
                        raw_payload=ex,
                    )
                )

    def _ingest_heart_rate(
        self,
        batch: SyncBatchResult,
        *,
        user_id: str,
        days: int,
        end_date: date,
        requested: list[str],
    ) -> None:
        res, fb, _ = self._call_with_retry_and_fallback(
            fn=lambda w: self.client.get_heart_rate(days=min(w, 14), end_date=end_date),
            days=min(days, 14),
        )
        batch.fallback_short_window_used = batch.fallback_short_window_used or fb
        target_metrics = [m for m in ("heart_rate", "resting_heart_rate", "hrv") if m in requested]
        if not res.get("ok"):
            self._record_stream_failure(batch, target_metrics, res)
            return
        for m in target_metrics:
            batch.metrics_succeeded.append(m)
        for row in res.get("daily") or []:
            d_iso = row.get("date")
            if not d_iso:
                continue
            st = f"{d_iso}T00:00:00+02:00"
            et = f"{d_iso}T23:59:59+02:00"
            if "heart_rate" in requested and row.get("avg_bpm") is not None:
                batch.records.append(
                    RawMetricInput(
                        user_id=user_id,
                        source_system=self.source_system,
                        source_device="Fitbit Charge 6",
                        source_record_id=f"hr:{d_iso}",
                        metric_type="heart_rate",
                        unit="bpm",
                        start_time=st,
                        end_time=et,
                        value=float(row["avg_bpm"]),
                        value_json={
                            "avg_bpm": row.get("avg_bpm"),
                            "min_bpm": row.get("min_bpm"),
                            "max_bpm": row.get("max_bpm"),
                        },
                        measurement_method="measured",
                        quality_flag="ok",
                        raw_payload=row,
                    )
                )
            if "resting_heart_rate" in requested and row.get("resting_bpm") is not None:
                batch.records.append(
                    RawMetricInput(
                        user_id=user_id,
                        source_system=self.source_system,
                        source_device="Fitbit Charge 6",
                        source_record_id=f"rhr:{d_iso}",
                        metric_type="resting_heart_rate",
                        unit="bpm",
                        start_time=st,
                        end_time=et,
                        value=float(row["resting_bpm"]),
                        value_json={"resting_bpm": row["resting_bpm"]},
                        measurement_method="estimated",
                        quality_flag="ok",
                        raw_payload=row,
                    )
                )
            if "hrv" in requested and row.get("hrv_ms") is not None:
                batch.records.append(
                    RawMetricInput(
                        user_id=user_id,
                        source_system=self.source_system,
                        source_device="Fitbit Charge 6",
                        source_record_id=f"hrv:{d_iso}",
                        metric_type="hrv",
                        unit="ms",
                        start_time=st,
                        end_time=et,
                        value=float(row["hrv_ms"]),
                        value_json={"hrv_ms": row["hrv_ms"]},
                        measurement_method="estimated",
                        quality_flag="ok",
                        raw_payload=row,
                    )
                )

    def _ingest_vitals(
        self,
        batch: SyncBatchResult,
        *,
        user_id: str,
        days: int,
        end_date: date,
        requested: list[str],
        caps: SourceCapabilities,
    ) -> None:
        spo2_cap = caps.metrics.get("spo2")
        if "spo2" in requested and spo2_cap and spo2_cap.status in {"missing_scope", "unsupported"}:
            batch.metrics_unavailable["spo2"] = spo2_cap.reason or spo2_cap.status

        target_metrics = [
            m
            for m in ("spo2", "respiratory_rate", "skin_temperature_delta")
            if m in requested and m not in batch.metrics_unavailable
        ]
        if not target_metrics:
            return

        res, fb, _ = self._call_with_retry_and_fallback(
            fn=lambda w: self.client.get_vitals(days=w, end_date=end_date),
            days=days,
        )
        batch.fallback_short_window_used = batch.fallback_short_window_used or fb
        if not res.get("ok"):
            self._record_stream_failure(batch, target_metrics, res)
            return

        for m in target_metrics:
            batch.metrics_succeeded.append(m)

        spo2_count = 0
        for row in res.get("daily") or []:
            d_iso = row.get("date")
            if not d_iso:
                continue
            st = f"{d_iso}T00:00:00+02:00"
            et = f"{d_iso}T23:59:59+02:00"
            if "spo2" in target_metrics and row.get("spo2_avg_pct") is not None:
                spo2_count += 1
                batch.records.append(
                    RawMetricInput(
                        user_id=user_id,
                        source_system=self.source_system,
                        source_device="Fitbit Charge 6",
                        source_record_id=f"spo2:{d_iso}",
                        metric_type="spo2",
                        unit="%",
                        start_time=st,
                        end_time=et,
                        value=float(row["spo2_avg_pct"]),
                        value_json={
                            "spo2_avg_pct": row.get("spo2_avg_pct"),
                            "spo2_lower_pct": row.get("spo2_lower_pct"),
                            "spo2_upper_pct": row.get("spo2_upper_pct"),
                        },
                        measurement_method="measured",
                        quality_flag="ok",
                        raw_payload=row,
                    )
                )
            if "respiratory_rate" in target_metrics and row.get("respiratory_rate_bpm") is not None:
                batch.records.append(
                    RawMetricInput(
                        user_id=user_id,
                        source_system=self.source_system,
                        source_device="Fitbit Charge 6",
                        source_record_id=f"resp:{d_iso}",
                        metric_type="respiratory_rate",
                        unit="breaths/min",
                        start_time=st,
                        end_time=et,
                        value=float(row["respiratory_rate_bpm"]),
                        value_json={"respiratory_rate_bpm": row["respiratory_rate_bpm"]},
                        measurement_method="estimated",
                        quality_flag="ok",
                        raw_payload=row,
                    )
                )
            if "skin_temperature_delta" in target_metrics and row.get("skin_temp_c") is not None:
                delta_c = row.get("skin_temp_delta_c")
                batch.records.append(
                    RawMetricInput(
                        user_id=user_id,
                        source_system=self.source_system,
                        source_device="Fitbit Charge 6",
                        source_record_id=f"temp:{d_iso}",
                        metric_type="skin_temperature_delta",
                        unit="degC",
                        start_time=st,
                        end_time=et,
                        value=float(delta_c) if delta_c is not None else float(row["skin_temp_c"]),
                        value_json={
                            "skin_temp_c": row.get("skin_temp_c"),
                            "skin_temp_baseline_c": row.get("skin_temp_baseline_c"),
                            "skin_temp_delta_c": delta_c,
                            "is_relative_skin_temp": True,
                        },
                        measurement_method="estimated",
                        quality_flag="ok",
                        raw_payload=row,
                    )
                )

        if "spo2" in target_metrics and spo2_count == 0:
            batch.metrics_unavailable["spo2"] = (
                "לא התקבלו דגימות SpO2 בחלון הנבדק (ייתכן מגבלת אזור/רזולוציה לילית או היעדר ענידה בשינה — מסומן 'לא זמין' ולא כשל/אפס)."
            )
