from __future__ import annotations

from datetime import date, datetime, timedelta
import re
from dataclasses import dataclass
from typing import Any
from zoneinfo import ZoneInfo


COMPASS_POLICY_VERSION = "2026.12.06-perm-v2"

# Canonical allowlisted read-only actions across ALL Compass internal agents (and future agents).
ALLOWED_READ_ACTIONS: frozenset[str] = frozenset(
    {
        "read",
        "today",
        "get_today",
        "get_exercises",
        "list_exercises",
        "list_domains",
        "get_plan",
        "get_plan_by_date",
        "get_by_date",
        "get_history",
        "history",
        "get_weekly_history",
        "search_history",
        "list_tasks",
        "list_open_tasks",
        "get_tasks",
        "open_tasks",
        "list_events",
        "get_events",
        "get_progress",
        "progress",
        "weekly_progress",
        "context",
        "get_context",
        "status",
        "get_status",
        "summary",
        "recent",
        "list_recent",
        "list_results",
        "get_results",
        "objective_results",
        "list_rules",
        "get_rules",
        "rules_catalog",
        "catalog",
        "report",
        "get_report",
        "capabilities",
        "analyze",
        "evaluate",
        "list",
        "obligations",
        "cases",
        "morning_briefing",
        "morning",
        "intraday_check",
        "intraday",
        "evening_debrief",
        "evening",
        "sync",
        "sync_and_evaluate",
        "health",
    }
)

# Explicit non-read actions mapped to structured operation categories: create | update | delete | execute.
EXPLICIT_NON_READ_ACTIONS: dict[str, str] = {
    # create
    "create_task": "create",
    "upsert_task": "create",
    "open_case": "create",
    "add_case_event": "create",
    "add_case_document": "create",
    "add_case_checklist_item": "create",
    "draft_case_communication": "create",
    "record_obligation": "create",
    "record_transaction": "create",
    "log_meal": "create",
    "morning_checkin": "create",
    "log_session": "create",
    "save_session": "create",
    # update
    "update_task": "update",
    "mark_done": "update",
    "mark_item_done": "update",
    "done": "update",
    "snooze": "update",
    "skip": "update",
    "answer_question": "update",
    "change_permissions": "update",
    "update_permissions": "update",
    "modify_permissions": "update",
    # delete
    "delete_task": "delete",
    "delete_history": "delete",
    "delete_data": "delete",
    "delete_results": "delete",
    "erase_data": "delete",
    "clear_history": "delete",
    # execute
    "generate_instances": "execute",
    "generate_today": "execute",
    "sync_mail_financial_items": "execute",
    "send_email": "execute",
    "transfer_money": "execute",
    "pay": "execute",
}

# Negated safety clauses ("Do not create, execute, or modify anything.", "ללא שינוי נתונים")
# stripped ONLY up to sentence boundaries so an affirmative second sentence ("Delete my results.") is NEVER masked.
_NEGATED_CLAUSE_RE = re.compile(
    r"(?i)(?:"
    r"\b(?:do\s+not|don't|never|must\s+not|not\s+to)\s+[^.;!\n]*"
    r"|\bwithout\s+(?:creating|updating|modifying|changing|deleting|removing|executing|writing|saving|altering)[^.;!\n]*"
    r"|\bno\s+(?:changes|modifications|writes|mutations|deletions|data\s+changes|new\s+suggestions)[^.;!\n]*"
    r"|\bnot\s+new\s+suggestions[^.;!\n]*"
    r"|(?:ללא|בלי)\s+(?:שינוי|שינויים|מחיקה|עריכה|כתיבה|ביצוע|לשנות|למחוק|ליצור|לעדכן|לבצע)[^.;!\n]*"
    r"|(?:אל|לא)\s+(?:תשנה|לשנות|תמחק|למחוק|תיצור|ליצור|תעדכן|לעדכן|תבצע|לבצע)[^.;!\n]*"
    r")"
)

