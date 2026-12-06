from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from app.health_tracking.models import METRIC_SPECS


def _israel_utc_offset(dt_utc: datetime) -> timezone:
    """Deterministic Israel DST rule fallback when Windows lacks tzdata for Asia/Jerusalem.

    Israel DST starts Friday before last Sunday of March at 02:00 local (00:00 UTC) -> UTC+3,
    and ends last Sunday of October at 02:00 IDT (23:00 UTC previous Saturday) -> UTC+2.
    """
    year = dt_utc.year
    # Last Sunday of March
    march_31 = date(year, 3, 31)
    last_sun_mar = march_31 - timedelta(days=(march_31.weekday() + 1) % 7)
    dst_start_date = last_sun_mar - timedelta(days=2)  # Friday before last Sunday
    dst_start_utc = datetime(dst_start_date.year, dst_start_date.month, dst_start_date.day, 0, 0, 0, tzinfo=timezone.utc)

    # Last Sunday of October
    oct_31 = date(year, 10, 31)
    last_sun_oct = oct_31 - timedelta(days=(oct_31.weekday() + 1) % 7)
    # 02:00 IDT = 23:00 UTC on Saturday before last Sunday
    dst_end_utc = datetime(last_sun_oct.year, last_sun_oct.month, last_sun_oct.day, 0, 0, 0, tzinfo=timezone.utc) - timedelta(hours=1)

    if dst_start_utc <= dt_utc < dst_end_utc:
        return timezone(timedelta(hours=3))
    return timezone(timedelta(hours=2))


def parse_timestamp_utc(ts: str) -> datetime:
    text = str(ts).strip()
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        d = date.fromisoformat(text)
        return datetime(d.year, d.month, d.day, 12, 0, 0, tzinfo=timezone.utc)
    iso = text[:-1] + "+00:00" if text.endswith("Z") else text
    dt = datetime.fromisoformat(iso)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def to_local_datetime(ts: str | datetime, tz_name: str = "Asia/Jerusalem") -> datetime:
    dt_utc = ts.astimezone(timezone.utc) if isinstance(ts, datetime) else parse_timestamp_utc(ts)
    try:
        return dt_utc.astimezone(ZoneInfo(tz_name))
    except Exception:
        if tz_name == "Asia/Jerusalem":
            return dt_utc.astimezone(_israel_utc_offset(dt_utc))
        return dt_utc.astimezone()


def to_local_date(ts: str | datetime, tz_name: str = "Asia/Jerusalem") -> str:
    return to_local_datetime(ts, tz_name=tz_name).date().isoformat()


def source_priority_rank(metric_type: str, source_system: str | None, source_device: str | None) -> int:
    """Lower rank means higher priority."""
    priorities = METRIC_SPECS.get(metric_type, {}).get(
        "priority_sources", ["fitbit", "charge 6", "google_health_v4", "health_connect", "samsung"]
    )
    haystack = f"{source_system or ''} {source_device or ''}".lower()
    for idx, token in enumerate(priorities):
        if token in haystack:
            return idx
    return len(priorities) + 10


def intervals_overlap(s1: datetime, e1: datetime, s2: datetime, e2: datetime) -> bool:
    # Treat point-in-time records (s == e) as overlapping only if identical timestamp
    if s1 == e1 and s2 == e2:
        return s1 == s2
    return s1 < e2 and s2 < e1


def merge_interval_union_minutes(intervals: list[tuple[datetime, datetime]]) -> float:
    """Compute exact union duration in minutes across potentially overlapping intervals (no double counting)."""
    valid = [(s, e) for s, e in intervals if e > s]
    if not valid:
        return 0.0
    valid.sort(key=lambda x: (x[0], x[1]))
    merged: list[tuple[datetime, datetime]] = [valid[0]]
    for s, e in valid[1:]:
        prev_s, prev_e = merged[-1]
        if s <= prev_e:
            merged[-1] = (prev_s, max(prev_e, e))
        else:
            merged.append((s, e))
    total_seconds = sum((e - s).total_seconds() for s, e in merged)
    return round(total_seconds / 60.0, 2)


