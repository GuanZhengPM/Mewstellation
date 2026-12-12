"""Synthetic temporal and identity checks for the exploratory replay."""

import csv
import json
import math
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "skills" / "mewstellation" / "scripts"))
import backtest as bt
from evaluate import utc

SHA = "c" * 40
CUTOFF = "2026-01-31T03:00:00Z"
BEFORE = "2026-01-01T03:00:00Z"
END = "2026-03-02T03:00:00Z"


def day(stamp, items):
    return dict(
        date=stamp,
        items=items,
        url=f"https://github.com/org/board/blob/{SHA}/archive/repository/2026/{stamp}/(null).json",
    )


def source():
    return dict(
        cutoff=CUTOFF,
        sha=SHA,
        committed_at="2026-01-31T01:00:00Z",
        archives=[
            day("2026-01-30", ["ABC/Two", "xyz/One"]),
            day("2026-01-31", ["abc/TWO", "abc/Three"]),
            day("2026-01-23", ["miss/old"]),
        ],
    )


def graph():
    return dict(
        root="demo",
        people={"alpha": "Alpha", "beta": "Beta", "gamma": "Gamma"},
        mine=[(utc(BEFORE), "1", "src/shared"), (utc(END), "2", "abc/TWO")],
        own=[(utc(BEFORE), "3", "demo/work")],
        others=[
            (utc(BEFORE), "1", "src/shared", "alpha"),
            (utc(CUTOFF), "2", "abc/TWO", "alpha"),
            (utc(CUTOFF), "2", "abc/TWO", "alpha"),
            (utc(CUTOFF), "2", "abc/TWO", "beta"),
            (utc(CUTOFF), "3", "demo/work", "beta"),
            (utc(BEFORE), "4", "src/early", "gamma"),
            (utc("2026-01-31T02:00:00Z"), "5", "src/later", "beta"),
            (utc(END), "7", "src/late", "alpha"),
        ],
    )


class Ranking(unittest.TestCase):
    def test_archive_date_order_and_dedupe(self):
        self.assertEqual(
            [r["name"] for r in bt.archive(source())],
            ["abc/TWO", "abc/Three", "xyz/One"],
        )

    def test_no_future_board(self):
        for data in [
            dict(source(), committed_at=END),
            dict(source(), archives=[day("2026-02-01", ["a/b"])]),
            dict(
                source(), archives=[dict(day("2026-01-30", ["a/b"]), language="Python")]
            ),
            dict(source(), sha="b" * 40),
        ]:
            with self.assertRaises(ValueError):
                bt.archive(data)

    def test_independent_votes_and_boundaries(self):
        data = bt.reconstruct(graph(), source())
        self.assertEqual([r["id"] for r in data["systems"]["following"]], ["2", "5"])
        self.assertEqual(data["systems"]["following"][0]["support"], 2)
        # The future personal Star for project 2 must not make beta a peer.
        peers = data["systems"]["similar"]
        self.assertEqual(len(peers), 1)
        self.assertEqual(peers[0]["support"], 1)
        self.assertEqual(peers[0]["evidence"][0]["actor"], "Alpha")
        self.assertAlmostEqual(peers[0]["weight"], 1 / math.sqrt(2))
        self.assertEqual({r["id"] for r in data["known"]}, {"1", "3"})

    def test_no_outcome_leakage(self):
        a, b = graph(), graph()
        b["mine"].append((utc(END), "5", "src/later"))
        b["own"].append((utc(END), "11", "demo/new"))
        b["others"].append((utc(END), "9", "src/future", "alpha"))
        self.assertEqual(bt.reconstruct(a, source()), bt.reconstruct(b, source()))

    def test_prolific_actor_discount(self):
        a, b = graph(), graph()
        b["others"].extend(
            (utc(CUTOFF), str(i), "dev/p" + str(i), "alpha") for i in range(30, 60)
        )
        first = bt.reconstruct(a, source())["systems"]["similar"][0]["weight"]
        extra = bt.reconstruct(b, source())["systems"]["similar"][0]["weight"]
        self.assertLess(extra, first)

    def test_tie_break_by_latest(self):
        g = graph()
        g["others"].append((utc("2026-01-31T02:30:00Z"), "6", "src/recent", "gamma"))
        self.assertEqual(
            [x["id"] for x in bt.reconstruct(g, source())["systems"]["following"]],
            ["2", "6", "5"],
        )


class OfflineRun(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.history = self.base / "history"
        self.history.mkdir()
        (self.history / "board.json").write_text(json.dumps(source()))
        (self.base / "scan.json").write_text(
            json.dumps(dict(root="demo", stars_as_of=END))
        )
        self.write(
            "coverage",
            ["login", "kind", "status", "role"],
            [["Demo", "User", "ok", "root"], ["Alpha", "User", "ok", "followed"]],
        )
        self.write(
            "ownership",
            ["actor", "role", "repo_id", "repo", "created_utc"],
            [["demo", "root", "3", "demo/work", BEFORE]],
        )
        self.write(
            "star_sources",
            ["actor", "role", "repo_id", "repo", "starred_utc"],
            [
                ["demo", "root", "1", "src/shared", BEFORE],
                ["demo", "root", "2", "abc/two", END],
                ["demo", "root", "100", "XYz/One", END],
                ["Alpha", "followed", "1", "src/shared", BEFORE],
                ["Alpha", "followed", "2", "abc/two", CUTOFF],
                ["Alpha", "followed", "5", "Alpha/self", CUTOFF],
                ["Other", "owner", "9", "foo/bar", CUTOFF],
            ],
        )
        self.out = self.base / "out"

    def write(self, name, headers, rows):
        with (self.base / (name + ".csv")).open(
            "w", encoding="utf-8-sig", newline=""
        ) as fp:
            w = csv.writer(fp)
            w.writerow(headers)
            w.writerows(rows)

    def test_full_round_trip(self):
        report = bt.run(self.base, self.history, self.out, END)
        self.assertEqual(report["aggregate"]["archive"]["total_hits"], 2)
        self.assertEqual(report["aggregate"]["following"]["total_hits"], 1)
        self.assertEqual(report["folds"][0]["metrics"]["following"]["actual_k"], 1)
        self.assertEqual(report["folds"][0]["metrics"]["archive"]["recall_at_k"], 1)
        self.assertIsNone(report["folds"][0]["metrics"]["archive"]["diversity_at_k"])
        self.assertEqual(
            report["folds"][0]["metrics"]["archive"]["novelty_at_k"], 0.666667
        )
        self.assertTrue((self.out / "2026-01-31" / "top.json").is_file())
        with self.assertRaises(ValueError):
            bt.run(self.base, self.history, self.out, END)

    def test_stale_coverage_or_incomplete_horizon(self):
        with self.assertRaises(ValueError):
            bt.run(self.base, self.history, self.out, "2026-03-03T03:00:00Z")
        with self.assertRaises(ValueError):
            bt.run(self.base, self.history, self.out, CUTOFF)

    def test_repeated_cutoff_rejected(self):
        (self.history / "other.json").write_text(json.dumps(source()))
        with self.assertRaises(ValueError):
            bt.run(self.base, self.history, self.out, END)


if __name__ == "__main__":
    unittest.main()
