# -*- coding: utf-8 -*-
import importlib.util
import tempfile
import unittest
from pathlib import Path


def _load_tool():
    path = Path(__file__).resolve().parents[1] / "tools" / "toggle_quiet_hours.py"
    spec = importlib.util.spec_from_file_location("toggle_quiet_hours", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class TestToggleQuietHours(unittest.TestCase):
    def test_updates_commented_example_lines(self):
        tool = _load_tool()
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text(
                "\n".join(
                    [
                        "# ENABLE_QUIET_HOURS=false",
                        "# QUIET_START_TIME=00:00",
                        "# QUIET_END_TIME=07:00",
                        "",
                    ]
                ),
                encoding="utf-8",
            )
            self.assertTrue(
                tool.update_env_config(
                    enable=True, start="22:00", end="07:30", env_file=env_file
                )
            )
            text = env_file.read_text(encoding="utf-8")
        self.assertIn("ENABLE_QUIET_HOURS=true", text)
        self.assertIn("QUIET_START_TIME=22:00", text)
        self.assertIn("QUIET_END_TIME=07:30", text)
        self.assertNotIn("# ENABLE_QUIET_HOURS=", text)
        self.assertNotIn("# QUIET_START_TIME=", text)

    def test_time_only_update_matches_spaced_comments(self):
        tool = _load_tool()
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text(
                "# QUIET_START_TIME=00:00\n# QUIET_END_TIME=07:00\n",
                encoding="utf-8",
            )
            self.assertTrue(
                tool.update_env_config(start="12:00", end="14:00", env_file=env_file)
            )
            text = env_file.read_text(encoding="utf-8")
        self.assertIn("QUIET_START_TIME=12:00", text)
        self.assertIn("QUIET_END_TIME=14:00", text)
        self.assertNotIn("# QUIET_START_TIME=", text)
