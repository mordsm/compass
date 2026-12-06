from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any


HEALTH_COMPANION_ENV = Path(r"C:\workspace\health_companion\.env")


def _read_hc_api_key() -> str:
    env_val = os.environ.get("HC_API_KEY", "").strip()
    if env_val:
        return env_val
    if HEALTH_COMPANION_ENV.is_file():
        for line in HEALTH_COMPANION_ENV.read_text(encoding="utf-8").splitlines():
            if line.strip().startswith("HC_API_KEY="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return "dev-health-companion-key"


class HealthCompanionClient:
    """Thin loopback HTTP client allowing Compass to query standalone health_companion (:8032)."""

    def __init__(self, *, base_url: str | None = None, timeout: float = 2.0) -> None:
        self.base_url = (base_url or os.environ.get("COMPASS_HEALTH_COMPANION_URL", "http://127.0.0.1:8032")).rstrip("/")
        self.timeout = timeout

    def _headers(self, user_id: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {_read_hc_api_key()}",
            "X-Actor-User-ID": user_id,
            "Accept": "application/json",
        }

    def get_short_morning_line(self, *, user_id: str = "moshe") -> str | None:
        """Fetch a single concise Hebrew health tracking line for Compass morning brief (never blocks)."""
        url = f"{self.base_url}/api/v1/report?{urllib.parse.urlencode({'user_id': user_id, 'max_questions': 1})}"
        req = urllib.request.Request(url, headers=self._headers(user_id), method="GET")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=self.timeout) as resp:
                if resp.status != 200:
                    return None
                data = json.loads(resp.read().decode("utf-8"))
                spoken = str(data.get("spoken_summary_he") or "").strip()
                return spoken[:260] if spoken else None
        except Exception:
            return None
