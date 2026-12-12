"""Independent offline tests. All writes stay under a temporary fixture directory."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
import csv
import json
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent
SCRIPT = ROOT.parent / "skills" / "mewstellation" / "scripts"
sys.path.insert(0, str(SCRIPT))
import feedback as f

NOW = datetime(2026, 8, 1, 1, tzinfo=timezone.utc)


def dt(days=0):
    return f._iso(NOW + timedelta(days=days))


def item(id, name, score, lang="Python", theme="科学"):
    return dict(
        id=str(id), name=name, score=score, theme=theme, language=lang, eligible=True
    )


def label(repo, action, reason=""):
    return dict(repo=repo, action=action, reason=reason)


class Feedback(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.state = self.path / "state"
        self.report = self.path / "report"
        self.report.mkdir()
        self.next = self.path / "new"
        self.next.mkdir()
        self.rows = [
            item(1, "A/tool", 1),
            item(2, "B/demo", 0.98),
            item(3, "C/book", 0.94),
            item(4, "A/demo", 0.93),
            item(5, "X/guides", 0.90, "Rust", "其他"),
        ]
        self.stats = dict(
            root="Alice",
            baseline="a",
            generated_at=dt(-4),
            source_times={"network": dt(-6)},
        )
        self.write_report()
        self.make_next()
        self.clock = patch.object(f, "_now", return_value=NOW).start()
        self.addCleanup(patch.stopall)

    def write_report(self):
        data = dict(stats=self.stats, picks=self.rows[:3])
        (self.report / "discovery.json").write_text(json.dumps(data))
        (self.report / "evidence.jsonl").write_text(
            "\n".join(json.dumps(row) for row in self.rows)
        )

    def make_next(self):
        meta = dict(id="b", root="alice", finished=dt(-1), complete=True)
        (self.next / "scan.json").write_text(json.dumps(meta))
        with (self.next / "star_sources.csv").open("w", newline="") as s:
            w = csv.writer(s)
            w.writerow("repo_id role actor self_star starred_utc".split())
            for rid, role, who, x in [
                (1, "root", "Alice", -4),
                (2, "root", "Alice", -2),
                (3, "followed", "Bob", -2),
                (4, "root", "Alice", -2),
                (3, "root", "Alice", 1),
            ]:
                w.writerow([rid, role, who, "False", dt(x)])

    def record(self, *items):
        return f.record(self.report, items, state=self.state)

    def rank(self, days=1, root="alice", rows=None):
        return f.rerank(rows or self.rows, root, self.state, dt(days))[0]

    def sync(self):
        return f.record(
            self.report, state=self.state, sync_stars=self.next, authorize_stars=True
        )

    def test_prior_and_accounts(self):
        self.assertEqual(self.rank(), self.rows)
        self.assertFalse(self.state.exists())
        self.record(label("A/tool", "star", "private-note-101"))
        self.assertEqual(self.rank(0), self.rows)
        self.assertEqual(self.rank(-1), self.rows)
        self.assertEqual(self.rank(root="Bob"), self.rows)
        result = self.rank(root="ALICE")
        self.assertEqual(result[-1]["id"], "1")
        self.assertFalse(result[-1]["eligible"])
        self.assertTrue(self.rows[0]["eligible"])
        self.assertNotIn("private-note-101", json.dumps(result))
        self.assertEqual(
            f.history("alice", self.state, dt(1))[0]["reason"], "private-note-101"
        )
        self.assertEqual(
            (self.state / "alice/feedback.sqlite3").stat().st_mode & 0o777, 0o600
        )

    def test_corrections(self):
        self.record(label("https://github.com/b/DEMO", "感兴趣"))
        self.assertEqual(self.rank()[0]["id"], "2")
        self.assertEqual(self.record(label("2", "interested"))["applied"], 0)
        self.record(label("2", "dislike"))
        self.assertFalse(self.rank()[-1]["eligible"])
        self.record(label("B/demo", "undo"))
        self.assertEqual(self.rank()[0]["id"], "2")
        self.record(label("2", "undo"))
        self.assertEqual(self.rank(), self.rows)

    def test_skip(self):
        self.record(label("1", "skip"))
        self.assertFalse(self.rank(6)[-1]["eligible"])
        self.assertEqual(self.rank(7), self.rows)

    def test_correlated_owner_and_decay(self):
        self.record(label("1", "star"), label("4", "star"))
        self.assertNotIn("feedback", self.rank()[0])
        self.record(label("2", "star"))
        first = self.rank()[0]
        self.assertEqual(first["id"], "3")
        self.assertTrue(1 < first["score"] / 0.94 <= 1.12)
        self.assertLess(self.rank(90)[0]["score"], first["score"])
        self.assertEqual(self.rank()[1]["name"], "X/guides")
        self.assertTrue(self.rank()[1]["eligible"])

    def test_negative(self):
        self.record(label("1", "dislike"), label("2", "dislike"))
        by_id = {x["id"]: x for x in self.rank()}
        self.assertLess(by_id["3"]["score"], 0.94)
        self.assertTrue(by_id["3"]["eligible"])
        self.assertNotIn("feedback", by_id["5"])

    def test_exact_id(self):
        self.record(label("1", "dislike"))
        ranked = self.rank(rows=[item("2", "A/tool", 1), item("1", "A/new", 1)])
        self.assertTrue(ranked[0]["eligible"])
        self.assertFalse(ranked[1]["eligible"])

    def test_batch_atomic(self):
        with self.assertRaises(ValueError):
            self.record(label("2", "skip"), label("3", "undo"))
        self.assertEqual(self.rank(), self.rows)
        with self.assertRaises(ValueError):
            self.record(label("1", "star"), label("unknown/repo", "dislike"))
        self.assertEqual(self.rank(), self.rows)

    def test_implicit_import(self):
        with self.assertRaises(ValueError):
            f.record(self.report, state=self.state, sync_stars=self.next)
        r = self.sync()
        self.assertEqual(r["applied"], 1)
        self.assertEqual(r["events"][0]["repo"], "B/demo")
        self.assertEqual(self.rank(0), self.rows)
        self.assertFalse(self.rank()[-1]["eligible"])
        self.assertEqual(self.sync()["applied"], 0)
        self.record(label("2", "undo"))
        self.assertEqual(self.sync()["applied"], 0)
        self.assertEqual(self.rank(), self.rows)

    def test_manual_has_priority(self):
        self.record(label("2", "dislike"))
        self.assertEqual(self.sync()["applied"], 0)

    def test_reject_wrong_identity_and_snapshot(self):
        for change in [
            dict(root="Bob"),
            dict(stars_as_of=dt(-5)),
            dict(id="a"),
            dict(complete=False),
        ]:
            meta = dict(id="b", root="alice", complete=True, finished=dt(-1))
            meta.update(change)
            (self.next / "scan.json").write_text(json.dumps(meta))
            with self.assertRaises(ValueError):
                self.sync()

    def test_missing_exposure(self):
        del self.stats["generated_at"]
        self.write_report()
        with self.assertRaises(ValueError):
            self.sync()
        r = f.record(
            self.report,
            state=self.state,
            sync_stars=self.next,
            authorize_stars=True,
            exposed_at=dt(-3),
        )
        self.assertEqual(r["applied"], 1)

    def test_cli(self):
        args = [
            sys.executable,
            "-B",
            str(SCRIPT / "feedback.py"),
            "--report",
            str(self.report),
            "--state",
            str(self.state),
        ]

        def invoke(*more):
            p = subprocess.run(
                args + list(more), capture_output=True, text=True, check=True
            )
            return json.loads(p.stdout)

        self.assertEqual(invoke("--repo", "A/tool", "--action", "star")["applied"], 1)
        path = self.path / "labels.jsonl"
        path.write_text(
            json.dumps(label("B/demo", "dislike"))
            + "\n"
            + json.dumps(label("C/book", "感兴趣"))
        )
        self.assertEqual(invoke("--batch", str(path))["applied"], 2)
        path = self.path / "labels.csv"
        path.write_text("repo,action,reason\nC/book,撤销,标注有误\n")
        self.assertEqual(invoke("--batch", str(path))["applied"], 1)
        self.assertEqual(len(invoke("--history")), 4)


if __name__ == "__main__":
    unittest.main()