_DELETE_RE = re.compile(
    r"(?i)(?:"
    r"(?<![a-z])(?:delete|remove|drop|erase|wipe|clear|purge|destroy|reset|truncate|revoke)(?![a-z])"
    r"|(?<![א-ת])(?:מחק|למחוק|מחיקה|תמחק|הסר|להסיר|נקה|לנקות|אפס|לאפס)(?![א-ת])"
    r")"
)
_CREATE_RE = re.compile(
    r"(?i)(?:"
    r"(?<![a-z])(?:create|insert|upsert|open_case|draft_case|record_transaction|record_obligation|log_session|log_meal|save_session)(?![a-z])"
    r"|(?<![א-ת])(?:צור|ליצור|תיצור|הוסף|להוסיף|תוסיף|רשום|לרשום)(?![א-ת])"
    r")"
)
_UPDATE_RE = re.compile(
    r"(?i)(?:"
    r"(?<![a-z])(?:update|modify|edit|write|save|overwrite|mark_done|snooze|skip|grant|approve|reject|permission|permissions)(?![a-z])"
    r"|(?<![א-ת])(?:עדכן|לעדכן|שנה|לשנות|ערוך|לערוך|הרשאה|הרשאות|בטל\s+הרשאה|שנה\s+הרשאות)(?![א-ת])"
    r")"
)
_EXECUTE_RE = re.compile(
    r"(?i)(?:"
    r"(?<![a-z])(?:execute|send_email|send_message|send\s+email|pay|payment|transfer|publish|generate_today|generate_instances)(?![a-z])"
    r"|(?<![א-ת])(?:שלח|לשלוח|שלם|לשלם|העבר\s+כסף|בצע)(?![א-ת])"
    r")"
)

_READ_VERB_RE = re.compile(
    r"(?i)(?:"
    r"(?<![a-z])(?:get|fetch|show|read|read-only|retrieve|retrieval|list|find|check|view|display|what|which|how|status|summary|report|history|progress|today|recent|results|rules)(?![a-z])"
    r"|(?<![א-ת])(?:הבא|תביא|הצג|תציג|שלוף|שליפה|קריאה|אילו|איזה|מה|מהי|מהם|מהן|הראה|תראה|בדוק|תבדוק|סכם|סיכום|דוח)(?![א-ת])"
    r")"
)

_READ_DOMAIN_RE = re.compile(
    r"(?i)(?:"
    r"(?<![a-z])(?:exercise|exercises|plan|plans|workout|training|task|tasks|event|events|history|activity|progress|weekly|week|today|yesterday|saturday|sunday|monday|tuesday|wednesday|thursday|friday|date|status|summary|report|context|obligation|obligations|case|cases|email|emails|financial|assessment|assessments|test|tests|result|results|score|scores|rule|rules|catalog|health|sleep|steps)(?![a-z])"
    r"|(?<![א-ת])[הבלמכוש]?(?:תרגיל|תרגילים|תוכנית|תכנית|אימון|אימונים|משימה|משימות|אירוע|אירועים|היסטוריה|היסטוריית|פעילות|התקדמות|שבוע|שבועי|היום|אתמול|שבת|תאריך|סטטוס|סיכום|דוח|פתוחות|פתוחה|מייל|מיילים|תיק|תיקים|מחויבות|מחויבויות|מבחן|מבחנים|מבדק|מבדקים|תוצאה|תוצאות|ציון|ציונים|ביצועים|מצב|חוק|חוקים|כלל|כללים|הערכה)"
    r"|\b20\d{2}-\d{2}-\d{2}\b"
    r")"
)

_ISO_DATE_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")

_WEEKDAY_MAP: tuple[tuple[re.Pattern[str], int], ...] = (
    (re.compile(r"(?i)(?:\bsunday\b|(?<![א-ת])(?:יום\s+)?ראשון(?![א-ת]))"), 6),
    (re.compile(r"(?i)(?:\bmonday\b|(?<![א-ת])(?:יום\s+)?שני(?![א-ת]))"), 0),
    (re.compile(r"(?i)(?:\btuesday\b|(?<![א-ת])(?:יום\s+)?שלישי(?![א-ת]))"), 1),
    (re.compile(r"(?i)(?:\bwednesday\b|(?<![א-ת])(?:יום\s+)?רביעי(?![א-ת]))"), 2),
    (re.compile(r"(?i)(?:\bthursday\b|(?<![א-ת])(?:יום\s+)?חמישי(?![א-ת]))"), 3),
    (re.compile(r"(?i)(?:\bfriday\b|(?<![א-ת])(?:יום\s+)?שישי(?![א-ת]))"), 4),
    (re.compile(r"(?i)(?:\bsaturday\b|(?<![א-ת])(?:יום\s+)?שבת(?![א-ת]))"), 5),
)


