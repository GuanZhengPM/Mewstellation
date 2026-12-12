"""Cross-module checks. No traffic, no real feedback."""

import sys, json, tempfile, unittest
from pathlib import Path
from types import SimpleNamespace as NS
from datetime import datetime, timezone
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "skills" / "mewstellation" / "scripts"
sys.path.insert(0, str(SCRIPT))
import discover, graph_scan, evaluate as ev, shortlist, feedback, check


class Workflow(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.meta = dict(
            root="user", complete=True, id="day1", daily=dict(network_fingerprint="h")
        )
        self.args = NS(
            daily=True,
            authorized_stargazers=False,
            query=None,
            max_queries=5,
            per_query=1,
            ttl=800,
            source_ttl=800,
            force_refresh=False,
        )
        self.raw = dict(
            root="user", run="day1", as_of=graph_scan.now(), complete=True, rows=[]
        )

    def cache(self):
        return discover.SourceCache(self.dir, self.meta, self.args)

    def test_reuse_no_timestamp_change(self):
        self.cache().fetch("semantic", lambda: self.raw)
        self.meta["id"] = "day2"
        cache = self.cache()
        result = cache.fetch("semantic", lambda: self.fail())
        self.assertEqual(
            (result["run"], result["as_of"], result["reused_from"]),
            ("day2", self.raw["as_of"], "day1"),
        )

    def test_key_and_ttl(self):
        for change in (
            "params",
            "graph",
            "forced",
            "expired",
            "old",
            "bad_json",
            "incomplete",
            "future",
        ):
            with self.subTest(change):
                self.args.query = None
                self.args.force_refresh = False
                self.args.ttl = 800
                self.meta["daily"]["network_fingerprint"] = "h"
                before = dict(self.raw)
                if change == "old":
                    before.update(as_of="2019-01-01T00:00:00Z")
                if change == "future":
                    before.update(as_of="2099-01-01T00:00:00Z")
                if change == "incomplete":
                    self.meta["daily"]["network_fingerprint"] = "new"
                    before.update(complete=False)
                self.cache().fetch("semantic", lambda: before)
                if change == "params":
                    self.args.query = ["different"]
                if change == "graph":
                    self.meta["daily"]["network_fingerprint"] = "changed"
                if change == "forced":
                    self.args.force_refresh = True
                if change == "expired":
                    self.args.ttl = 0
                if change == "bad_json":
                    (self.cache().root / "semantic.json").write_text("?")
                self.assertTrue(
                    self.cache()
                    .fetch("semantic", lambda: dict(complete=False, called=True))
                    .get("called")
                )
                (self.cache().root / "semantic.json").unlink(missing_ok=True)

    def prepare(self):
        self.p = dict(
            id="21",
            name="m/x",
            eligible=True,
            owner="m",
            url="https://github.com/m/x",
            owner_url="https://github.com/m",
            stars=1,
            routes=["social"],
            evidence=dict(
                social=[
                    dict(actor="friend", action="starred", at="2025-01-01T00:00:00Z")
                ]
            ),
        )
        self.stats = dict(
            root="user",
            unique=2,
            complete=True,
            baseline="day1",
            generated_at="2025-05-01T00:00:00Z",
        )
        graph_scan.write(self.dir / "discovery.json", dict(picks=[], stats=self.stats))
        (self.dir / "evidence.jsonl").write_text(
            "\n".join(
                json.dumps(r) for r in [self.p, dict(self.p, id="22", name="m/y", eligible=False)]
            )
        )
        self.input = self.dir / "choice.json"
        self.output = self.dir / "output.json"

    def test_rejected_choices(self):
        self.prepare()
        entry = dict(id="21", name="m/x", reason="test")
        for choices in (
            [dict(entry, id="22")],
            [dict(entry, name="m/y")],
            [dict(entry, reason="")],
            [entry, entry],
            [dict(entry, id="999")],
        ):
            graph_scan.write(self.input, choices)
            with self.assertRaises(ValueError):
                shortlist.curate(self.dir, self.input, self.output)

    def test_shortlist_and_feedback(self):
        self.prepare()
        graph_scan.write(self.input, [dict(id="21", name="m/x", reason="worth testing")])
        result = shortlist.curate(self.dir, self.input, self.output)
        self.assertEqual(result["rows"][0]["name"], "m/x")
        self.assertTrue(self.output.with_suffix(".md").exists())
        rows = [dict(repo="m/x", action="skip")]
        self.assertEqual(
            feedback.record(self.dir, rows, state=self.dir, shortlist=self.output)[
                "applied"
            ],
            1,
        )
        result["rows"][0]["id"] = "22"
        graph_scan.write(self.output, result)
        with self.assertRaises(ValueError):
            feedback.record(self.dir, rows, state=self.dir, shortlist=self.output)

    def snapshot(self):
        f = self.dir / "input.json"
        graph_scan.write(
            f,
            dict(
                root="user",
                captured_at="2025-01-01T00:00:00Z",
                known=[],
                systems=dict(algorithm=["m/x"]),
            ),
        )
        path = self.dir / "frozen.json"
        ev.freeze(
            NS(
                input=f,
                historical=True,
                user="user",
                max_age_hours=24,
                days=30,
                k=1,
                out=path,
                baseline=[],
                only=None,
            )
        )
        return path

    def test_single_account_observation(self):
        path = self.snapshot()
        sample = [
            (
                "user",
                dict(
                    kind="User",
                    stars=[
                        dict(
                            id="123",
                            name="m/x",
                            starred="2025-01-15T00:00:00Z",
                            description="unused",
                        )
                    ],
                ),
            )
        ]
        dest = self.dir / "obs"
        with patch.object(check.collector, "scan", return_value=sample):
            with patch.object(
                ev, "now", return_value=datetime(2025, 1, 16, tzinfo=timezone.utc)
            ):
                first = check.check(path, dest, "user")
            self.assertIsNone(first["metrics"]["algorithm"]["hits"])
        with patch.object(
            check.collector,
            "scan",
            return_value=[("user", dict(kind="User", stars=[]))],
        ):
            result = check.check(path, dest, "user")
        self.assertEqual(result["metrics"]["algorithm"]["hits"], 1)
        self.assertNotIn(
            "unused",
            "".join(p.read_text() for p in (dest / "observations").glob("*.json")),
        )

    def test_error_no_outcome(self):
        path = self.snapshot()
        dest = self.dir / "obs"
        with patch.object(
            check.collector, "scan", return_value=[("user", dict(error="failed"))]
        ):
            with self.assertRaises(ValueError):
                check.check(path, dest, "user")
        self.assertFalse(dest.exists())

    def test_incomplete_snapshot_blocked(self):
        graph_scan.write(
            self.dir / "scan.json", dict(root="user", root_stars_complete=False)
        )
        (self.dir / "star_sources.csv").touch()
        with self.assertRaises(ValueError):
            ev.observation_end(self.dir, "user", ev.now())


if __name__ == "__main__":
    unittest.main()
