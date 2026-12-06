from __future__ import annotations

from datetime import date, datetime, timedelta
import os
from pathlib import Path
import subprocess
import sys
from typing import Any
from zoneinfo import ZoneInfo
import webbrowser

from app.config import get_settings
from app.services.http_adapter import get_json, post_json
from app.services.local_agent_launcher import ensure_self_manage_running


def _read_self_manage_db_url() -> str | None:
    """Resolve read-only Postgres connection URL for self_manage without exposing credentials."""
    env_url = os.environ.get("SELF_MANAGE_DATABASE_URL", "").strip()
    if env_url:
        return env_url.replace("postgresql+psycopg://", "postgresql://")
    sm_env = get_settings().self_manage_path.resolve() / ".env"
    if sm_env.is_file():
        try:
            for raw in sm_env.read_text(encoding="utf-8", errors="replace").splitlines():
                line = raw.strip()
                if line.startswith("DATABASE_URL="):
                    val = line.split("=", 1)[1].strip().strip('"').strip("'")
                    if val:
                        return val.replace("postgresql+psycopg://", "postgresql://")
        except OSError:
            return None
    return None


def _today_israel() -> date:
    try:
        return datetime.now(ZoneInfo("Asia/Jerusalem")).date()
    except Exception:
        return date.today()


