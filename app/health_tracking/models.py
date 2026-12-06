from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field


MeasurementMethod = Literal["measured", "estimated", "reported"]
QualityFlag = Literal["ok", "partial", "suspect", "missing", "failed"]
DataStatusLabel = Literal["measured", "estimated", "reported", "missing", "failed"]

MetricCapabilityStatus = Literal[
    "supported",
    "partially_supported",
    "missing_scope",
    "unsupported",
    "not_tested",
]

DayState = Literal[
    "completed",
    "partial_today",
    "late_arrived",
    "device_not_worn_unverified",
    "api_failed",
    "unavailable",
]

ConfidenceLevel = Literal["high", "medium", "low", "insufficient"]

ProfileFactType = Literal["diagnosis", "symptom", "hypothesis", "unknown"]
VerificationLevel = Literal[
    "clinician_documented",
    "user_confirmed",
    "system_inferred",
    "unverified",
]

AlertSeverity = Literal["info", "attention", "needs_review"]
QuestionAnswerType = Literal["choice", "unknown", "not_now", "correction"]
InterventionOutcome = Literal[
    "not_done",
    "partial",
    "done_no_effect",
    "done_helpful",
    "stopped_side_effect",
]

NON_DIAGNOSTIC_DISCLAIMER_HE = (
    "מערכת זו מיועדת למעקב אישי בלבד ואינה מהווה אבחנה רפואית, ייעוץ רפואי, "
    "המלצה לשינוי תרופות או ניטור חירום בזמן אמת."
)

SYNC_DELAY_NOTICE_HE = (
    "שימו לב: קיים עיכוב סנכרון טבעי בין הצמיד ל-Google Health (בד״כ דקות עד שעות) — "
    "המערכת אינה ניטור חירום בזמן אמת."
)

# Canonical metric specs: expected sampling cadence, freshness window (hours), partial-day policy, method
METRIC_SPECS: dict[str, dict[str, Any]] = {
    "heart_rate": {
        "unit": "bpm",
        "method": "measured",
        "expected_samples_per_day": 1440,
        "freshness_hours": 12.0,
        "partial_day_policy": "mark_partial_no_trend_alarm",
        "is_cumulative": False,
        "priority_sources": ["fitbit", "charge 6", "google_health_v4", "health_connect", "samsung"],
    },
    "resting_heart_rate": {
        "unit": "bpm",
        "method": "estimated",
        "expected_samples_per_day": 1,
        "freshness_hours": 36.0,
        "partial_day_policy": "allow_once_daily_present",
        "is_cumulative": False,
        "priority_sources": ["fitbit", "charge 6", "google_health_v4", "health_connect", "samsung"],
    },
    "hrv": {
        "unit": "ms",
        "method": "estimated",
        "expected_samples_per_day": 1,
        "freshness_hours": 36.0,
        "partial_day_policy": "allow_once_daily_present",
        "is_cumulative": False,
        "priority_sources": ["fitbit", "charge 6", "google_health_v4", "health_connect"],
    },
    "spo2": {
        "unit": "%",
        "method": "measured",
        "expected_samples_per_day": 1,
        "freshness_hours": 36.0,
        "partial_day_policy": "allow_once_daily_present",
        "is_cumulative": False,
        "priority_sources": ["fitbit", "charge 6", "google_health_v4"],
    },
    "respiratory_rate": {
        "unit": "breaths/min",
        "method": "estimated",
        "expected_samples_per_day": 1,
        "freshness_hours": 36.0,
        "partial_day_policy": "allow_once_daily_present",
        "is_cumulative": False,
        "priority_sources": ["fitbit", "charge 6", "google_health_v4"],
    },
    "skin_temperature_delta": {
        "unit": "degC",
        "method": "estimated",
        "expected_samples_per_day": 1,
        "freshness_hours": 36.0,
        "partial_day_policy": "allow_once_daily_present",
        "is_cumulative": False,
        "priority_sources": ["fitbit", "charge 6", "google_health_v4"],
    },
    "sleep_duration": {
        "unit": "minutes",
        "method": "estimated",
        "expected_samples_per_day": 1,
        "freshness_hours": 36.0,
        "partial_day_policy": "allow_once_daily_present",
        "is_cumulative": True,
        "priority_sources": ["fitbit", "charge 6", "google_health_v4", "health_connect", "samsung"],
    },
    "steps": {
        "unit": "count",
        "method": "measured",
        "expected_samples_per_day": 24,
        "freshness_hours": 12.0,
        "partial_day_policy": "mark_partial_no_low_step_alarm",
        "is_cumulative": True,
        "priority_sources": ["fitbit", "charge 6", "google_health_v4", "health_connect", "samsung"],
    },
    "active_zone_minutes": {
        "unit": "minutes",
        "method": "estimated",
        "expected_samples_per_day": 1,
        "freshness_hours": 24.0,
        "partial_day_policy": "mark_partial_no_low_activity_alarm",
        "is_cumulative": True,
        "priority_sources": ["fitbit", "charge 6", "google_health_v4", "health_connect"],
    },
    "exercise": {
        "unit": "minutes",
        "method": "measured",
        "expected_samples_per_day": 1,
        "freshness_hours": 48.0,
        "partial_day_policy": "event_based",
        "is_cumulative": True,
        "priority_sources": ["fitbit", "charge 6", "google_health_v4", "health_connect", "samsung"],
    },
    "readiness": {
        "unit": "score",
        "method": "estimated",
        "expected_samples_per_day": 1,
        "freshness_hours": 36.0,
        "partial_day_policy": "unsupported_in_google_health_v4",
        "is_cumulative": False,
        "priority_sources": ["fitbit_web_api"],
    },
}


