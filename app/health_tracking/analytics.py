from __future__ import annotations

import math
import statistics
from datetime import date, datetime, timedelta, timezone
from typing import Any

from app.health_tracking.dedupe import to_local_datetime
from app.health_tracking.models import ConfidenceLevel, METRIC_SPECS


ACUTE_RED_FLAG_TERMS = (
    "כאב חזה",
    "לחץ בחזה",
    "קוצר נשימה",
    "קושי לנשום",
    "עילפון",
    "התעלפתי",
    "סחרחורת קשה",
    "חום גבוה",
    "דופק מהיר מאוד במנוחה",
    "הקאה דמית",
    "דם בצואה",
    "כאב בטן חריף",
    "chest pain",
    "shortness of breath",
    "fainting",
    "syncope",
    "high fever",
    "blood in stool",
    "severe abdominal pain",
)


def detect_acute_symptom(text: str | None, symptoms: list[str] | None = None) -> list[str]:
    haystack = " ".join([text or "", *(symptoms or [])]).lower()
    if not haystack.strip():
        return []
    return [term for term in ACUTE_RED_FLAG_TERMS if term in haystack]


def compute_robust_baseline(
    values: list[float],
    *,
    min_baseline_days: int = 5,
) -> dict[str, Any]:
    """Compute personal baseline using median + MAD (robust standard deviation = 1.4826 * MAD)."""
    clean = [float(v) for v in values if v is not None and not math.isnan(float(v))]
    n = len(clean)
    if n == 0:
        return {
            "ready": False,
            "sample_count": 0,
            "min_baseline_days": min_baseline_days,
            "median": None,
            "mad": None,
            "robust_sd": None,
            "confidence": "insufficient",
        }
    med = statistics.median(clean)
    abs_devs = [abs(x - med) for x in clean]
    mad = statistics.median(abs_devs)
    robust_sd = round(1.4826 * mad, 3) if mad > 0 else round(statistics.pstdev(clean), 3) if n > 1 else 0.0
    ready = n >= min_baseline_days
    if n >= 21:
        conf: ConfidenceLevel = "high"
    elif n >= 10:
        conf = "medium"
    elif n >= min_baseline_days:
        conf = "low"
    else:
        conf = "insufficient"
    return {
        "ready": ready,
        "sample_count": n,
        "min_baseline_days": min_baseline_days,
        "median": round(med, 2),
        "mad": round(mad, 3),
        "robust_sd": robust_sd,
        "confidence": conf,
    }


def classify_confidence(
    *,
    covered_days: int,
    window_days: int,
    consecutive_days: int = 0,
    is_partial_day: bool = False,
) -> ConfidenceLevel:
    if covered_days <= 0:
        return "insufficient"
    ratio = covered_days / max(1, window_days)
    if is_partial_day and window_days == 1:
        return "low"
    if covered_days >= 14 and ratio >= 0.75 and consecutive_days >= 5:
        return "high"
    if covered_days >= 5 and ratio >= 0.5:
        return "medium"
    if covered_days >= 2:
        return "low"
    return "insufficient"