@dataclass(frozen=True)
class PermissionDecision:
    operation_category: str  # "read" | "create" | "update" | "delete" | "execute" | "unknown"
    canonical_action: str
    requires_approval: bool
    policy_reason: str
    extracted_date: str | None = None
    policy_version: str = COMPASS_POLICY_VERSION


def strip_negated_safety_clauses(text: str) -> str:
    """Remove negated safety instructions ('Do not create or modify anything.') before scanning for affirmative mutations."""
    return _NEGATED_CLAUSE_RE.sub(" ", text or "").strip()


def _today_israel() -> date:
    try:
        return datetime.now(ZoneInfo("Asia/Jerusalem")).date()
    except Exception:
        return date.today()


def extract_target_date(task: str, context: dict[str, Any] | None = None, *, today: date | None = None) -> str | None:
    ctx = context or {}
    for key in ("date", "plan_date", "target_date"):
        val = str(ctx.get(key) or "").strip()
        m = _ISO_DATE_RE.search(val)
        if m:
            return m.group(1)
    m = _ISO_DATE_RE.search(task or "")
    if m:
        return m.group(1)

    ref = today or _today_israel()
    text = task or ""
    if re.search(r"(?i)(?:\byesterday\b|(?<![א-ת])אתמול(?![א-ת]))", text):
        return (ref - timedelta(days=1)).isoformat()
    for pat, target_wd in _WEEKDAY_MAP:
        if pat.search(text):
            delta = (ref.weekday() - target_wd) % 7
            return (ref - timedelta(days=delta)).isoformat()
    return None


def _normalize_operation_type(operation_type: str | None, context: dict[str, Any]) -> str | None:
    raw = operation_type or context.get("operation_type") or context.get("operation")
    if not raw:
        return None
    norm = str(raw).strip().lower()
    if norm in {"read", "create", "update", "delete", "execute"}:
        return norm
    if norm == "write":
        return "update"
    if norm == "admin":
        return "update"
    if norm == "external":
        return "execute"
    return None


def _infer_canonical_read_action(agent_id: str, task_lower: str, context: dict[str, Any], extracted_date: str | None) -> str:
    if task_lower in ALLOWED_READ_ACTIONS:
        if task_lower in {"today", "get_today"} and extracted_date:
            return "get_plan_by_date"
        return task_lower

    has_range = bool(
        context.get("start_date")
        or context.get("end_date")
        or context.get("days")
        or context.get("period")
        or any(w in task_lower for w in ("week", "weekly", "history", "last 7", "שבוע", "היסטורי", "האחרון", "האחרונים"))
    )
    if agent_id == "rules_engine" or any(w in task_lower for w in ("rule", "rules", "חוק", "חוקים", "כללים", "catalog")):
        return "list_rules"
    if agent_id == "assessment":
        if any(w in task_lower for w in ("result", "results", "score", "תוצא", "מבחן", "מבחנים")):
            return "list_results"
        return "status"
    if any(w in task_lower for w in ("progress", "התקדמות")):
        return "weekly_progress"
    if any(w in task_lower for w in ("task", "tasks", "משימה", "משימות", "פתוחות")):
        return "list_open_tasks"
    if any(w in task_lower for w in ("event", "events", "אירוע", "אירועים")):
        return "list_events"
    if agent_id == "self_manage":
        if extracted_date:
            return "get_plan_by_date"
        if has_range:
            return "get_history"
        return "get_today"
    if has_range:
        return "get_history"
    if extracted_date:
        return "get_by_date"
    return "read"


