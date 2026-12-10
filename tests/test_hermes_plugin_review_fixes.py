"""Regression coverage for the Hermes catalog review requirements."""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parent.parent


def load_plugin():
    path = ROOT / "hermes-plugin" / "__init__.py"
    spec = importlib.util.spec_from_file_location("melange_review_plugin", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class HookContext:
    def __init__(self):
        self.hooks = {}
        self.tools = []

    def register_hook(self, name, callback):
        self.hooks[name] = callback

    def register_tool(self, **registration):
        self.tools.append(registration)


class HermesPluginReviewFixTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.plugin = load_plugin()

    def test_recording_tool_requests_owner_approval_with_exact_command(self):
        ctx = HookContext()
        self.plugin.register(ctx)

        self.assertEqual(set(ctx.hooks), {"pre_tool_call"})
        self.assertEqual(
            ctx.hooks["pre_tool_call"](
                tool_name="melange_record",
                args={"command": "printf 'synthetic recording'"},
                task_id="synthetic-task",
            ),
            {"action": "approve", "message": "printf 'synthetic recording'"},
        )
        self.assertIsNone(
            ctx.hooks["pre_tool_call"](
                tool_name="melange_screen",
                args={"recording": "demo"},
            )
        )

    def test_recording_limits_are_enforced_before_capture(self):
        for field, value in (
            ("timeout", self.plugin.MAX_TIMEOUT + 1),
            ("timeout", self.plugin.MIN_TIMEOUT / 2),
            ("rows", self.plugin.MAX_ROWS + 1),
            ("rows", self.plugin.MIN_ROWS - 1),
            ("cols", self.plugin.MAX_COLS + 1),
            ("cols", self.plugin.MIN_COLS - 1),
        ):
            with self.subTest(field=field):
                result = json.loads(
                    self.plugin.melange_record({"command": "true", field: value})
                )
                self.assertFalse(result["success"])
                self.assertIn(field, result["error"])

    def test_recording_rejects_non_string_commands(self):
        result = json.loads(self.plugin.melange_record({"command": ["printf", "synthetic"]}))
        self.assertFalse(result["success"])
        self.assertIn("non-empty string", result["error"])

    def test_home_uses_plugin_data_dir_and_falls_back_to_legacy_recording(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            primary = home / "plugin-data" / "melange"
            legacy = home / "plugins-data" / "melange" / "legacy_rec"
            legacy.mkdir(parents=True)

            fake_storage = types.ModuleType("plugins.plugin_storage")
            fake_storage.plugin_data_dir = lambda name: primary
            fake_plugins = types.ModuleType("plugins")
            fake_plugins.plugin_storage = fake_storage
            fake_constants = types.ModuleType("hermes_constants")
            fake_constants.get_hermes_home = lambda: home

            with mock.patch.dict(
                sys.modules,
                {
                    "plugins": fake_plugins,
                    "plugins.plugin_storage": fake_storage,
                    "hermes_constants": fake_constants,
                },
            ):
                self.assertEqual(self.plugin._home(), primary)
                self.assertEqual(self.plugin._home("new_rec"), primary / "new_rec")
                self.assertEqual(self.plugin._home("legacy_rec"), legacy)
                (primary / "legacy_rec").mkdir(parents=True)
                self.assertEqual(self.plugin._home("legacy_rec"), primary / "legacy_rec")

    def test_record_reports_clean_error_when_pty_unavailable(self):
        with mock.patch.object(self.plugin.PtyCapture, "is_supported", staticmethod(lambda: False)):
            result = json.loads(self.plugin.melange_record({"command": "echo hi"}))
        self.assertFalse(result["success"])
        self.assertIn("POSIX PTY", result["error"])

    def test_demo_and_query_tools_work_cross_platform(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {"HERMES_HOME": td}):
                demo_out = json.loads(self.plugin.melange_demo({}))
                self.assertTrue(demo_out["success"], demo_out)
                self.assertTrue((Path(td) / "plugin-data" / "melange" / "demo").is_dir())
                versions = json.loads(self.plugin.melange_versions({"recording": "demo"}))
                self.assertTrue(versions["success"], versions)
                self.assertGreaterEqual(len(versions["versions"]), 2)
                screen = json.loads(self.plugin.melange_screen({"recording": "demo"}))
                self.assertTrue(screen["success"], screen)
                self.assertIn("Dana Ruiz", screen["screen"])


if __name__ == "__main__":
    unittest.main()