def compute_metric_windows(
    *,
    metric_type: str,
    daily_summaries: list[dict[str, Any]],
    as_of_date: date,
) -> dict[str, Any]:
    """Compute 4 analysis windows (daily, 7v7, 28v28, 90d), robust baseline, and sustained shift check."""
    rows_by_date = {
        r["local_date"]: r
        for r in daily_summaries
        if r["metric_type"] == metric_type
    }

    def _collect(start_d: date, end_d: date, *, exclude_partial: bool = True) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        cur = start_d
        while cur <= end_d:
            row = rows_by_date.get(cur.isoformat())
            if row and row.get("value") is not None:
                if not exclude_partial or not row.get("is_partial_day"):
                    out.append(row)
            cur += timedelta(days=1)
        return out

    def _window_stats(rows: list[dict[str, Any]], total_days: int) -> dict[str, Any]:
        vals = [float(r["value"]) for r in rows if r.get("value") is not None]
        return {
            "covered_days": len(vals),
            "window_days": total_days,
            "coverage_ratio": round(len(vals) / max(1, total_days), 2),
            "mean": round(sum(vals) / len(vals), 2) if vals else None,
            "median": round(statistics.median(vals), 2) if vals else None,
        }

    today_row = rows_by_date.get(as_of_date.isoformat())
    cur_7 = _collect(as_of_date - timedelta(days=6), as_of_date, exclude_partial=True)
    prev_7 = _collect(as_of_date - timedelta(days=13), as_of_date - timedelta(days=7), exclude_partial=True)
    cur_28 = _collect(as_of_date - timedelta(days=27), as_of_date, exclude_partial=True)
    prev_28 = _collect(as_of_date - timedelta(days=55), as_of_date - timedelta(days=28), exclude_partial=True)
    cur_90 = _collect(as_of_date - timedelta(days=89), as_of_date, exclude_partial=True)

    # Personal baseline uses prior completed days (excluding most recent 2 days so shifts show cleanly)
    baseline_rows = _collect(as_of_date - timedelta(days=59), as_of_date - timedelta(days=2), exclude_partial=True)
    baseline = compute_robust_baseline([float(r["value"]) for r in baseline_rows], min_baseline_days=5)

    # Detect single-day anomaly vs sustained (>= 2 consecutive completed days beyond 2 * robust_sd)
    recent_completed = _collect(as_of_date - timedelta(days=4), as_of_date, exclude_partial=True)
    sustained_days = 0
    direction: str | None = None
    last_z: float | None = None
    if baseline["ready"] and baseline["median"] is not None:
        sd = max(float(baseline["robust_sd"] or 0.0), max(abs(float(baseline["median"])) * 0.03, 0.25))
        for r in reversed(recent_completed):
            z = (float(r["value"]) - float(baseline["median"])) / sd
            if abs(z) >= 2.0:
                cur_dir = "up" if z > 0 else "down"
                if direction is None or direction == cur_dir:
                    direction = cur_dir
                    sustained_days += 1
                    if last_z is None:
                        last_z = round(z, 2)
                else:
                    break
            else:
                break

    shift_classification = (
        "sustained_shift"
        if sustained_days >= 2
        else ("single_day_outlier" if sustained_days == 1 else "within_baseline")
    )
    if not baseline["ready"]:
        shift_classification = "insufficient_baseline"

    c7_stats = _window_stats(cur_7, 7)
    p7_stats = _window_stats(prev_7, 7)
    c28_stats = _window_stats(cur_28, 28)
    p28_stats = _window_stats(prev_28, 28)
    c90_stats = _window_stats(cur_90, 90)

    # Continuity = longest streak in last 7 days
    streak = 0
    best_streak = 0
    for i in range(7):
        d_iso = (as_of_date - timedelta(days=6 - i)).isoformat()
        if d_iso in rows_by_date and rows_by_date[d_iso].get("value") is not None:
            streak += 1
            best_streak = max(best_streak, streak)
        else:
            streak = 0

    confidence = classify_confidence(
        covered_days=len(cur_28),
        window_days=28,
        consecutive_days=best_streak,
        is_partial_day=bool(today_row and today_row.get("is_partial_day")),
    )

    return {
        "metric_type": metric_type,
        "unit": METRIC_SPECS.get(metric_type, {}).get("unit", ""),
        "method": METRIC_SPECS.get(metric_type, {}).get("method", "measured"),
        "today": {
            "date": as_of_date.isoformat(),
            "value": today_row.get("value") if today_row else None,
            "day_state": today_row.get("day_state") if today_row else "device_not_worn_unverified",
            "is_partial_day": bool(today_row.get("is_partial_day")) if today_row else True,
            "freshness_minutes": today_row.get("freshness_minutes") if today_row else None,
        },
        "windows": {
            "daily": today_row.get("value") if today_row else None,
            "weekly_7v7": {"current_7d": c7_stats, "previous_7d": p7_stats},
            "monthly_28v28": {"current_28d": c28_stats, "previous_28d": p28_stats},
            "quarterly_90d": c90_stats,
        },
        "baseline": baseline,
        "shift": {
            "classification": shift_classification,
            "sustained_days": sustained_days,
            "direction": direction,
            "latest_robust_z": last_z,
        },
        "confidence": confidence,
    }


