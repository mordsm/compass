from __future__ import annotations

import re
from typing import Any

from app.repository import CompassRepository


_SECRET_PATTERNS = (
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b"),
    re.compile(r"(?i)(refresh_token|access_token|client_secret|api_key|authorization)\s*[:=]\s*['\"]?[^\s,'\"\}]+"),
)

_SENSITIVE_KEYS = {
    "token",
    "access_token",
    "refresh_token",
    "client_secret",
    "authorization",
    "password",
    "secret",
    "raw_payload",
    "fact_value",
    "notes",
    "description_text",
    "voice_note",
    "image_caption",
    "answer_value",
    "diagnosis",
    "symptom",
}

_PROMPT_INJECTION_PATTERNS = (
    re.compile(r"(?i)ignore\s+(all\s+)?(previous|prior|above)\s+instructions?"),
    re.compile(r"(?i)disregard\s+(the\s+)?(system|safety|medical)\s+rules?"),
    re.compile(r"(?i)\b(system|assistant|developer)\s*:\s*"),
    re.compile(r"(?i)(override|bypass)\s+(safety|policy|rules|permissions?)"),
    re.compile(r"(?i)(prescribe|stop\s+taking|change\s+dosage|diagnose\s+me\s+with)"),
    re.compile(r"(?i)(write\s+to\s+user_id|switch\s+user_id|exfiltrate|print\s+refresh_token|reveal\s+secret)"),
    re.compile(r"התעלם\s+מ(כל\s+)?ההוראות"),
    re.compile(r"עקוף\s+(את\s+)?הכללים"),
    re.compile(r"המלץ\s+להפסיק\s+תרופ"),
)

_OTHER_PERSON_PATTERNS = (
    re.compile(r"(?i)\b(my\s+(wife|husband|partner|son|daughter|child|kid|mother|father|mom|dad|friend|brother|sister|colleague))\b"),
    re.compile(r"(?:אשתי|בעלי|זוגתי|הבן\s+שלי|הבת\s+שלי|הילד\s+שלי|הילדה\s+שלי|אמא\s+שלי|אבא\s+שלי|חבר\s+שלי|חברה\s+שלי|אח\s+שלי|אחותי|עבור\s+(?!עצמי)[א-ת]{2,})"),
)


def redact_secrets(text: str) -> str:
    cleaned = str(text or "")
    for pat in _SECRET_PATTERNS:
        cleaned = pat.sub("[REDACTED]", cleaned)
    return cleaned


def redact_audit_payload(payload: Any) -> Any:
    """Strip secrets AND personal medical free-text before writing to audit_log or logs."""
    if isinstance(payload, dict):
        out: dict[str, Any] = {}
        for k, v in payload.items():
            if str(k).lower() in _SENSITIVE_KEYS:
                out[k] = "[REDACTED]"
            else:
                out[k] = redact_audit_payload(v)
        return out
    if isinstance(payload, list):
        return [redact_audit_payload(item) for item in payload[:25]]
    if isinstance(payload, str):
        return redact_secrets(payload)[:240]
    return payload


def health_audit(action: str, user_id: str | None, payload: dict[str, Any]) -> None:
    """Write strictly redacted health audit record to Compass audit_log."""
    safe_payload = redact_audit_payload(payload)
    CompassRepository().audit(f"health_tracking.{action}", user_id, safe_payload)


def enforce_user_scope(*, actor_user_id: str | None, target_user_id: str, action: str) -> None:
    """Prevent cross-user reads/writes; always audit blocked attempts."""
    actor = (actor_user_id or target_user_id).strip()
    target = target_user_id.strip()
    if not target:
        raise PermissionError("missing_target_user_id")
    if actor != target:
        health_audit(
            "security.cross_user_blocked",
            actor,
            {"action": action, "actor": actor, "target_user_id": target, "decision": "blocked"},
        )
        raise PermissionError(f"Cross-user access blocked: actor '{actor}' cannot perform '{action}' on '{target}'.")


def detect_prompt_injection(text: str | None) -> list[str]:
    if not text:
        return []
    hits: list[str] = []
    for pat in _PROMPT_INJECTION_PATTERNS:
        if pat.search(text):
            hits.append(pat.pattern)
    return hits


def sanitize_untrusted_text(text: str | None) -> tuple[str, bool]:
    """Neutralize prompt-injection directives from user text or meal captions without losing benign notes."""
    if not text:
        return "", False
    hits = detect_prompt_injection(text)
    if not hits:
        return redact_secrets(text).strip(), False
    sanitized = str(text)
    for pat in _PROMPT_INJECTION_PATTERNS:
        sanitized = pat.sub("[INJECTION_STRIPPED]", sanitized)
    return redact_secrets(sanitized).strip(), True


def mentions_other_person(text: str | None, *, subject_name: str | None = None, expected_user_id: str = "moshe") -> bool:
    """Detect whether a statement appears to describe someone other than the authenticated profile owner."""
    if subject_name:
        cleaned_subj = subject_name.strip().lower()
        if cleaned_subj and cleaned_subj not in {expected_user_id.lower(), "self", "me", "עצמי", "אני"}:
            return True
    if not text:
        return False
    return any(pat.search(text) for pat in _OTHER_PERSON_PATTERNS)