def _fetch_plan_items_readonly(conn: Any, plan_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT
            pi.id AS plan_item_id,
            pi.order_index,
            pi.kind,
            pi.minutes_planned,
            d.slug AS domain_slug,
            d.label AS domain_label,
            e.id AS exercise_id,
            e.slug AS exercise_slug,
            e.label AS exercise_label,
            e.minutes_default,
            e.notes,
            e.how_to,
            e.measurement,
            e.common_mistakes
        FROM plan_item pi
        JOIN domain d ON d.id = pi.domain_id
        JOIN exercise e ON e.id = pi.exercise_id
        WHERE pi.plan_id = %s
        ORDER BY pi.order_index ASC
        """,
        (plan_id,),
    ).fetchall()

    items: list[dict[str, Any]] = []
    for row in rows:
        plan_item_id = int(row[0])
        last_log = conn.execute(
            """
            SELECT completed, minutes, ts, notes
            FROM action_log
            WHERE plan_item_id = %s
            ORDER BY ts DESC
            LIMIT 1
            """,
            (plan_item_id,),
        ).fetchone()
        if not last_log:
            status = "pending"
        elif last_log[0]:
            status = "completed"
        else:
            status = "partial"

        items.append(
            {
                "plan_item_id": plan_item_id,
                "order": int(row[1] or 0),
                "kind": row[2],
                "minutes_planned": int(row[3] or row[9] or 0),
                "domain": {
                    "slug": row[4],
                    "label": row[5] or row[4],
                },
                "exercise": {
                    "id": int(row[6]),
                    "slug": row[7],
                    "label": row[8] or row[7],
                    "minutes_default": int(row[9] or 0),
                    "notes": row[10],
                    "how_to": row[11] if isinstance(row[11], list) else [],
                    "measurement": row[12],
                    "common_mistakes": row[13] if isinstance(row[13], list) else [],
                },
                "status": status,
                "last_logged_at": last_log[2].isoformat() if (last_log and last_log[2]) else None,
            }
        )
    return items


class SelfManagementAdapter:
    def ui_urls(self, plan_item_id: int | str | None = None) -> dict[str, str]:
        base_url = get_settings().self_manage_base_url.rstrip("/")
        urls = {
            "today": f"{base_url}/static/index.html",
            "profile": f"{base_url}/static/profile.html",
        }
        if plan_item_id:
            urls["session"] = f"{base_url}/static/session.html?plan_item_id={plan_item_id}"
        return urls

    def open_ui(self, plan_item_id: int | str | None = None) -> dict[str, Any]:
        ensure_self_manage_running()
        urls = self.ui_urls(plan_item_id)
        target = urls.get("session") or urls["today"]
        warnings = []

        try:
            if sys.platform.startswith("win"):
                os.startfile(target)  # type: ignore[attr-defined]
                return {"opened": True, "url": target, "urls": urls, "open_method": "os.startfile"}
        except Exception as exc:  # pragma: no cover - depends on local desktop integration
            warnings.append(str(exc))

        try:
            if sys.platform.startswith("win"):
                subprocess.run(
                    [
                        "powershell",
                        "-NoProfile",
                        "-Command",
                        "Start-Process",
                        target,
                    ],
                    check=True,
                    timeout=5,
                )
                return {
                    "opened": True,
                    "url": target,
                    "urls": urls,
                    "open_method": "powershell.Start-Process",
                    "warning": "; ".join(warnings) if warnings else "",
                }
        except Exception as exc:  # pragma: no cover - depends on local desktop integration
            warnings.append(str(exc))

        try:
            opened = bool(webbrowser.open(target, new=2))
            return {
                "opened": opened,
                "url": target,
                "urls": urls,
                "open_method": "webbrowser.open",
                "warning": "; ".join(warnings) if warnings else "",
            }
        except Exception as exc:  # pragma: no cover - depends on local desktop integration
            warnings.append(str(exc))
            return {"opened": False, "url": target, "urls": urls, "warning": "; ".join(warnings)}

    def list_domains(self) -> dict[str, Any]:
        ensure_self_manage_running()
        return get_json(get_settings().self_manage_base_url, "/api/domains")

    def list_exercises(self) -> dict[str, Any]:
        ensure_self_manage_running()
        return get_json(get_settings().self_manage_base_url, "/api/exercises", timeout=3.0)

    def list_cardio_candidates(self) -> dict[str, Any]:
        ensure_self_manage_running()
        return get_json(get_settings().self_manage_base_url, "/api/exercises/cardio-candidates", timeout=3.0)

    def get_today(self) -> dict[str, Any]:
        ensure_self_manage_running()
        return get_json(get_settings().self_manage_base_url, "/api/today")

    def get_plan_by_date(self, target_date: str) -> dict[str, Any]:
        """Read-only retrieval of a stored self_manage daily plan and full exercises for YYYY-MM-DD."""
        try:
            parsed_date = date.fromisoformat(str(target_date)[:10])
        except ValueError:
            return {"connected": False, "error": f"invalid_date:{target_date}", "found": False, "items": []}

        db_url = _read_self_manage_db_url()
        if not db_url:
            if parsed_date == _today_israel():
                return self.get_today()
            return {
                "connected": False,
                "found": False,
                "plan_date": parsed_date.isoformat(),
                "items": [],
                "warning": "self_manage read-only DB URL not configured for historical dates.",
            }

        try:
            import psycopg

            with psycopg.connect(db_url, connect_timeout=4) as conn:
                pl = conn.execute(
                    "SELECT id, plan_date, algorithm_version, context_snapshot FROM plan WHERE plan_date = %s ORDER BY id DESC LIMIT 1",
                    (parsed_date,),
                ).fetchone()
                latest_row = conn.execute(
                    "SELECT id, plan_date, algorithm_version FROM plan ORDER BY plan_date DESC LIMIT 1"
                ).fetchone()
                latest_date_str = str(latest_row[1]) if latest_row else None

                if not pl:
                    latest_items = _fetch_plan_items_readonly(conn, int(latest_row[0])) if latest_row else []
                    return {
                        "connected": True,
                        "source": "self_manage_db_readonly",
                        "found": False,
                        "plan_id": None,
                        "plan_date": parsed_date.isoformat(),
                        "items": [],
                        "message_he": (
                            f"לא נמצאה תוכנית תרגילים שמורה לתאריך {parsed_date.isoformat()}."
                            + (f" התאריך האחרון עם תוכנית שמורה הוא {latest_date_str}." if latest_date_str else "")
                        ),
                        "latest_available_plan_date": latest_date_str,
                        "latest_available_items_count": len(latest_items),
                    }

                items = _fetch_plan_items_readonly(conn, int(pl[0]))
                return {
                    "connected": True,
                    "source": "self_manage_db_readonly",
                    "found": True,
                    "plan_id": int(pl[0]),
                    "plan_date": str(pl[1]),
                    "algorithm_version": pl[2] or "db_v1",
                    "context_snapshot": pl[3],
                    "items": items,
                    "latest_available_plan_date": latest_date_str,
                }
        except Exception as exc:
            return {
                "connected": False,
                "found": False,
                "plan_date": parsed_date.isoformat(),
                "items": [],
                "warning": f"self_manage_history_read_failed:{type(exc).__name__}",
            }

    def get_plans_history(
        self,
        *,
        start_date: str | None = None,
        end_date: str | None = None,
        days: int = 7,
    ) -> dict[str, Any]:
        """Read-only retrieval of stored self_manage plans & exercises over a date range."""
        today = _today_israel()
        try:
            end_d = date.fromisoformat(str(end_date)[:10]) if end_date else today
        except ValueError:
            end_d = today
        safe_days = max(1, min(int(days or 7), 90))
        try:
            start_d = date.fromisoformat(str(start_date)[:10]) if start_date else (end_d - timedelta(days=safe_days - 1))
        except ValueError:
            start_d = end_d - timedelta(days=safe_days - 1)
        if start_d > end_d:
            start_d, end_d = end_d, start_d

        db_url = _read_self_manage_db_url()
        if not db_url:
            return {
                "connected": False,
                "start_date": start_d.isoformat(),
                "end_date": end_d.isoformat(),
                "plans": [],
                "warning": "self_manage read-only DB URL not configured.",
            }

        try:
            import psycopg

            with psycopg.connect(db_url, connect_timeout=4) as conn:
                rows = conn.execute(
                    """
                    SELECT id, plan_date, algorithm_version, context_snapshot
                    FROM plan
                    WHERE plan_date >= %s AND plan_date <= %s
                    ORDER BY plan_date DESC
                    LIMIT 31
                    """,
                    (start_d, end_d),
                ).fetchall()
                plans: list[dict[str, Any]] = []
                for pl in rows:
                    items = _fetch_plan_items_readonly(conn, int(pl[0]))
                    plans.append(
                        {
                            "plan_id": int(pl[0]),
                            "plan_date": str(pl[1]),
                            "algorithm_version": pl[2] or "db_v1",
                            "items": items,
                            "exercise_count": len(items),
                        }
                    )

                total_stored = int(conn.execute("SELECT count(*) FROM plan").fetchone()[0])
                latest_plans_outside_range: list[dict[str, Any]] = []
                if not plans and total_stored > 0:
                    recent_rows = conn.execute(
                        "SELECT id, plan_date, algorithm_version FROM plan ORDER BY plan_date DESC LIMIT 5"
                    ).fetchall()
                    for pl in recent_rows:
                        items = _fetch_plan_items_readonly(conn, int(pl[0]))
                        latest_plans_outside_range.append(
                            {
                                "plan_id": int(pl[0]),
                                "plan_date": str(pl[1]),
                                "in_requested_range": False,
                                "items": items,
                                "exercise_count": len(items),
                            }
                        )

                return {
                    "connected": True,
                    "source": "self_manage_db_readonly",
                    "start_date": start_d.isoformat(),
                    "end_date": end_d.isoformat(),
                    "plans_in_range_count": len(plans),
                    "total_plans_stored": total_stored,
                    "plans": plans,
                    "latest_stored_plans_outside_range": latest_plans_outside_range,
                }
        except Exception as exc:
            return {
                "connected": False,
                "start_date": start_d.isoformat(),
                "end_date": end_d.isoformat(),
                "plans": [],
                "warning": f"self_manage_history_read_failed:{type(exc).__name__}",
            }

    def get_hourly_reminder(self) -> dict[str, Any]:
        ensure_self_manage_running()
        return get_json(get_settings().self_manage_base_url, "/api/hourly-reminder")

    def generate_today(self, profile: dict[str, Any] | None = None, overwrite: bool = True) -> dict[str, Any]:
        ensure_self_manage_running()
        return post_json(
            get_settings().self_manage_base_url,
            "/api/today/generate",
            {"overwrite": overwrite, "profile": profile},
        )

    def log_session(
        self,
        plan_item_id: int | str,
        completed: bool = True,
        minutes: int = 10,
        notes: str | None = None,
    ) -> dict[str, Any]:
        ensure_self_manage_running()
        return post_json(
            get_settings().self_manage_base_url,
            f"/api/session/{plan_item_id}/log",
            {
                "completed": completed,
                "minutes": minutes,
                "notes": notes or "Logged via Accountability Coach",
            },
        )