class MetricCapability(BaseModel):
    metric_type: str
    status: MetricCapabilityStatus
    endpoint: str | None = None
    required_scope: str | None = None
    resolution: str = "daily"
    historical_window_days: int | None = None
    region_restricted: bool = False
    reason: str | None = None


class SourceCapabilities(BaseModel):
    source_system: str
    access_mode: Literal["read_only"] = "read_only"
    scopes_required: list[str] = Field(default_factory=list)
    scopes_granted: list[str] = Field(default_factory=list)
    rate_limit_note: str = "Not stress-tested; bounded backoff enabled on HTTP 429/5xx."
    typical_sync_lag_minutes: float | None = 5.0
    metrics: dict[str, MetricCapability] = Field(default_factory=dict)


class RawMetricInput(BaseModel):
    user_id: str
    source_system: str
    source_device: str | None = None
    source_record_id: str | None = None
    metric_type: str
    unit: str
    start_time: str
    end_time: str
    value: float | None = None
    value_json: dict[str, Any] = Field(default_factory=dict)
    measurement_method: MeasurementMethod = "measured"
    quality_flag: QualityFlag = "ok"
    raw_payload: dict[str, Any] = Field(default_factory=dict)
    dedupe_key: str | None = None


class LLMInterpretationOutput(BaseModel):
    """Strict schema enforced on any LLM output; invalid payloads fall back deterministically."""

    spoken_summary_he: str = Field(min_length=5, max_length=700)
    key_observations: list[str] = Field(default_factory=list, max_length=6)
    alternative_explanations: list[str] = Field(default_factory=list, max_length=5)
    what_cannot_be_inferred: list[str] = Field(default_factory=list, max_length=5)
    suggested_questions_he: list[str] = Field(default_factory=list, max_length=3)
    contains_medical_diagnosis: bool = False
    contains_medication_change: bool = False


class ProfileFactRequest(BaseModel):
    user_id: str = "moshe"
    actor_user_id: str | None = None
    fact_type: ProfileFactType
    fact_key: str
    fact_value: str
    source: str = "user_manual"
    verified_by: str = "user"
    verification_level: VerificationLevel = "user_confirmed"
    subject_name: str | None = None
    expires_at: str | None = None


class MealLogRequest(BaseModel):
    user_id: str = "moshe"
    actor_user_id: str | None = None
    occurred_at: datetime | None = None
    description_text: str = ""
    voice_note: str | None = None
    image_ref: str | None = None
    image_caption: str | None = None


class MorningCheckinRequest(BaseModel):
    user_id: str = "moshe"
    actor_user_id: str | None = None
    occurred_at: datetime | None = None
    awakenings_count: int | None = Field(default=None, ge=0, le=30)
    bowel_movements_count: int | None = Field(default=None, ge=0, le=30)
    discomfort_level: int | None = Field(default=None, ge=0, le=10)
    notes: str = ""
    acute_symptoms: list[str] = Field(default_factory=list)


class QuestionAnswerRequest(BaseModel):
    user_id: str = "moshe"
    actor_user_id: str | None = None
    question_id: str
    answer_type: QuestionAnswerType
    answer_value: str | None = None


class InterventionCreateRequest(BaseModel):
    user_id: str = "moshe"
    actor_user_id: str | None = None
    title: str
    justifying_finding: str
    baseline_snapshot: dict[str, Any] = Field(default_factory=dict)
    micro_action: str
    frequency: str
    success_metric: str
    evaluation_due_at: str
    stop_conditions: list[str] = Field(default_factory=list)


class InterventionOutcomeRequest(BaseModel):
    user_id: str = "moshe"
    actor_user_id: str | None = None
    intervention_id: str
    outcome: InterventionOutcome
    notes: str | None = None