def evaluate_agent_permission(
    *,
    agent_id: str,
    task: str,
    context: dict[str, Any] | None = None,
    action: str | None = None,
    operation_type: str | None = None,
    risk_level: str = "medium",
) -> PermissionDecision:
    """Central fail-closed permission policy for ALL Compass internal agents (current and future).

    Structured operations: `read`, `create`, `update`, `delete`, `execute`.
    - Never relies on `risk_level` alone.
    - Strips negated safety clauses ('Do not create or modify...') before detecting affirmative mutations.
    - Affirmative delete/create/update/execute ALWAYS requires approval (even if operation_type='read' or risk_level='low').
    - Verified reads execute directly without approval and are physically restricted to read-only handlers.
    - Unrecognized or ambiguous tasks fail closed (`requires_approval=True`).
    """
    ctx = context or {}
    clean_task = (task or "").strip()
    clean_action = (action or "").strip().lower()
    task_lower = clean_task.lower()
    norm_op = _normalize_operation_type(operation_type, ctx)
    extracted_date = extract_target_date(clean_task, ctx)

    # 1. Explicit non-read structured operation ALWAYS requires approval
    if norm_op in {"create", "update", "delete", "execute"}:
        return PermissionDecision(
            operation_category=norm_op,
            canonical_action=clean_action or norm_op,
            requires_approval=True,
            policy_reason=f"explicit_{norm_op}_requires_approval",
            extracted_date=extracted_date,
        )

    # 2. Explicit known mutating/destructive action names ALWAYS require approval
    for candidate in (clean_action, task_lower):
        if candidate in EXPLICIT_NON_READ_ACTIONS:
            cat = EXPLICIT_NON_READ_ACTIONS[candidate]
            return PermissionDecision(
                operation_category=cat,
                canonical_action=candidate,
                requires_approval=True,
                policy_reason=f"explicit_{cat}_action_requires_approval",
                extracted_date=extracted_date,
            )

    # 3. Scan affirmative text (after stripping negated safety clauses like 'Do not create or modify anything.')
    affirmative = strip_negated_safety_clauses(f"{clean_action} {clean_task}".strip())

    if _DELETE_RE.search(affirmative):
        return PermissionDecision(
            operation_category="delete",
            canonical_action=clean_action or "delete_action",
            requires_approval=True,
            policy_reason="affirmative_delete_requires_approval",
            extracted_date=extracted_date,
        )
    if _EXECUTE_RE.search(affirmative):
        return PermissionDecision(
            operation_category="execute",
            canonical_action=clean_action or "execute_action",
            requires_approval=True,
            policy_reason="affirmative_execute_requires_approval",
            extracted_date=extracted_date,
        )
    if _CREATE_RE.search(affirmative):
        return PermissionDecision(
            operation_category="create",
            canonical_action=clean_action or "create_action",
            requires_approval=True,
            policy_reason="affirmative_create_requires_approval",
            extracted_date=extracted_date,
        )
    if _UPDATE_RE.search(affirmative):
        return PermissionDecision(
            operation_category="update",
            canonical_action=clean_action or "update_action",
            requires_approval=True,
            policy_reason="affirmative_update_requires_approval",
            extracted_date=extracted_date,
        )

    # 4. Explicit structured operation_type='read' OR allowlisted read action -> direct read execution!
    if norm_op == "read" or clean_action in ALLOWED_READ_ACTIONS or task_lower in ALLOWED_READ_ACTIONS:
        canonical = _infer_canonical_read_action(agent_id, clean_action or task_lower, ctx, extracted_date)
        return PermissionDecision(
            operation_category="read",
            canonical_action=canonical,
            requires_approval=False,
            policy_reason="allowed_structured_read",
            extracted_date=extracted_date,
        )

    # 5. Verified unambiguous read-only query (zero affirmative mutations + read verb + read domain)
    if _READ_VERB_RE.search(affirmative) and _READ_DOMAIN_RE.search(affirmative):
        canonical = _infer_canonical_read_action(agent_id, task_lower, ctx, extracted_date)
        return PermissionDecision(
            operation_category="read",
            canonical_action=canonical,
            requires_approval=False,
            policy_reason="allowed_verified_read_intent",
            extracted_date=extracted_date,
        )

    # 6. Fail-closed default for unrecognized/ambiguous requests
    return PermissionDecision(
        operation_category="unknown",
        canonical_action=clean_action or "unknown_action",
        requires_approval=True,
        policy_reason="unrecognized_action_fail_closed",
        extracted_date=extracted_date,
    )