def resolve_metric_records_for_day(
    *,
    metric_type: str,
    records: list[dict[str, Any]],
) -> dict[str, Any]:
    """Deduplicate overlapping/conflicting records for one metric on one local_date.

    - Preserves all raw records; identifies superseded IDs (`loser_id -> winner_id`) without deleting originals.
    - Never sums overlapping intervals or duplicate sources.
    - Uses Interval Union for time-interval cumulative metrics (e.g., sleep_duration / exercise)
      and priority source selection when two distinct sources conflict on the same interval/day.
    """
    if not records:
        return {
            "active_records": [],
            "superseded_pairs": [],
            "conflicts": [],
            "aggregated_value": None,
            "source_priority_used": None,
            "union_minutes": None,
        }

    # Sort highest priority first, then newest ingested_at
    ranked = sorted(
        records,
        key=lambda r: (
            source_priority_rank(metric_type, r.get("source_system"), r.get("source_device")),
            str(r.get("start_time") or ""),
            str(r.get("id") or ""),
        ),
    )

    winners: list[dict[str, Any]] = []
    superseded_pairs: list[tuple[str, str]] = []
    conflicts: list[dict[str, Any]] = []

    for rec in ranked:
        s_rec = parse_timestamp_utc(rec["start_time"])
        e_rec = parse_timestamp_utc(rec["end_time"])
        rec_rank = source_priority_rank(metric_type, rec.get("source_system"), rec.get("source_device"))

        matched_winner: dict[str, Any] | None = None
        for w in winners:
            s_w = parse_timestamp_utc(w["start_time"])
            e_w = parse_timestamp_utc(w["end_time"])
            if intervals_overlap(s_rec, e_rec, s_w, e_w):
                matched_winner = w
                break

        if matched_winner is not None:
            w_val = matched_winner.get("value")
            r_val = rec.get("value")
            superseded_pairs.append((str(rec["id"]), str(matched_winner["id"])))
            if w_val is not None and r_val is not None and abs(float(w_val) - float(r_val)) > max(1.0, abs(float(w_val)) * 0.1):
                conflicts.append(
                    {
                        "metric_type": metric_type,
                        "winner_id": matched_winner["id"],
                        "winner_source": f"{matched_winner.get('source_system')}/{matched_winner.get('source_device')}",
                        "winner_value": w_val,
                        "superseded_id": rec["id"],
                        "superseded_source": f"{rec.get('source_system')}/{rec.get('source_device')}",
                        "superseded_value": r_val,
                        "winner_rank": source_priority_rank(
                            metric_type, matched_winner.get("source_system"), matched_winner.get("source_device")
                        ),
                        "superseded_rank": rec_rank,
                    }
                )
        else:
            winners.append(rec)

    is_cumulative = bool(METRIC_SPECS.get(metric_type, {}).get("is_cumulative"))
    numeric_vals = [float(w["value"]) for w in winners if w.get("value") is not None]

    union_minutes: float | None = None
    if metric_type in {"sleep_duration", "exercise"}:
        # Compute interval union across ALL non-superseded intervals (and guard if values exceed interval span)
        iv_list = [(parse_timestamp_utc(w["start_time"]), parse_timestamp_utc(w["end_time"])) for w in winners]
        union_minutes = merge_interval_union_minutes(iv_list)
        if numeric_vals:
            raw_sum = round(sum(numeric_vals), 2)
            # For sleep sessions, minutes_asleep <= interval span; if union_minutes > 0 clamp upper bound
            aggregated = min(raw_sum, union_minutes) if union_minutes > 0 else raw_sum
        else:
            aggregated = union_minutes if union_minutes > 0 else None
    elif is_cumulative:
        aggregated = round(sum(numeric_vals), 2) if numeric_vals else None
    else:
        aggregated = round(sum(numeric_vals) / len(numeric_vals), 2) if numeric_vals else None

    primary_src = (
        f"{winners[0].get('source_system')}/{winners[0].get('source_device') or 'unknown'}"
        if winners
        else None
    )
    return {
        "active_records": winners,
        "superseded_pairs": superseded_pairs,
        "conflicts": conflicts,
        "aggregated_value": aggregated,
        "source_priority_used": primary_src,
        "union_minutes": union_minutes,
    }
