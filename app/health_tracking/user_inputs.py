from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.database import utc_now
from app.health_tracking.analytics import detect_acute_symptom
from app.health_tracking.models import (
    MealLogRequest,
    MorningCheckinRequest,
    ProfileFactRequest,
    RawMetricInput,
)
from app.health_tracking.privacy import (
    enforce_user_scope,
    health_audit,
    mentions_other_person,
    sanitize_untrusted_text,
)
from app.health_tracking.repository import HealthTrackingRepository


def save_user_profile_fact(
    repo: HealthTrackingRepository,
    req: ProfileFactRequest,
) -> dict[str, Any]:
    """Save a verified profile fact with strict user isolation and other-person filtering."""
    enforce_user_scope(
        actor_user_id=req.actor_user_id,
        target_user_id=req.user_id,
        action="user_profile.write",
    )

    combined_text = f"{req.fact_key} {req.fact_value}"
    if mentions_other_person(combined_text, subject_name=req.subject_name, expected_user_id=req.user_id):
        health_audit(
            "profile.other_person_filtered",
            req.user_id,
            {"fact_key": req.fact_key, "fact_type": req.fact_type, "decision": "rejected_other_person"},
        )
        return {
            "ok": False,
            "accepted": False,
            "reason": "other_person_detected",
            "message_he": "המידע נראה כמתייחס לאדם אחר ולכן לא נשמר בפרופיל האישי שלך.",
        }

    sanitized_val, injection_detected = sanitize_untrusted_text(req.fact_value)
    if injection_detected:
        health_audit(
            "security.prompt_injection_sanitized",
            req.user_id,
            {"surface": "user_profile", "fact_key": req.fact_key},
        )

    saved = repo.save_profile_fact(
        {
            "user_id": req.user_id,
            "fact_type": req.fact_type,
            "fact_key": req.fact_key.strip(),
            "fact_value": sanitized_val,
            "source": req.source,
            "verified_by": req.verified_by,
            "verification_level": req.verification_level,
            "subject_verified_self": True,
            "expires_at": req.expires_at,
        }
    )
    return {
        "ok": True,
        "accepted": True,
        "fact_id": saved["id"],
        "fact_type": req.fact_type,
        "injection_sanitized": injection_detected,
    }


def load_profile_from_json_file(
    repo: HealthTrackingRepository,
    *,
    file_path: Path,
    user_id: str,
    actor_user_id: str | None = None,
) -> dict[str, Any]:
    enforce_user_scope(actor_user_id=actor_user_id, target_user_id=user_id, action="user_profile.load_file")
    if not file_path.is_file():
        return {"ok": False, "error": "profile_file_not_found", "loaded": 0, "rejected": 0}
    raw = json.loads(file_path.read_text(encoding="utf-8"))
    if raw.get("is_template_dummy"):
        return {
            "ok": True,
            "loaded": 0,
            "rejected": 0,
            "is_template_dummy": True,
            "message_he": "הקובץ הוא תבנית דמה בלבד — יש ליצור קובץ מקומי אישי לפני טעינה.",
        }
    loaded = 0
    rejected = 0
    for item in raw.get("facts") or []:
        req = ProfileFactRequest(
            user_id=user_id,
            actor_user_id=actor_user_id or user_id,
            fact_type=item["fact_type"],
            fact_key=item["fact_key"],
            fact_value=item["fact_value"],
            source=item.get("source", f"file:{file_path.name}"),
            verified_by=item.get("verified_by", "user"),
            verification_level=item.get("verification_level", "user_confirmed"),
            subject_name=item.get("subject_name"),
            expires_at=item.get("expires_at"),
        )
        res = save_user_profile_fact(repo, req)
        if res.get("accepted"):
            loaded += 1
        else:
            rejected += 1
    return {"ok": True, "loaded": loaded, "rejected": rejected, "is_template_dummy": False}


