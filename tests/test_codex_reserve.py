"""The bundled Codex policy has no dependency on a user's Codex home."""
import sys
import unittest
from unittest.mock import patch

from bridge_mcp.runner import VENDOR


class ReserveTest(unittest.TestCase):
    def test_reserve_in_fresh_bound_retry_and_manual_selection(self):
        with patch.object(sys, "path", [str(VENDOR), *sys.path]):
            from backends import codex_pool as pool, pool_policy as policy

        now = 1_000_000
        table = {"pro": 0, "team": 1}
        cfg = policy.PolicyConfig(tier_table=table)
        codex = object.__new__(pool.CodexPool)
        codex._records = {
            key: pool.AccountRecord(key, index, priority=priority, tier_manual=tier,
                                    quota={"weekly": {"used_percent": used, "reset_at": now + reset}})
            for index, (key, priority, tier, used, reset) in enumerate((
                ("reserve", 99, "pro", 1, 25), ("team", 0, "team", 99, 3600),
                ("spent", 1, "pro", 100, 3600)))
        }
        candidates = codex._policy_candidates(now, {key: True for key in codex._records})
        self.assertEqual([c.last_resort for c in candidates], [True, False, False])
        for pin in (None, policy.Pin("missing")):
            self.assertEqual(policy.selection_order(candidates, now, table, pin=pin),
                             {"team": 1, "spent": 2, "reserve": 3})
            for binding in (policy.Binding(), policy.Binding("reserve")):
                self.assertEqual(policy.decide(binding, candidates, now, cfg, pin=pin).account_id, "team")
                self.assertEqual(policy.next_candidate(binding, candidates, {"team"}, now, cfg, pin=pin).account_id,
                                 "reserve")
        manual = policy.Pin("reserve")
        self.assertEqual(policy.decide(policy.Binding(), candidates, now, cfg, pin=manual).account_id, "reserve")
        self.assertEqual(policy.next_candidate(policy.Binding(), candidates, set(), now, cfg, pin=manual).account_id,
                         "reserve")
        codex._records["team"].quota["weekly"]["used_percent"] = 100
        self.assertEqual(policy.selection_order(candidates, now, table)["reserve"], 1)
        self.assertEqual(policy.decide(policy.Binding(), candidates, now, cfg).account_id, "reserve")
        codex._records["reserve"].quota["weekly"]["used_percent"] = 100
        self.assertEqual(policy.selection_order(candidates, now, table)["reserve"], 3)
        self.assertNotEqual(policy.next_candidate(policy.Binding(), candidates, set(), now, cfg).account_id, "reserve")
        self.assertFalse(policy.Candidate("not-codex", {}, priority=99).last_resort)
