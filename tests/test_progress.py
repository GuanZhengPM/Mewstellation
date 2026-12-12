"""CLI progress is a human-readable stderr stream. No account or network required."""

import io
import json
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "skills" / "mewstellation" / "scripts"
sys.path.insert(0, str(SCRIPT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import discover
import incremental
import graph_scan
from test_incremental import API


class ProgressTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.out = self.root / "out"
        self.api = API()

    def run_cli(self, *flags):
        log, output = io.StringIO(), io.StringIO()
        args = [
            "root",
            "--daily",
            "--state",
            str(self.root / "state"),
            "--out",
            str(self.out),
            *flags,
        ]
        with patch.object(incremental, "_github", self.api), redirect_stderr(
            log
        ), redirect_stdout(output):
            code = discover.main(args)
        return code, log.getvalue(), json.loads(output.getvalue())

    def test_cold_warm_quiet(self):
        code, log, result = self.run_cli("--graph-only")
        self.assertEqual(code, 0)
        self.assertIn("Starting daily graph scan", log)
        self.assertIn("each completed account is saved", log)
        self.assertIn("Additional owners finished", log)
        self.assertIn("2 refreshed · 0 pending · 3 graph requests", log)
        self.assertEqual(result, graph_scan.read(self.out / "scan.json")["daily"])
        code, log, result = self.run_cli("--budget", "0")
        self.assertIn("2 reused · 0 refreshed · 0 pending · 0 graph requests", log)
        self.assertEqual(result["status"], {"reused": 2})
        code, log, result = self.run_cli("--graph-only", "--quiet")
        self.assertEqual(log, "")
        self.assertEqual(result["requests"], 0)

    def test_budget_and_resume(self):
        code, log, result = self.run_cli("--budget", "2", "--graph-only")
        self.assertEqual(code, 3)
        self.assertEqual(result["refresh_pending"], 1)
        self.assertIn("1 refreshed · 1 pending · 2 graph requests", log)
        self.assertIn("request_budget", log)
        self.assertIn("Resume", log)
        code, log, result = self.run_cli("--graph-only")
        self.assertEqual(code, 0)
        self.assertEqual(result["requests"], 1)
        self.assertIn("1 reused · 1 refreshed · 0 pending", log)

    def test_throttled_heartbeat(self):
        self.api.follow = [{"login": f"u{i}", "type": "User"} for i in range(10)]
        # Simulate many small batches. No real waiting and no extra requests.
        with patch.object(incremental, "monotonic", side_effect=range(0, 1000, 10)):
            code, log, result = self.run_cli(
                "--graph-only", "--batch-size", "1", "--workers", "1"
            )
        self.assertEqual(code, 0)
        self.assertEqual(log.count("Account and following running"), 3)
        self.assertEqual(len(self.api.calls), 13)
        self.assertEqual(result["refresh_pending"], 0)

    def test_root_missing_on_first_bounded_scan(self):
        messages = []
        with self.assertRaises(ValueError):
            incremental.run(
                "root",
                self.root / "state",
                self.out,
                request=self.api,
                budget=1,
                progress=messages.append,
            )
        self.assertIn("No report yet (request_budget)", messages[-1])
        self.assertIn("Resume", messages[-1])
        self.assertFalse((self.out / "scan.json").exists())

    def test_partial_page_is_still_pending(self):
        self.api.entries["root"]["stars"]["pageInfo"].update(
            hasNextPage=True, endCursor="next"
        )
        code, log, result = self.run_cli("--budget", "10", "--graph-only")
        self.assertEqual(code, 3)
        self.assertIn("1 pending (1 partial)", log)
        self.assertIn("Incomplete graph (partial pages)", log)
        self.assertEqual(result["refresh_pending"], 1)

    def test_sources_and_quiet(self):
        raw = dict(rows=[], coverage={}, complete=True)
        hot = dict(rows=[], sources={}, complete=True, as_of=graph_scan.now())
        with patch.object(
            discover.peers, "collect", return_value=raw.copy()
        ), patch.object(
            discover.semantic, "collect", return_value=dict(raw, complete=False)
        ), patch.object(
            discover.trending, "collect", return_value=hot
        ):
            code, log, result = self.run_cli()
            self.assertEqual(code, 3)
            self.assertFalse(result["complete"])
            self.assertIn("hot_snapshot saved", log)
            self.assertIn("Discovery saved", log)
            self.assertIn("Incomplete sources · semantic", log)
            code, log, result = self.run_cli()
            self.assertIn("peers saved · cache", log)
            code, log, result = self.run_cli("--quiet")
            self.assertEqual(log, "")
            self.assertFalse(result["complete"])


if __name__ == "__main__":
    unittest.main()
