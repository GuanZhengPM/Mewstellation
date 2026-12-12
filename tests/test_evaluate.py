"""Deterministic smoke and leakage tests; no GitHub access."""

import contextlib
import csv
import io
import json
import math
from datetime import datetime, timezone
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "skills" / "mewstellation" / "scripts"))
import evaluate as ev

START = "2026-01-01T00:00:00Z"
END = "2026-01-08T00:00:00Z"
LATER = "2026-01-09T00:00:00Z"
FROZEN = datetime(2026, 1, 20, tzinfo=timezone.utc)


def row(i, **kw):
    return dict(id=str(i), name="dev/p" + str(i), theme="A" if i % 2 else "B", **kw)


class Evaluation(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.d = Path(self.temp.name)
        self.snap = self.d / "frozen.json"
        self.out = self.d / "audit"
        self.input = dict(
            root="demo",
            captured_at=START,
            known=[row(9)],
            seen=[row(1), row(9)],
            systems=dict(
                five=[row(1), row(1), row(2), row(3), row(9)],
                search=[row(2), row(4)],
                empty=[],
            ),
        )
        clock = patch.object(ev, "now", return_value=FROZEN)
        clock.start()
        self.addCleanup(clock.stop)

    def fixture(self, f, obj):
        dest = self.d / f
        dest.write_text(json.dumps(obj), encoding="utf8")
        return dest

    def call(self, *args):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(
            io.StringIO()
        ):
            return ev.cli([str(x) for x in args])

    def freeze(self, *extra):
        f = self.fixture("custom.json", self.input)
        self.call(
            "freeze", "--input", f, "--historical", "--out", self.snap, "--k", 2, *extra
        )
        return ev.load(self.snap)

    def stars(self, values, t=END):
        path = self.fixture("events.json", values)
        self.call(
            "score", self.snap, "--stars", path, "--observed-at", t, "--out", self.out
        )
        return ev.read(self.out / "metrics.json")

    def grade(self, values):
        path = self.fixture("ratings.json", values)
        self.call(
            "score",
            self.snap,
            "--feedback",
            path,
            "--rater",
            "model",
            "--out",
            self.out,
        )
        return ev.read(self.out / "metrics.json")

    def test_window_no_restar_no_self(self):
        snap = self.freeze()
        self.assertEqual(snap["systems"]["five"], ["1", "2", "3"])
        self.assertEqual(snap["empty_systems"], ["empty"])
        r = self.stars(
            [
                row(1, starred=START),
                row(2, starred=END),
                row(3, starred=LATER),
                row(5, starred=END),
                row(2, starred=END),
                row(9, starred=END),
                dict(id="90", name="demo/mine", starred=END),
            ],
            LATER,
        )
        self.assertEqual(r["labels"]["positives"], 2)
        self.assertEqual(r["metrics"]["five"]["recall_at_k"], 0.5)
        self.assertAlmostEqual(
            r["metrics"]["five"]["ndcg_at_k"],
            (1 / math.log2(3)) / (1 + 1 / math.log2(3)),
            6,
        )
        self.assertEqual(r["metrics"]["five"]["diversity_at_k"], 1)
        self.assertEqual(r["metrics"]["five"]["novelty_at_k"], 0.5)
        self.assertEqual(r["metrics"]["five"]["candidate_share"], 0.75)
        self.assertEqual(r["metrics"]["search"]["diversity_at_k"], 0)
        self.assertIn("Recall@2", (self.out / "evaluation.md").read_text())

    def test_unseen_positive_in_denominator(self):
        self.freeze()
        r = self.stars([row(3, starred=END), row(6, starred=END)])
        self.assertEqual(r["metrics"]["five"]["recall_at_k"], 0)
        self.assertEqual(r["metrics"]["five"]["candidate_recall"], 0.5)
        self.assertEqual(r["metrics"]["search"]["ndcg_at_k"], 0)

    def test_unknown_seen_does_not_invent_novelty(self):
        self.input.pop("seen")
        self.freeze()
        r = self.stars([])
        self.assertIsNone(r["metrics"]["five"]["novelty_at_k"])
        self.assertIsNone(r["metrics"]["five"]["recall_at_k"])
        self.assertIsNone(r["metrics"]["five"]["ndcg_at_k"])

    def test_partial_star_window(self):
        self.freeze()
        r = self.stars([row(1, starred="2026-01-02T00:00:00Z")], "2026-01-03T00:00:00Z")
        self.assertFalse(r["labels"]["ready"])
        self.assertIsNone(r["metrics"]["five"]["recall_at_k"])

    def test_wrong_root(self):
        self.freeze()
        with self.assertRaises(SystemExit):
            self.stars([row(1, actor="other", starred=END)])

    def test_timestamp_boundaries(self):
        self.freeze()
        self.assertEqual(
            self.stars([row(1, starred="2026-01-01T08:00:00+08:00")])["labels"][
                "positives"
            ],
            0,
        )
        for bad in ("2026-01-01T08:00:00", LATER):
            with self.assertRaises(SystemExit):
                self.stars([row(1, starred=bad)])
        with self.assertRaises(SystemExit):
            self.stars([], t="2027-01-01T00:00:00Z")

    def test_no_retroactive_inputs(self):
        self.input["systems"]["five"][0]["created"] = END
        with self.assertRaises(SystemExit):
            self.freeze()
        self.input["systems"]["five"] = [row(6, evidence={"owners": [{"at": LATER}]})]
        with self.assertRaises(SystemExit):
            self.freeze()
        self.input["systems"]["five"] = [row(6)]
        self.input["known"] = [row(10, starred_at=LATER)]
        with self.assertRaises(SystemExit):
            self.freeze()

    def test_feedback_partial_and_full(self):
        snap = self.freeze()
        values = [row(1, grade=1, at=END), row(2, grade=3, at=END)]
        r = self.grade(values)
        self.assertEqual(r["labels"]["missing"], 1)
        self.assertIsNone(r["metrics"]["five"]["ndcg_at_k"])
        r = self.grade(values + [row(4, grade=0, at=END)])
        self.assertEqual(r["labels"]["rater"], "model")
        self.assertAlmostEqual(
            r["metrics"]["five"]["ndcg_at_k"],
            (1 + 7 / math.log2(3)) / (7 + 1 / math.log2(3)),
            6,
        )
        self.assertEqual(r["metrics"]["five"]["recall_at_k"], 1)
        self.assertEqual(r["metrics"]["search"]["recall_at_k"], 0.5)
        self.assertIsNone(r["metrics"]["five"]["candidate_recall"])
        for bad in [
            row(4, grade=4, at=END),
            row(1, grade=1, at=END),
            row(3, grade=1, at=END),
            row(4, grade=1, at=START),
            row(4, grade=1, at=END, snapshot="false"),
        ]:
            with self.assertRaises(SystemExit):
                self.grade(values + [bad])

    def test_blind_export(self):
        self.freeze()
        f = self.d / "blind.csv"
        self.call("blind", self.snap, "--out", f)
        rows = list(ev.table(f))
        self.assertEqual(len(rows), 3)
        self.assertTrue(
            all(
                "rank" not in r and "source" not in r and r["grade"] == "" for r in rows
            )
        )
        with f.open("w", encoding="utf8") as stream:
            w = csv.DictWriter(stream, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(dict(r, grade="1", at=LATER) for r in rows)
        self.call(
            "score", self.snap, "--feedback", f, "--rater", "human", "--out", self.out
        )
        self.assertEqual(ev.read(self.out / "metrics.json")["labels"]["positives"], 3)

    def test_external(self):
        path = self.fixture(
            "agent.json", dict(root="DEMO", captured_at=START, rows=[row(1)])
        )
        snap = self.freeze("--baseline", "agent=" + str(path), "--only", "agent,five")
        self.assertEqual(set(snap["systems"]), {"agent", "five"})
        r = self.stars([row(1, starred=END), row(2, starred=END)])
        self.assertEqual(r["metrics"]["agent"]["actual_k"], 1)
        self.assertEqual(r["metrics"]["agent"]["fill_at_k"], 0.5)
        self.assertLess(r["metrics"]["agent"]["ndcg_at_k"], 1)

    def test_invalid_external(self):
        for stamp, user in [
            (END, "demo"),
            ("2025-12-20T00:00:00Z", "demo"),
            (START, "wrong"),
        ]:
            path = self.fixture(
                "agent.json", dict(root=user, captured_at=stamp, rows=[row(1)])
            )
            with self.assertRaises(SystemExit):
                self.freeze("--baseline", "agent=" + str(path))

    def test_hash_and_overwrite(self):
        snap = self.freeze()
        with self.assertRaises(SystemExit):
            self.freeze()
        snap["systems"]["five"].reverse()
        self.snap.write_text(json.dumps(snap))
        with self.assertRaises(ValueError):
            ev.load(self.snap)

    def test_id_rename_reuse(self):
        self.freeze()
        m = self.stars(
            [
                dict(name="new/renamed", id="1", starred=END),
                dict(name="dev/p2", id="777", starred=END),
            ]
        )
        self.assertEqual(m["metrics"]["five"]["hits"], 1)
        self.assertEqual(m["metrics"]["search"]["hits"], 0)

    def test_public_star_api_shape(self):
        self.freeze()
        data = [
            dict(starred_at=END, repo=dict(full_name="dev/p1", private=False, id=1)),
            dict(starred_at=END, repo=dict(full_name="dev/p2", private=True, id=2)),
        ]
        self.assertEqual(self.stars(data)["labels"]["positives"], 1)

    def test_stale_graph_cache(self):
        self.freeze()
        self.fixture(
            "scan.json", {"root": "demo", "stars_as_of": START, "finished": LATER}
        )
        path = self.d / "star_sources.csv"
        path.write_text(
            "actor,role,repo_id,repo,starred_utc\ndemo,root,1,dev/p1," + START
        )
        self.call(
            "score",
            self.snap,
            "--stars",
            path,
            "--observed-at",
            LATER,
            "--out",
            self.out,
        )
        self.assertFalse(ev.read(self.out / "metrics.json")["labels"]["ready"])

    def test_trending_interleave(self):
        self.assertEqual(ev.interleave([1, 2, 3], [4, 5]), [1, 4, 2, 5, 3])

    def put_csv(self, path, keys, rows):
        with (self.d / path).open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(keys)
            writer.writerows(rows)

    def fake_sources(self):
        snap = "2026-01-19T23:59:00Z"
        self.fixture(
            "scan.json", dict(id="scan1", root="demo", start=snap, finished=snap)
        )
        self.fixture(
            "discovery.json",
            dict(
                stats=dict(
                    root="demo",
                    baseline="scan1",
                    source_times=dict(network=snap),
                    selected=["2"],
                    complete=True,
                )
            ),
        )
        self.fixture(
            "hot_snapshot.json",
            dict(
                finished=snap,
                rows=[
                    row(1, source="trending_daily", rank=1),
                    row(2, source="trending_daily", rank=2),
                    row(3, source="trending_weekly", rank=1),
                    row(2, source="trending_weekly", rank=2),
                ],
            ),
        )
        first = row(
            1,
            eligible=True,
            ranks={"semantic": 2},
            evidence=dict(semantic=[dict(anchor_details=[dict(starred=True)])]),
        )
        second = row(2, eligible=True, ranks={"semantic": 1})
        self.fixture("dummy", [])
        (self.d / "evidence.jsonl").write_text(
            json.dumps(first) + "\n" + json.dumps(second) + "\n"
        )
        self.put_csv(
            "coverage.csv", ["role", "status", "login"], [["root", "ok", "DEMO"]]
        )
        self.put_csv(
            "star_sources.csv",
            ["role", "actor", "repo_id", "repo"],
            [["followed", "dev", "1", "dev/p1"]],
        )
        self.put_csv("ownership.csv", ["role", "actor", "repo_id", "repo"], [])
        return ("freeze", "--discovery", self.d, "--base", self.d, "--out", self.snap)

    def test_preserve_actual_and_trending_orders(self):
        args = self.fake_sources()
        self.call(*args)
        snap = ev.load(self.snap)
        self.assertEqual(snap["systems"]["five"], ["2", "1"])
        self.assertEqual(snap["systems"]["fusion"], ["1", "2"])
        self.assertEqual(snap["systems"]["semantic"], ["2", "1"])
        self.assertEqual(snap["systems"]["trending"], ["1", "3", "2"])
        self.assertFalse(snap["items"]["1"]["novel"])
        self.assertTrue(snap["items"]["2"]["novel"])

    def test_reject_wrong_login_and_baseline(self):
        args = self.fake_sources()
        with self.assertRaises(SystemExit):
            self.call(*args, "--user", "other")
        with self.assertRaises(SystemExit):
            self.call(*args, "--historical")
        self.fixture("scan.json", dict(id="other", root="demo"))
        with self.assertRaises(SystemExit):
            self.call(*args)

    def test_force_name_fallback(self):
        self.input.update(
            known=["dev/p9"], seen=[], systems={"archive": ["dev/p1", "dev/p2"]}
        )
        self.freeze()
        m = self.stars(
            [
                dict(repo="DEV/P2", repo_id="10", starred=END),
                dict(repo="dev/p9", repo_id="99", starred=END),
            ]
        )
        self.assertEqual(m["metrics"]["archive"]["hits"], 1)
        self.assertEqual(m["labels"]["positives"], 1)

    def test_selected_only(self):
        snap = self.freeze("--only", "search")
        self.assertEqual(list(snap["systems"]), ["search"])
        self.assertEqual(ev.top_pool(snap), {"2", "4"})

    def test_zero_grades_do_not_invent_recall(self):
        self.freeze()
        result = self.grade([row(i, at=END, grade=0) for i in (1, 2, 4)])
        self.assertIsNone(result["metrics"]["search"]["ndcg_at_k"])
        self.assertEqual(result["labels"]["positives"], 0)

    def test_collect_later_stars(self):
        self.freeze()
        folder = self.d / "future"
        seen = "2026-01-03T00:00:00Z"
        a = self.fixture("early.json", [row(1, starred=seen)])
        empty = self.fixture("empty.json", [])
        self.call(
            "observe", self.snap, "--stars", a, "--observed-at", seen, "--out", folder
        )
        with self.assertRaises(SystemExit):
            self.call(
                "observe",
                self.snap,
                "--stars",
                a,
                "--observed-at",
                seen,
                "--out",
                folder,
            )
        self.call(
            "score",
            self.snap,
            "--stars",
            folder,
            "--observed-at",
            END,
            "--out",
            self.out,
        )
        self.assertFalse(ev.read(self.out / "metrics.json")["labels"]["ready"])
        self.call(
            "observe",
            self.snap,
            "--stars",
            empty,
            "--observed-at",
            END,
            "--out",
            folder,
        )
        self.call(
            "score",
            self.snap,
            "--stars",
            folder,
            "--observed-at",
            END,
            "--out",
            self.out,
        )
        self.assertEqual(
            ev.read(self.out / "metrics.json")["metrics"]["five"]["hits"], 1
        )
        assert len(list(folder.glob("*.json"))) == 2
        file = sorted(folder.glob("*.json"))[0]
        data = ev.read(file)
        data["rows"] = []
        file.write_text(json.dumps(data))
        with self.assertRaises(SystemExit):
            self.call(
                "score",
                self.snap,
                "--stars",
                folder,
                "--observed-at",
                END,
                "--out",
                self.out,
            )


if __name__ == "__main__":
    unittest.main()