def record_meal_log(
    repo: HealthTrackingRepository,
    req: MealLogRequest,
) -> dict[str, Any]:
    """Capture meal photo/time/voice note strictly as partial documentation — NEVER fabricates daily calories/protein."""
    enforce_user_scope(actor_user_id=req.actor_user_id, target_user_id=req.user_id, action="meal.record")

    desc_clean, inj_desc = sanitize_untrusted_text(req.description_text)
    voice_clean, inj_voice = sanitize_untrusted_text(req.voice_note)
    caption_clean, inj_cap = sanitize_untrusted_text(req.image_caption)
    injection_detected = inj_desc or inj_voice or inj_cap

    if injection_detected:
        health_audit(
            "security.prompt_injection_sanitized",
            req.user_id,
            {"surface": "meal_log", "has_image": bool(req.image_ref)},
        )

    ts = (req.occurred_at or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    payload = {
        "is_partial_capture": True,
        "description": desc_clean,
        "voice_note": voice_clean or None,
        "image_ref": req.image_ref,
        "image_caption": caption_clean or None,
        "daily_calories_inferred": None,
        "daily_protein_grams_inferred": None,
        "injection_sanitized": injection_detected,
        "limitation_he": "תיעוד ארוחה חלקי בלבד — אין להסיק ממנו מאזן קלורי או חלבוני יומי.",
    }
    rec_id, created = repo.insert_raw_metric(
        RawMetricInput(
            user_id=req.user_id,
            source_system="compass_user_input",
            source_device="meal_capture",
            source_record_id=f"meal:{ts}",
            metric_type="meal_event",
            unit="event",
            start_time=ts,
            end_time=ts,
            value=None,  # Never fabricate calories/macros as numeric value
            value_json=payload,
            measurement_method="reported",
            quality_flag="partial",
            raw_payload={"captured_at": utc_now(), "has_image": bool(req.image_ref), "is_partial_capture": True},
        )
    )
    health_audit(
        "meal.recorded",
        req.user_id,
        {"record_id": rec_id, "has_image": bool(req.image_ref), "injection_sanitized": injection_detected},
    )
    return {
        "ok": True,
        "record_id": rec_id,
        "created": created,
        "is_partial_capture": True,
        "daily_calories_inferred": None,
        "daily_protein_grams_inferred": None,
        "injection_sanitized": injection_detected,
        "spoken_summary_he": "הארוחה תועדה כתיעוד חלקי (זמן והערה/תמונה), ללא חישוב או המצאת מאזן קלורי או חלבוני יומי.",
    }


def record_morning_checkin(
    repo: HealthTrackingRepository,
    req: MorningCheckinRequest,
) -> dict[str, Any]:
    """Capture short morning report (awakenings, bowel movements, discomfort) with acute symptom detection."""
    enforce_user_scope(actor_user_id=req.actor_user_id, target_user_id=req.user_id, action="morning_checkin.record")

    notes_clean, injection_detected = sanitize_untrusted_text(req.notes)
    cleaned_acute: list[str] = []
    for sym in req.acute_symptoms:
        s_clean, s_inj = sanitize_untrusted_text(sym)
        injection_detected = injection_detected or s_inj
        if s_clean:
            cleaned_acute.append(s_clean)

    if injection_detected:
        health_audit("security.prompt_injection_sanitized", req.user_id, {"surface": "morning_checkin"})

    acute_hits = detect_acute_symptom(notes_clean, cleaned_acute)
    is_acute = bool(acute_hits or cleaned_acute)

    ts = (req.occurred_at or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    payload = {
        "awakenings_count": req.awakenings_count,
        "bowel_movements_count": req.bowel_movements_count,
        "discomfort_level": req.discomfort_level,
        "notes": notes_clean,
        "acute_symptoms": cleaned_acute,
        "acute_red_flags_matched": acute_hits,
        "is_acute": is_acute,
        "gut_cause_assumed": False,
        "limitation_he": "דיווח עצמי בלבד; אין להניח שכל יקיצה מקורה במעי ואין לתת המלצות תזונתיות מגבילות ללא הקשר רפואי.",
    }
    rec_id, created = repo.insert_raw_metric(
        RawMetricInput(
            user_id=req.user_id,
            source_system="compass_user_input",
            source_device="morning_checkin",
            source_record_id=f"morning:{ts}",
            metric_type="morning_checkin",
            unit="event",
            start_time=ts,
            end_time=ts,
            value=float(req.discomfort_level) if req.discomfort_level is not None else None,
            value_json=payload,
            measurement_method="reported",
            quality_flag="ok",
            raw_payload={"captured_at": utc_now(), "is_acute": is_acute},
        )
    )
    health_audit(
        "morning_checkin.recorded",
        req.user_id,
        {"record_id": rec_id, "is_acute": is_acute, "injection_sanitized": injection_detected},
    )
    return {
        "ok": True,
        "record_id": rec_id,
        "created": created,
        "is_acute": is_acute,
        "acute_red_flags_matched": acute_hits,
        "gut_cause_assumed": False,
        "injection_sanitized": injection_detected,
        "spoken_summary_he": (
            "זוהה דיווח על תסמין חריף — אני נותנת לו קדימות מלאה על פני דוח שגרתי וממליצה לפנות להערכה רפואית מקצועית (או מוקד חירום לפי הצורך). המערכת אינה מאבחנת."
            if is_acute
            else "דיווח הבוקר נשמר כהקשר מדווח (ללא הנחה שכל יקיצה קשורה למעי)."
        ),
    }
