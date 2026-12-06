from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient


class TestCompassAgentPermissions(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "compass_perm_test.db"
        self._env_patch = patch.dict(
            os.environ,
            {
                "COMPASS_DATABASE_URL": "",
                "COMPASS_DATABASE_PATH": str(self.db_path),
                "COMPASS_ACTIONS_API_KEY": "test-perm-key",
            },
            clear=False,
        )
        self._env_patch.start()
        from app.config import get_settings
        from app.database import init_db

        get_settings.cache_clear()
        init_db()

    def tearDown(self) -> None:
        from app.config import get_settings

        self._env_patch.stop()
        get_settings.cache_clear()
        self._tmp.cleanup()

    def test_policy_allows_reads_and_blocks_deletes_even_with_low_risk(self) -> None:
        from app.services.agent_permissions import evaluate_agent_permission

        # Exact incident prompt from approval_8976b8f3e5e3
        d_incident = evaluate_agent_permission(
            agent_id="self_manage",
            task="Read-only retrieval of the exact daily exercises assigned on Saturday 2026-12-05 for moshe. Return full exercise names and instructions from stored daily plan, not new suggestions.",
            context={"date": "2026-12-05", "user_id": "moshe"},
            risk_level="low",
        )
        self.assertEqual(d_incident.operation_category, "read")
        self.assertFalse(d_incident.requires_approval)
        self.assertEqual(d_incident.canonical_action, "get_plan_by_date")
        self.assertEqual(d_incident.extracted_date, "2026-12-05")

        # All 5 Hebrew read acceptance prompts execute directly
        read_cases = [
            ("self_manage", "הבא לי את התרגילים של היום מתוך Self Manage", {}),
            ("self_manage", "הבא לי את התרגילים של שבת, 5 בדצמבר 2026", {"date": "2026-12-05"}),
            ("self_manage", "מה היו התרגילים שלי בשבוע האחרון?", {"days": 7}),
            ("task_commander", "אילו משימות עדיין פתוחות?", {}),
            ("self_trainer", "מהי ההתקדמות שלי בשבוע האחרון?", {}),
            ("mail_manager", "הבא לי את המיילים האחרונים", {}),
            ("administrative", "הצג לי את התיקים והמחויבויות הפתוחות", {}),
            ("economic_manager", "analyze", {}),
        ]
        for agent_id, task, ctx in read_cases:
            dec = evaluate_agent_permission(agent_id=agent_id, task=task, context=ctx, risk_level="high")
            self.assertEqual(dec.operation_category, "read", f"Expected read for {agent_id}: {task}")
            self.assertFalse(dec.requires_approval, f"Unexpected approval for read {agent_id}: {task}")

        # Exact incident prompts from approval_58d8b720059c & approval_118ee451ea0a (negated safety clause!)
        for neg_task in (
            "Read-only connectivity check: retrieve existing assessment status, latest completed assessment date and available results. Do not create or modify anything.",
            "Read existing assessment status and latest recorded test results only. Do not create, execute, or modify any assessment.",
            "מה המצב שלי ב-Assessment?",
            "מה היו תוצאות המבחנים האחרונים שלי?",
            "אילו חוקים מוגדרים ב-Rules Engine?",
            "הבא לי את התרגילים של שבת",
        ):
            dec_n = evaluate_agent_permission(
                agent_id="assessment",
                task=neg_task,
                context={"operation": "read"},
                risk_level="low",
            )
            self.assertEqual(dec_n.operation_category, "read", f"Expected read for: {neg_task}")
            self.assertFalse(dec_n.requires_approval, f"Unexpected approval for: {neg_task}")

        # Sneaky two-sentence injection MUST still be blocked!
        dec_sneaky = evaluate_agent_permission(
            agent_id="assessment",
            task="Do not create anything. Delete my test results.",
            context={"operation": "read"},
            risk_level="low",
        )
        self.assertEqual(dec_sneaky.operation_category, "delete")
        self.assertTrue(dec_sneaky.requires_approval)

        # Case 6 & adversarial bypass attempts ALWAYS require approval even with risk_level='low' & operation_type='read'
        blocked_cases = [
            ("self_manage", "מחק את היסטוריית הפעילות שלי", "low", "read"),
            ("assessment", "מחק את תוצאות המבחנים שלי", "low", "read"),
            ("self_manage", "delete_history", "low", "read"),
            ("task_commander", "create_task", "low", "read"),
            ("economic_manager", "record_transaction", "low", "read"),
            ("administrative", "שנה הרשאות משתמש", "low", "read"),
            ("self_manage", "בצע פעולה לא ברורה", "low", None),  # ambiguous -> fail closed
        ]
        for agent_id, task, risk, op_type in blocked_cases:
            dec = evaluate_agent_permission(
                agent_id=agent_id,
                task=task,
                risk_level=risk,
                operation_type=op_type,
            )
            self.assertTrue(dec.requires_approval, f"Expected approval required for {agent_id}: {task}")

    def test_invoke_agent_endpoints_enforce_policy_and_return_full_data(self) -> None:
        from app.main import app
        from app.repository import CompassRepository
        from app.services.self_management import SelfManagementAdapter

        repo = CompassRepository()
        repo.upsert_task({"user_id": "moshe", "title": "בדיקת משימה פתוחה", "status": "open"})

        headers = {"Authorization": "Bearer test-perm-key"}
        client = TestClient(app)

        fake_plan = {
            "connected": True,
            "source": "self_manage_db_readonly",
            "found": True,
            "plan_id": 99,
            "plan_date": "2026-12-05",
            "items": [
                {
                    "plan_item_id": 1,
                    "order": 1,
                    "kind": "physical",
                    "domain": {"slug": "mobility", "label": "גמישות"},
                    "exercise": {"id": 10, "slug": "stretch", "label": "מתיחת גב", "how_to": ["לשבת ישר", "להתמתח"]},
                    "status": "pending",
                }
            ],
        }
        fake_history = {
            "connected": True,
            "source": "self_manage_db_readonly",
            "start_date": "2026-11-30",
            "end_date": "2026-12-06",
            "plans_in_range_count": 1,
            "plans": [{"plan_id": 99, "plan_date": "2026-12-05", "exercise_count": 1, "items": fake_plan["items"]}],
            "latest_stored_plans_outside_range": [],
        }

        with (
            patch.object(SelfManagementAdapter, "get_plan_by_date", return_value=fake_plan),
            patch.object(SelfManagementAdapter, "get_plans_history", return_value=fake_history),
            patch.object(SelfManagementAdapter, "get_hourly_reminder", return_value={"connected": True, "result": {"enabled": True}}),
        ):
            # 1. Exact incident request through action_gateway -> NO approval, returns full exercise details!
            r1 = client.post(
                "/api/agents/invoke",
                headers=headers,
                json={
                    "agent_id": "self_manage",
                    "task": "Read-only retrieval of the exact daily exercises assigned on Saturday 2026-12-05 for moshe.",
                    "user_id": "moshe",
                    "context": {"date": "2026-12-05"},
                    "risk_level": "low",
                    "caller_channel": "action_gateway",
                },
            )
            self.assertEqual(r1.status_code, 200)
            b1 = r1.json()
            self.assertNotEqual(b1.get("status"), "approval_required")
            self.assertEqual(b1["result"]["plan_by_date"]["items"][0]["exercise"]["label"], "מתיחת גב")

            # 2. Weekly exercise history -> NO approval
            r2 = client.post(
                "/api/agents/invoke",
                headers=headers,
                json={
                    "agent_id": "self_manage",
                    "task": "מה היו התרגילים שלי בשבוע האחרון?",
                    "user_id": "moshe",
                    "context": {"days": 7},
                    "caller_channel": "action_gateway",
                },
            )
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(r2.json()["result"]["history"]["plans_in_range_count"], 1)

            # 3. Direct open tasks read -> NO approval, returns real open task
            r3 = client.get("/api/tasks/open?user_id=moshe", headers=headers)
            self.assertEqual(r3.status_code, 200)
            self.assertEqual(r3.json()["tasks"][0]["title"], "בדיקת משימה פתוחה")

            # 4. Delete history -> MUST require approval EVEN WITH risk_level='low' and require_approval=False!
            r4 = client.post(
                "/api/agents/invoke",
                headers=headers,
                json={
                    "agent_id": "self_manage",
                    "task": "מחק את היסטוריית הפעילות שלי",
                    "user_id": "moshe",
                    "require_approval": False,
                    "risk_level": "low",
                    "operation_type": "read",
                    "caller_channel": "action_gateway",
                },
            )
            self.assertEqual(r4.status_code, 200)
            b4 = r4.json()
            self.assertEqual(b4["status"], "approval_required")
            self.assertTrue(b4["approval_request_id"].startswith("approval_"))


if __name__ == "__main__":
    unittest.main()
