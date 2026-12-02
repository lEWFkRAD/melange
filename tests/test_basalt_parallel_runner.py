"""Unit tests for Pillar 2 — Melange + Basalt Parallel Runner & Counterfactual GSPO Exporter."""
from __future__ import annotations

import dataclasses
import json
import tempfile
import threading
import unittest
from pathlib import Path

from living_replay import house_rules
from living_replay.basalt_parallel_runner import (
    GhostCandidate,
    export_counterfactual_gspo,
    run_parallel_explain,
)
from living_replay.crypto import LocalKeyProvider
from living_replay.store import TimelineStore


class TestBasaltParallelRunner(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.app_file = self.repo / "calc.py"
        self.orig_code = "def double(x):\n    return x * 3  # BUG\n"
        self.app_file.write_text(self.orig_code, encoding="utf-8")

        self.store = TimelineStore(self.root / "timeline")
        self.e1 = self.store.append(
            "main",
            "tool_call",
            {"name": "run-tests", "input": "unittest", "output": "FAIL: double(4) == 12 != 8"},
        )
        self.e2 = self.store.append(
            "main",
            "model_call",
            {"prompt": "diagnose calc.py", "tokens": "double returns x * 3 instead of x * 2", "replayed": False},
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_ghost_candidate_is_frozen_dataclass(self):
        cand = GhostCandidate(
            branch="b1",
            temperature=0.0,
            note="minimal fix",
            verified=True,
            house_rule_violations=[],
            unified_diff="--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-a\n+b\n",
            diff_lines=2,
            tir_hops=1,
            elapsed_s=0.12,
            fork_event_id=5,
            counterexample=None,
        )
        self.assertTrue(dataclasses.is_dataclass(cand))
        with self.assertRaises(dataclasses.FrozenInstanceError):
            cand.verified = False  # type: ignore[misc]

    def test_parallel_explain_selects_shortest_diff_fewest_hops_and_never_mutates_repo(self):
        seen_headers: list[dict[str, str]] = []
        seen_sessions: set[str] = set()
        lock = threading.Lock()

        short_diff = "--- a/calc.py\n+++ b/calc.py\n@@ -1,2 +1,2 @@\n def double(x):\n-    return x * 3  # BUG\n+    return x * 2\n"
        long_diff = (
            "--- a/calc.py\n+++ b/calc.py\n@@ -1,2 +1,4 @@\n def double(x):\n"
            "-    return x * 3  # BUG\n+    # fixed multiplication\n+    val = x * 2\n+    return val\n"
        )

        def fake_caller(**kw):
            with lock:
                seen_headers.append(dict(kw["headers"]))
                seen_sessions.add(kw["session_id"])
            slot = kw["slot"]
            if slot == 0:
                # Fails tests -> counterexample
                return {
                    "verified": False,
                    "unified_diff": "--- a/calc.py\n+++ b/calc.py\n@@ -1,2 +1,2 @@\n-    return x * 3  # BUG\n+    return x * 4\n",
                    "tir_hops": 2,
                    "tokens": "tried x * 4",
                    "tool_calls": [{"name": "sandbox_test", "input": "unittest", "output": "FAIL: 16 != 8"}],
                    "counterexample": "AssertionError: 16 != 8",
                }
            if slot == 1:
                # Verified, long diff, 1 hop
                return {
                    "verified": True,
                    "unified_diff": long_diff,
                    "tir_hops": 1,
                    "tokens": "long verified fix",
                    "tool_calls": [{"name": "sandbox_test", "input": "unittest", "output": "PASS (exit=0)"}],
                }
            if slot == 2:
                # Verified, short diff, 4 hops
                return {
                    "verified": True,
                    "unified_diff": short_diff,
                    "tir_hops": 4,
                    "tokens": "short fix with 4 hops",
                    "tool_calls": [{"name": "sandbox_test", "input": "unittest", "output": "PASS (exit=0)"}],
                }
            # Slot 3: Verified, short diff, 2 hops -> MUST WIN (shortest diff, fewest hops)!
            return {
                "verified": True,
                "unified_diff": short_diff,
                "tir_hops": 2,
                "tokens": "short fix with 2 hops",
                "tool_calls": [{"name": "sandbox_test", "input": "unittest", "output": "PASS (exit=0)"}],
            }

        res = run_parallel_explain(
            self.store,
            "main",
            self.e2,
            repo=self.repo,
            prompt="Fix double(x) so double(4) == 8",
            k=4,
            temperatures=(0.0, 0.35, 0.65, 0.85),
            scope="code",
            caller_fn=fake_caller,
        )

        # Repo on disk must be 100% untouched
        self.assertEqual(self.app_file.read_text(encoding="utf-8"), self.orig_code)

        # Headers & session isolation verified across all 4 concurrent slots
        self.assertEqual(len(seen_headers), 4)
        self.assertEqual(len(seen_sessions), 4)
        for h in seen_headers:
            self.assertEqual(h["X-Basalt-TIR"], "kernel")
            self.assertEqual(h["X-Basalt-Scope"], "code")
            self.assertTrue(h["X-Basalt-Session"].startswith("melange-"))

        # Winner must be slot 3 (diff_lines=2, tir_hops=2 beats slot 2's 4 hops and slot 1's 4 lines)
        self.assertFalse(res["unresolved"])
        self.assertIsNotNone(res["winner"])
        self.assertEqual(res["winner"].branch, res["candidates"][3].branch)
        self.assertEqual(res["winner"].tir_hops, 2)
        self.assertEqual(res["winner"].diff_lines, 2)
        self.assertEqual(res["winner"].house_rule_violations, [])
        self.assertEqual(res["verified_count"], 3)

        # Failed counterexample preserved in result AND TimelineStore
        self.assertEqual(len(res["counterexamples"]), 1)
        self.assertIn("16 != 8", res["counterexamples"][0]["counterexample"])
        failed_branch = res["candidates"][0].branch
        ce_events = [e for e in self.store.events(failed_branch) if e["kind"] == "counterexample"]
        self.assertEqual(len(ce_events), 1)
        self.assertIn("16 != 8", ce_events[0]["payload"]["reason"])

        # Every branch verifies cleanly under hash-chain seal, and parent branch has no new events
        self.assertTrue(self.store.verify("main"))
        self.assertEqual(len(self.store.events("main")), 2)
        for cand in res["candidates"]:
            self.assertTrue(self.store.verify(cand.branch))

    def test_inherited_house_rules_reject_pin_violating_candidates(self):
        # Pin a house rule on parent branch before checkpoint
        cp = self.store.typed_edit("main", "pin", "public_api_version", "v2")
        self.assertEqual(house_rules.pins_on(self.store, "main"), {"public_api_version": "v2"})

        short_diff = "--- a/calc.py\n+++ b/calc.py\n@@ -1,2 +1,2 @@\n-    return x * 3\n+    return x * 2\n"

        def pin_caller(**kw):
            if kw["slot"] == 0:
                # Shorter diff & verified, BUT breaks pinned house rule!
                return {
                    "verified": True,
                    "unified_diff": short_diff,
                    "tir_hops": 1,
                    "values": {"public_api_version": "v1"},
                }
            # Slot 1 upholds the pin
            return {
                "verified": True,
                "unified_diff": short_diff + "+# keep v2\n",
                "tir_hops": 2,
                "values": {"public_api_version": "v2"},
            }

        res = run_parallel_explain(
            self.store,
            "main",
            cp,
            repo=self.repo,
            prompt="Fix calc preserving v2 API",
            k=2,
            caller_fn=pin_caller,
        )

        self.assertEqual(res["pins_inherited"], {"public_api_version": "v2"})
        self.assertEqual(res["candidates"][0].house_rule_violations, ["public_api_version"])
        self.assertEqual(res["candidates"][1].house_rule_violations, [])
        # Slot 1 MUST win despite larger diff because Slot 0 broke a house rule!
        self.assertEqual(res["winner"].branch, res["candidates"][1].branch)
        self.assertEqual(len(res["counterexamples"]), 1)
        self.assertEqual(res["counterexamples"][0]["house_rule_violations"], ["public_api_version"])

    def test_slot_exception_recorded_as_counterexample_without_crashing_siblings(self):
        def flaky_caller(**kw):
            if kw["slot"] == 0:
                raise RuntimeError("simulated slot timeout")
            return {
                "verified": True,
                "unified_diff": "--- a/calc.py\n+++ b/calc.py\n@@ -1 +1 @@\n-a\n+b\n",
                "tir_hops": 1,
            }

        res = run_parallel_explain(
            self.store,
            "main",
            self.e2,
            repo=self.repo,
            prompt="Handle flaky slot",
            k=2,
            caller_fn=flaky_caller,
        )
        self.assertFalse(res["unresolved"])
        self.assertFalse(res["candidates"][0].verified)
        self.assertIn("simulated slot timeout", res["candidates"][0].counterexample or "")
        self.assertTrue(res["candidates"][1].verified)

    def test_export_counterfactual_gspo_pairs_siblings_and_failed_parent(self):
        # Append a failed attempt on parent branch AFTER checkpoint e2
        self.store.append(
            "main",
            "counterexample",
            {"reason": "parent attempt failed unit test"},
        )

        def caller(**kw):
            if kw["slot"] == 0:
                return {
                    "verified": False,
                    "unified_diff": "--- a/calc.py\n+++ b/calc.py\n@@ -1 +1 @@\n-3\n+5\n",
                    "tir_hops": 2,
                    "tokens": "bad sibling",
                    "counterexample": "sibling failed",
                }
            return {
                "verified": True,
                "unified_diff": "--- a/calc.py\n+++ b/calc.py\n@@ -1 +1 @@\n-3\n+2\n",
                "tir_hops": 1,
                "tokens": "good ghost",
            }

        run_parallel_explain(
            self.store,
            "main",
            self.e2,
            repo=self.repo,
            prompt="Fix double(x)",
            k=2,
            scope="code",
            caller_fn=caller,
        )

        out_jsonl = self.root / "gspo.jsonl"
        summary = export_counterfactual_gspo(self.store, out_jsonl)
        # 1 verified ghost x (1 failed parent + 1 failed sibling) = 2 pairs!
        self.assertEqual(summary["exported"], 2)
        self.assertFalse(summary["skipped_encrypted"])
        self.assertEqual(summary["groups"], 1)

        rows = [json.loads(ln) for ln in out_jsonl.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(rows), 2)
        rejected_branches = {r["rejected_branch"] for r in rows}
        self.assertIn("main", rejected_branches)
        for r in rows:
            self.assertEqual(r["regime"], "R3")
            self.assertEqual(r["domain"], "melange_counterfactual")
            self.assertEqual(r["parent_branch"], "main")
            self.assertEqual(r["checkpoint"], self.e2)
            self.assertTrue(r["prefix_hash"])
            self.assertEqual(r["reward_chosen"], 1.0)
            self.assertEqual(r["reward_rejected"], 0.0)

    def test_export_counterfactual_gspo_skips_encrypted_and_accounting_timelines(self):
        # 1. Encrypted timeline MUST be skipped when skip_encrypted=True
        kp = LocalKeyProvider(LocalKeyProvider.generate())
        enc_store = TimelineStore(self.root / "enc_timeline", key_provider=kp)
        cp = enc_store.append("main", "context_note", {"text": "client SSN 000-00-0000"})

        def ok_caller(**kw):
            return {
                "verified": kw["slot"] == 1,
                "unified_diff": "--- a/l.beancount\n+++ b/l.beancount\n@@ -1 +1 @@\n-1\n+2\n",
                "tir_hops": 1,
                "counterexample": None if kw["slot"] == 1 else "unbalanced",
            }

        run_parallel_explain(
            enc_store,
            "main",
            cp,
            repo=self.repo,
            prompt="Reconcile client ledger",
            k=2,
            scope="accounting",
            caller_fn=ok_caller,
        )

        enc_out = self.root / "enc_gspo.jsonl"
        enc_res = export_counterfactual_gspo(enc_store, enc_out, skip_encrypted=True)
        self.assertEqual(enc_res["exported"], 0)
        self.assertTrue(enc_res["skipped_encrypted"])
        self.assertFalse(enc_out.exists())

        # 2. Even on an unencrypted store, scope="accounting" (no_rsi_export=True) MUST be skipped!
        acct_store = TimelineStore(self.root / "acct_unenc")
        acp = acct_store.append("main", "context_note", {"text": "accounting task", "scope": "accounting", "no_rsi_export": True})
        run_parallel_explain(
            acct_store,
            "main",
            acp,
            repo=self.repo,
            prompt="Reconcile ledger",
            k=2,
            scope="accounting",
            caller_fn=ok_caller,
        )
        acct_out = self.root / "acct_gspo.jsonl"
        acct_res = export_counterfactual_gspo(acct_store, acct_out, skip_encrypted=True)
        self.assertEqual(acct_res["exported"], 0)
        self.assertGreater(acct_res["skipped_no_export"], 0)
        self.assertEqual(acct_out.read_text(encoding="utf-8").strip(), "")

    def test_12_slot_concurrent_fanout_with_distinct_sessions(self):
        sessions: set[str] = set()
        lock = threading.Lock()

        def slot12_caller(**kw):
            with lock:
                sessions.add(kw["session_id"])
            if kw["slot"] == 7:
                return {
                    "verified": True,
                    "unified_diff": "--- a/calc.py\n+++ b/calc.py\n@@ -1 +1 @@\n-3\n+2\n",
                    "tir_hops": 1,
                    "tokens": "slot 7 clean winner",
                }
            return {
                "verified": False,
                "unified_diff": "",
                "tir_hops": 2,
                "counterexample": f"slot {kw['slot']} failed",
            }

        res = run_parallel_explain(
            self.store,
            "main",
            self.e2,
            repo=self.repo,
            prompt="12-slot search",
            k=12,
            scope="code",
            caller_fn=slot12_caller,
        )
        self.assertEqual(len(res["candidates"]), 12)
        self.assertEqual(len(sessions), 12)
        self.assertEqual(res["verified_count"], 1)
        self.assertEqual(res["winner"].branch, res["candidates"][7].branch)
        self.assertEqual(len(res["counterexamples"]), 11)
        for cand in res["candidates"]:
            self.assertTrue(self.store.verify(cand.branch))


if __name__ == "__main__":
    unittest.main()
