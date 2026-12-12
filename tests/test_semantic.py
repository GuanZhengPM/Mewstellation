"""Offline tests for the candidate semantic search module."""

import csv
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "skills" / "mewstellation" / "scripts"))
import semantic


def project(i, name, text, owned=False, starred=True, **extra):
    return dict(
        id=str(i),
        name=name,
        description=text,
        mine_owned=owned,
        mine_starred=starred,
        archived=extra.get("archived", False),
        fork=extra.get("fork", False),
    )


def hit(i, name, text="", stars=300, **extra):
    d = dict(
        id=str(i),
        name=name,
        description=text,
        language="Python",
        created="2026-09-01T00:00:00Z",
        stars=stars,
        fork=False,
        archived=False,
        license="MIT",
        source_url="https://api.github.com/search/repositories?q=public",
        rank=1,
    )
    d.update(extra)
    return d


class Semantic(unittest.TestCase):
    def setUp(self):
        # Preserve the skill and its snapshots. Fixtures live under this test folder.
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.folder = Path(scratch.name)
        self.seed = [
            project(1, "alex/aurora", "语音识别与说话人分离", owned=True),
            project(
                2,
                "library/explore",
                "Semantic search and retrieval augmented generation",
            ),
            project(
                3, "workshop/mango", "AI coding agents with multi-agent orchestration"
            ),
            project(4, "other/hidden", "model inference", starred=False),
            project(5, "old/notes", "markdown", archived=True),
        ]
        self.fixture(self.seed)

    def fixture(self, rows):
        with (self.folder / "projects.csv").open(
            "w", encoding="utf-8-sig", newline=""
        ) as fp:
            writer = csv.DictWriter(fp, list(self.seed[0]))
            writer.writeheader()
            writer.writerows(rows)

    @patch.object(semantic, "search_public")
    def test_directions_and_scope(self, search):
        search.return_value = []
        out = semantic.collect(self.folder, max_queries=3)
        self.assertTrue(out["complete"])
        self.assertEqual(search.call_count, 3)
        self.assertEqual(out["coverage"]["seed_count"], 3)
        self.assertEqual(
            {x["family"] for x in out["coverage"]["queries"]},
            {"语音", "检索", "智能体"},
        )
        self.assertNotIn(
            "llm inference", [x["query"] for x in out["coverage"]["queries"]]
        )

    @patch.object(semantic, "search_public")
    def test_bilingual_relevance(self, search):
        search.return_value = [
            hit(61, "abc/high", "An unrelated project", 99000),
            hit(
                62,
                "def/quiet",
                "Automatic speech recognition and speaker diarization",
                8,
            ),
        ]
        out = semantic.collect(
            self.folder, queries=["speech recognition"], max_queries=1
        )
        best = out["rows"][0]
        self.assertEqual(best["name"], "def/quiet")
        self.assertGreater(best["score"], out["rows"][1]["score"])
        ref = best["evidence"][0]
        self.assertEqual(ref["source_rank"], 1)
        self.assertEqual(ref["anchors"], ["alex/aurora"])
        self.assertEqual(
            ref["anchor_details"][0]["url"], "https://github.com/alex/aurora"
        )
        self.assertIn("语音识别", ref["anchor_details"][0]["concepts"])
        json.dumps(out, allow_nan=False)

    @patch.object(semantic, "search_public")
    def test_no_personal_or_unusable_results(self, search):
        search.return_value = [
            hit(1, "different/new"),
            hit(8, "LIBRARY/Explore"),
            hit(10, "Alex/code"),
            hit(11, "tool/archived", archived=True),
            hit(12, "tool/forked", fork=True),
            hit(13, "sample/name", private=True),
            hit(14, "sample/two", visibility="internal"),
        ]
        out = semantic.collect(self.folder, max_queries=1)
        self.assertEqual(out["rows"], [])
        self.assertEqual(out["coverage"]["skipped"]["personal"], 3)

    @patch.object(semantic, "search_public")
    def test_explicit_and_shared_hits(self, search):
        search.return_value = [
            hit(91, "up/voice", "语音识别"),
            hit(91, "up/voice", "语音识别"),
        ]
        out = semantic.collect(
            self.folder,
            ["ASR model", "asr model", "语音识别"],
            max_queries=2,
            per_query=17,
        )
        self.assertEqual(
            [c.args[0] for c in search.call_args_list], ["ASR model", "语音识别"]
        )
        self.assertEqual(search.call_args.kwargs["limit"], 17)
        self.assertEqual(len(out["rows"]), 1)
        self.assertEqual(len(out["rows"][0]["evidence"]), 2)

    @patch.object(semantic, "search_public")
    def test_quota_stops_and_partial_preserved(self, search):
        search.side_effect = [
            [hit(91, "up/one")],
            RuntimeError("GitHub REST search quota exhausted"),
        ]
        out = semantic.collect(self.folder, max_queries=3)
        self.assertEqual(search.call_count, 2)
        self.assertFalse(out["complete"])
        self.assertEqual(out["coverage"]["failed"], 2)
        self.assertEqual(len(out["rows"]), 1)

    @patch.object(semantic, "search_public")
    def test_empty_and_explicit_without_anchor(self, search):
        self.fixture([])
        out = semantic.collect(self.folder)
        self.assertFalse(out["complete"])
        search.assert_not_called()
        search.return_value = [hit(8, "a/b", "geospatial data")]
        out = semantic.collect(self.folder, queries=["GIS"], max_queries=1)
        self.assertTrue(out["complete"])
        self.assertEqual(out["rows"][0]["evidence"][0]["anchors"], [])

    @patch.object(semantic, "search_public")
    def test_out_of_vocabulary(self, search):
        self.fixture(
            [
                project(7, "desk/board", "Aquaculture hatchery"),
                project(8, "fish/learn", "aquaculture farming handbook"),
            ]
        )
        search.return_value = []
        out = semantic.collect(self.folder, max_queries=1)
        self.assertEqual(out["coverage"]["queries"][0]["query"], "aquaculture")

    @patch.object(semantic, "search_public")
    def test_untrusted_seed_text_does_not_become_qualifiers(self, search):
        self.fixture(
            [
                project(
                    92,
                    "user/sample",
                    "Speech recognition. is:private fork:true OR repo:private/name",
                )
            ]
        )
        search.return_value = []
        semantic.collect(self.folder, max_queries=1)
        self.assertEqual(search.call_args.args[0], "speech recognition")
        with self.assertRaises(ValueError):
            semantic.collect(self.folder, queries=["one\ntwo"])
        with self.assertRaises(ValueError):
            semantic.collect(self.folder, per_query=0)


if __name__ == "__main__":
    unittest.main()