def analyze_cross_metric_patterns(
    *,
    metric_analyses: dict[str, dict[str, Any]],
    recent_symptoms: list[dict[str, Any]],
    profile_facts: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Deterministic cross-metric interpretation with mandatory alternative explanations & non-inferable limits."""
    findings: list[dict[str, Any]] = []

    hrv = metric_analyses.get("hrv", {})
    rhr = metric_analyses.get("resting_heart_rate", {})
    sleep = metric_analyses.get("sleep_duration", {})
    resp = metric_analyses.get("respiratory_rate", {})
    temp = metric_analyses.get("skin_temperature_delta", {})

    hrv_down = hrv.get("shift", {}).get("classification") == "sustained_shift" and hrv.get("shift", {}).get("direction") == "down"
    rhr_up = rhr.get("shift", {}).get("classification") == "sustained_shift" and rhr.get("shift", {}).get("direction") == "up"
    temp_up = temp.get("shift", {}).get("classification") == "sustained_shift" and temp.get("shift", {}).get("direction") == "up"
    resp_up = resp.get("shift", {}).get("classification") == "sustained_shift" and resp.get("shift", {}).get("direction") == "up"

    if (hrv_down and rhr_up) or (temp_up and (rhr_up or resp_up)):
        findings.append(
            {
                "finding_id": "cross_physiological_load",
                "status_label": "estimated",
                "summary_he": "זוהה שינוי משולב מתמשך במדדי התאוששות (למשל ירידת HRV עם עליית דופק מנוחה / טמפרטורת עור יחסית / נשימה).",
                "alternative_explanations": [
                    "עומס פיזי, חוסר שינה מצטבר או סטרס יומי",
                    "שינוי בסביבת השינה, נסיעה, עונתיות או השפעת תרופה/קפאין/אלכוהול",
                    "תגובה גופנית חולפת או שינוי באחיזת הצמיד בלילה",
                ],
                "limitations": [
                    "מדדי HRV, דופק מנוחה וטמפרטורת עור הם אומדני צמיד — לא מדידה קלינית.",
                    "טמפרטורת עור לילית היא שינוי יחסי בעור ואינה מודדת חום גוף ליבתי.",
                ],
                "what_cannot_be_inferred": [
                    "לא ניתן לאבחן מחלה, זיהום או מצב רפואי מהצמיד בלבד.",
                    "אין לשנות טיפול תרופתי על בסיס מדדים אלה.",
                ],
            }
        )

    # Sleep coverage notice — NEVER assume band was removed without confirmation
    sleep_7 = (sleep.get("windows") or {}).get("weekly_7v7", {}).get("current_7d", {})
    if sleep_7 and int(sleep_7.get("covered_days", 0)) < 7:
        missing_nights = 7 - int(sleep_7.get("covered_days", 0))
        findings.append(
            {
                "finding_id": "sleep_partial_coverage",
                "status_label": "missing",
                "summary_he": f"ב-7 הימים האחרונים תועדו {sleep_7.get('covered_days', 0)} לילות שינה ({missing_nights} לילות חסרים).",
                "alternative_explanations": [
                    "עיכוב סנכרון, אי-זיהוי סשן שינה על ידי האלגוריתם, או שהצמיד לא נענד באותם לילות (טרם אומת).",
                ],
                "limitations": ["נתון חסר מסומן כ-NULL ולא כאפס שעות שינה; אין להניח שהצמיד הוסר ללא אישור שלך."],
                "what_cannot_be_inferred": ["לא ניתן להסיק שלא ישנת בלילות החסרים או לחשב ממוצע שבועי מלא מהם."],
            }
        )

    # Awakenings vs gut symptoms — NEVER assume every awakening is gut-related
    if recent_symptoms:
        awakenings_present = any((s.get("awakenings_count") or 0) > 0 for s in recent_symptoms)
        if awakenings_present:
            findings.append(
                {
                    "finding_id": "morning_awakenings_context",
                    "status_label": "reported",
                    "summary_he": "דווחו יקיצות בדיווח הבוקר; נשמרו כהקשר מדווח לצד מדדי השינה.",
                    "alternative_explanations": [
                        "רעש/אור סביבתי, עומס רגשי, שלפוחית, טמפרטורת חדר, שעת קפאין או אי-נוחות פיזית אחרת — לא בהכרח מערכת העיכול.",
                    ],
                    "limitations": ["דיווח עצמי מתעד תחושות ואירועים ואינו קובע סיבתיות."],
                    "what_cannot_be_inferred": [
                        "אין להניח שכל יקיצה נובעת מבעיית מעי.",
                        "אין לגזור הגבלות תזונתיות ללא הקשר רפואי מאומת.",
                    ],
                }
            )

    if not findings:
        findings.append(
            {
                "finding_id": "baseline_tracking_active",
                "status_label": "measured",
                "summary_he": "המדדים הזמינים נמצאים בטווח הבסיס הקיים או שעדיין נצבר קו בסיס אישי.",
                "alternative_explanations": ["שינויים יומיים קלים הם טבעיים ותלויים בשינה, פעילות ועונתיות."],
                "limitations": [
                    f"פרופיל פעיל כולל {len(profile_facts)} עובדות מאומתות/מתועדות.",
                    "חלק מהמדדים (שלבי שינה, HRV, AZM) הם אומדן אלגוריתמי ולא אמת קלינית.",
                ],
                "what_cannot_be_inferred": ["היעדר חריגה במדדי הצמיד אינו שולל תסמין או צורך בבדיקה רפואית."],
            }
        )

    return findings


def is_in_quiet_hours(
    *,
    now_utc: datetime,
    tz_name: str = "Asia/Jerusalem",
    quiet_start: str = "22:00",
    quiet_end: str = "07:00",
) -> bool:
    local_dt = to_local_datetime(now_utc, tz_name=tz_name)
    cur_hm = local_dt.strftime("%H:%M")
    if quiet_start <= quiet_end:
        return quiet_start <= cur_hm < quiet_end
    # Crosses midnight (e.g., 22:00 to 07:00)
    return cur_hm >= quiet_start or cur_hm < quiet_end
