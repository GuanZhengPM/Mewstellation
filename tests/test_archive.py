"""No live requests or filesystem mutations; check the collector against backtest.archive."""

import contextlib
import io
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "skills" / "mewstellation" / "scripts"))
import archive_trending as at
import backtest

SHA = "b" * 40
CUTOFF = "2025-05-31T03:51:00Z"
FIXTURE = Path("/nonexistent-test-dir-archive-fixture")


def mock_request(path, raw=False):
    if path == "":
        return dict(full_name=at.REPO, visibility="public", private=False)
    if path.startswith("/commits?"):
        stamp = parse_qs(path.split("?")[1])["until"][0]
        return [dict(sha=SHA, commit=dict(committer=dict(date=stamp)))]
    assert raw and path.endswith("/(null).json?ref=" + SHA)
    day = path.split("/")[-2]
    return dict(language=None, date=day, list=[f"owner/{day}-{i}" for i in range(10)])


class TestArchive(unittest.TestCase):
    def setUp(self):
        self.saver = patch.object(at, "save")
        self.write = self.saver.start()
        self.addCleanup(self.saver.stop)
        self.transport = patch.object(at, "request", side_effect=mock_request)
        self.req = self.transport.start()
        self.addCleanup(self.transport.stop)

    def test_three_windows(self):
        result = at.collect("2025-05-31T11:51:00+08:00", 30, 3, FIXTURE)
        self.assertTrue(result["complete"])
        self.assertEqual(result["usable_windows"], 3)
        names = [row.args[0].name for row in self.write.call_args_list]
        self.assertEqual(
            names,
            ["2025-03-02.json", "2025-04-01.json", "2025-05-01.json", "status.json"],
        )
        self.assertEqual(self.write.call_args.args[0].parent.name, "_audit")
        for call in self.write.call_args_list[:3]:
            data = call.args[1]
            self.assertEqual(len(data["archives"]), 4)
            self.assertEqual(len(backtest.archive(data)), 40)
            self.assertEqual(data["cutoff"], data["committed_at"])
        self.assertEqual(self.req.call_count, 16)

    def test_invalid_before_network(self):
        for args in [
            ("2025-02-02T00:00:00", 30, 3),
            ("2999-02-02T00:00:00Z", 30, 3),
            (CUTOFF, 0, 3),
            (CUTOFF, 10, 0),
        ]:
            with self.assertRaises(ValueError):
                at.collect(*args, FIXTURE)
        with self.assertRaises(ValueError):
            at.collect(CUTOFF, 30, 3, HERE)
        self.req.assert_not_called()
        self.write.assert_not_called()

    def test_block_private_source(self):
        self.req.side_effect = None
        self.req.return_value = dict(
            full_name=at.REPO, visibility="private", private=True
        )
        result = at.collect(CUTOFF, 30, 3, FIXTURE)
        self.assertFalse(result["complete"])
        self.assertEqual(self.req.call_count, 1)
        self.assertEqual(result["usable_windows"], 0)

    def test_no_replacement_on_missing(self):
        def first_missing(path, raw=False):
            if raw and "/2025-05-01/" in path:
                raise at.Unavailable("missing")
            return mock_request(path, raw)

        self.req.side_effect = first_missing
        result = at.collect(CUTOFF, 30, 1, FIXTURE)
        entry = result["results"][0]
        self.assertEqual(entry["status"], "partial")
        self.assertEqual(entry["errors"][0]["reason"], "missing")
        self.assertEqual(
            self.write.call_args_list[0].args[1]["archives"][0]["date"], "2025-04-30"
        )
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(
                at.main(
                    ["--observed-at", CUTOFF, "--windows", "1", "--out", str(FIXTURE)]
                ),
                3,
            )

    def test_window_cap_and_no_future(self):
        def missing(path, raw=False):
            if raw:
                raise at.Unavailable("missing")
            return mock_request(path, raw)

        self.req.side_effect = missing
        result = at.collect(CUTOFF, 30, 1, FIXTURE)
        self.assertEqual(result["usable_windows"], 0)
        self.assertEqual(len(result["results"][0]["errors"]), 7)
        self.assertEqual(self.req.call_count, 9)
        self.assertEqual(self.write.call_count, 1)
        self.assertNotIn("/2025-04-24/", repr(self.req.call_args_list))

    def test_capped_valid_short_lists(self):
        def few(path, raw=False):
            obj = mock_request(path, raw)
            if raw:
                obj["list"] = ["Org/One", "org/one"]
            return obj

        self.req.side_effect = few
        r = at.window(at.parse(CUTOFF))
        self.assertEqual(len(r["archives"]), 7)
        self.assertEqual(r["coverage"]["unique"], 1)
        self.assertFalse(r["coverage"]["target_reached"])

    def test_bad_date_or_language(self):
        self.req.side_effect = None
        for day, lang, items in [
            ("2025-06-01", None, ["foo/bar"]),
            ("2025-05-31", "Python", ["foo/bar"]),
            ("2025-05-31", None, ["foo/.."]),
            ("2025-05-31", None, []),
        ]:
            self.req.return_value = dict(date=day, language=lang, list=items)
            with self.assertRaises(at.Unavailable):
                at.daily("2025-05-31", SHA)

    def test_reject_future_commit(self):
        self.req.side_effect = None
        for obj in (
            [],
            [dict(sha=SHA, commit=dict(committer=dict(date="2025-06-01T00:00:00Z")))],
            [dict(sha="short", commit=dict(committer=dict(date=CUTOFF)))],
        ):
            self.req.return_value = obj
            with self.assertRaises(at.Unavailable):
                at.window(at.parse(CUTOFF))

    def test_quota_stops_remaining_windows(self):
        self.req.side_effect = [
            mock_request(""),
            at.Unavailable("rate_limit", stop=True),
        ]
        r = at.collect(CUTOFF, 30, 3, FIXTURE)
        self.assertEqual(self.req.call_count, 2)
        self.assertEqual(
            [e["status"] for e in r["results"]],
            ["failed", "not_attempted", "not_attempted"],
        )


class Request(unittest.TestCase):
    @patch.object(at.subprocess, "run")
    def test_read_only_and_sanitized_transport(self, run):
        run.return_value = SimpleNamespace(returncode=0, stdout=b"{}")
        at.request("/commits")
        cmd = run.call_args.args[0]
        self.assertEqual(
            cmd[:6], ["gh", "api", "--hostname", "github.com", "--method", "GET"]
        )
        self.assertEqual(cmd[6], "repos/" + at.REPO + "/commits")
        for code, expected in [
            (403, "access_denied"),
            (404, "missing"),
            (429, "rate_limit"),
        ]:
            run.return_value = SimpleNamespace(
                returncode=1, stderr=f"HTTP {code} do-not-echo".encode(), stdout=b""
            )
            with self.assertRaises(at.Unavailable) as exc:
                at.request("")
            self.assertEqual(str(exc.exception), expected)


if __name__ == "__main__":
    unittest.main()
