"""Offline daily-mode tests, with synthetic GraphQL fixtures and no browser."""

from pathlib import Path
from datetime import timedelta, timezone, datetime
import tempfile
import sys
import re
import csv
import unittest
import json

SCRIPT = Path(__file__).resolve().parents[1] / "skills" / "mewstellation" / "scripts"
sys.path.insert(0, str(SCRIPT))
import incremental as daily
import graph_scan

T = "2026-12-12T01:00:00Z"
D1 = "2026-12-11T01:00:00Z"
D2 = "2026-12-10T01:00:00Z"
D3 = "2026-12-09T01:00:00Z"
OLD = "2024-04-05T12:00:00Z"


def repo(number, owner="owner", created=D2, private=False):
    return dict(
        databaseId=number,
        nameWithOwner=owner + "/repo" + str(number),
        description="data",
        primaryLanguage=None,
        stargazerCount=10,
        createdAt=created,
        isFork=False,
        isPrivate=private,
        visibility="PRIVATE" if private else "PUBLIC",
        isArchived=False,
        licenseInfo=None,
    )


def page(records=[], more=False, key="nodes"):
    return {
        key: records,
        "pageInfo": dict(hasNextPage=more, endCursor="go" if more else None),
    }


def account(login, repos=None, stars=None, more=False, org=False):
    row = dict(
        login=login,
        __typename="Organization" if org else "User",
        repos=page(repos or []),
    )
    if not org:
        row["stars"] = page(
            [dict(starredAt=t, node=r) for r, t in (stars or [])], more, "edges"
        )
    return row


class API:
    def __init__(self):
        self.calls = []
        self.follow = []
        self.entries = {
            "root": account("root", stars=[(repo(1), D1), (repo(2), D2)]),
            "owner": account("owner", repos=[repo(1), repo(2)]),
        }

    def __call__(self, path, query):
        self.calls.append((path, query))
        if path != "graphql":
            return self.follow
        data = dict(rateLimit={"remaining": 4899, "cost": 1})
        for alias, name in re.findall(
            r'(a\d+):repositoryOwner\(login:"([^"]+)"', query
        ):
            value = self.entries.get(name, account(name))
            data[alias] = value(query) if callable(value) else value
        return {"data": data}


class TestDaily(unittest.TestCase):
    def setUp(self):
        f = tempfile.TemporaryDirectory()
        self.addCleanup(f.cleanup)
        self.tmp = Path(f.name)
        self.out = self.tmp / "report"
        self.api = API()

    def invoke(self, **kw):
        return daily.run(
            "root",
            self.tmp / "state",
            self.out,
            request=self.api,
            **dict(dict(now=T), **kw)
        )

    def rows(self, name):
        with (self.out / (name + ".csv")).open(encoding="utf-8-sig", newline="") as f:
            return list(csv.DictReader(f))

    def test_cache(self):
        a = self.invoke()
        self.assertTrue(a["complete"])
        self.assertEqual(a["daily"]["requests"], 3)
        b = self.invoke()
        self.assertTrue(b["complete"])
        self.assertEqual(b["daily"]["requests"], 0)
        self.assertEqual(b["daily"]["status"], dict(reused=2))
        self.assertEqual(len(self.rows("owner_paths")), 2)
        self.assertEqual(len(self.rows("owner_events")), 2)

    def test_remove(self):
        self.invoke()
        self.api.entries["root"] = account("root")
        m = self.invoke(force=True)
        self.assertTrue(m["complete"])
        self.assertEqual(m["daily"]["changes"]["removed_stars"], 2)
        self.assertEqual(m["owners"], 0)
        self.assertEqual(self.rows("owner_events"), [])

    def test_unverified_tail(self):
        self.invoke()
        self.api.entries["root"] = account(
            "root", stars=[(repo(3), D1), (repo(4), D2)], more=True
        )
        m = self.invoke(force=True, budget=3)
        self.assertFalse(m["complete"])
        self.assertEqual(m["daily"]["status"]["partial"], 1)
        self.assertCountEqual(
            [r["repo_id"] for r in self.rows("star_sources")], ["2", "3", "4"]
        )
        self.assertTrue(
            next(r for r in self.rows("freshness") if r["login"] == "root")[
                "unverified_tail_as_of"
            ]
        )

    def test_full_pages(self):
        self.api.entries["root"] = lambda q: (
            account("root", stars=[(repo(2), D2)])
            if "after:" in q
            else account("root", stars=[(repo(1), D1)], more=True)
        )
        self.assertTrue(self.invoke()["complete"])
        self.assertEqual(len(self.rows("star_sources")), 2)
        self.assertEqual(len(self.api.calls), 4)

    def test_offline_expired(self):
        self.invoke()
        m = self.invoke(budget=0, now="2026-12-13T01:00:00Z")
        self.assertFalse(m["complete"])
        self.assertEqual(m["daily"]["requests"], 0)
        self.assertEqual(m["daily"]["status"], {"stale": 2})
        self.assertEqual(m["daily"]["following_status"], "stale")
        self.assertEqual(m["pending"], 0)
        self.assertEqual(m["daily"]["refresh_pending"], 2)

    def test_window(self):
        self.api.entries["owner"] = account(
            "owner", repos=[repo(1, created=D2), repo(2, created=OLD)]
        )
        a = self.invoke(days=3)
        self.assertEqual(len(self.rows("owner_events")), 1)
        b = self.invoke(days=10, budget=0)
        self.assertFalse(b["complete"])
        self.assertEqual(b["daily"]["status"]["short_window"], 1)
        c = self.invoke(days=1)
        self.assertEqual(c["daily"]["requests"], 0)
        self.assertEqual(self.rows("owner_events"), [])

    def test_partial_membership_never_replaces(self):
        self.api.follow = [dict(login="org", type="Organization")]
        self.api.entries["org"] = account("org", org=True)
        self.invoke()
        self.api.follow = [dict(login="new" + str(i), type="User") for i in range(100)]
        m = self.invoke(budget=1, force=True)
        self.assertEqual(m["following"], [["org", "Organization"]])
        self.assertFalse(m["complete"])
        self.assertEqual(m["daily"]["following_status"], "failed_cached")

    def test_failure_keeps_prior(self):
        self.invoke()
        self.api.entries["owner"] = None
        m = self.invoke(force=True)
        self.assertFalse(m["complete"])
        self.assertEqual(m["daily"]["status"]["failed_cached"], 1)
        self.assertEqual(len(self.rows("owner_events")), 2)

    def test_new_followed_and_removed(self):
        self.invoke()
        self.api.follow = [dict(login="person", type="User")]
        self.api.entries["person"] = account("person", stars=[(repo(33, "fresh"), D1)])
        m = self.invoke(force=True)
        self.assertEqual(m["owners"], 2)
        self.assertEqual(m["direct"], 2)
        self.api.follow = []
        b = self.invoke(force=True)
        self.assertEqual(b["owners"], 1)
        self.assertEqual(b["direct"], 1)

    def test_checkpoint_and_rotation(self):
        self.api.entries["root"] = account(
            "root", stars=[(repo(i, "u" + str(i)), D1) for i in range(8)]
        )
        m = self.invoke(budget=3, batch_size=2)
        self.assertLess(m["owners_ok"], 8)
        self.assertEqual(m["daily"]["requests"], 3)
        self.assertGreater(m["pending"], 0)
        b = self.invoke(budget=2, batch_size=2)
        self.assertGreater(b["owners_ok"], m["owners_ok"])
        c = self.invoke()
        self.assertTrue(c["complete"])
        self.assertEqual(c["owners_ok"], 8)

    def test_budget_validation(self):
        for opts in (dict(budget=-1), dict(days=0), dict(workers=4), dict(ttl=-2)):
            with self.assertRaises(ValueError):
                self.invoke(**opts)
        self.assertFalse(self.api.calls)

    def test_bootstrap_readonly(self):
        baseline = self.tmp / "repo" / "scan-fixture"
        root = baseline / "accounts" / "root.json.gz"
        graph_scan.write(
            root,
            dict(
                login="root", data=dict(kind="User", repos=[], stars=[], scanned_at=T)
            ),
        )
        graph_scan.write(
            baseline / "meta.json",
            dict(
                id="scan-fixture",
                root="root",
                complete=True,
                start=T,
                since=D3,
                following=[],
                direct=1,
            ),
        )
        before = root.read_bytes()
        result = self.invoke(baseline=baseline, budget=0)
        self.assertTrue(result["complete"])
        self.invoke(baseline=baseline, force=True)
        self.assertEqual(root.read_bytes(), before)
        with self.assertRaises(ValueError):
            daily.run(
                "root", self.tmp / "state", baseline, baseline=baseline, budget=0, now=T
            )

    def test_bounded_ttl_and_full_upgrade(self):
        self.api.entries["root"] = lambda q: (
            account("root", stars=[(repo(2), D2)])
            if "after:" in q
            else account("root", stars=[(repo(1), D1)], more=True)
        )
        a = self.invoke(budget=3)
        self.assertFalse(a["complete"])
        b = self.invoke(budget=3)
        self.assertEqual(b["daily"]["requests"], 0)
        self.assertEqual(
            a["daily"]["network_fingerprint"], b["daily"]["network_fingerprint"]
        )
        self.assertFalse(b["complete"])
        c = self.invoke()
        self.assertTrue(c["complete"])
        self.assertEqual(c["daily"]["requests"], 2)
        self.assertEqual(len(self.rows("star_sources")), 2)

    def test_rate_guard(self):
        before = self.invoke()
        starts = []

        def respond(path, query):
            starts.append(path)
            data = self.api(path, query)
            if path == "graphql":
                data["data"]["rateLimit"]["remaining"] = 10
            return data

        m = daily.run(
            "root",
            self.tmp / "state",
            self.out,
            force=True,
            request=respond,
            now=T,
            workers=1,
        )
        self.assertFalse(m["complete"])
        self.assertEqual(len(starts), 2)
        self.assertIn("reserve", m["stop"])
        self.assertTrue(before["complete"])

    def test_unknown_ownership_replaced(self):
        self.invoke()
        self.api.entries["owner"] = account("owner", repos=[repo(1)])
        state = self.invoke(force=True)
        self.assertEqual(state["daily"]["changes"]["removed_repos"], 1)
        self.assertEqual(len(self.rows("ownership")), 1)
        self.assertEqual(len(self.rows("star_sources")), 2)

    def test_network_breaker(self):
        self.invoke()
        requests = []

        def offline(path, query):
            requests.append(path)
            raise OSError("network unavailable")

        m = daily.run(
            "root",
            self.tmp / "state",
            self.out,
            force=True,
            request=offline,
            now=T,
            workers=1,
        )
        self.assertFalse(m["complete"])
        self.assertEqual(len(requests), 3)
        self.assertIn("transport interrupted", m["stop"])
        self.assertEqual(len(self.rows("owner_paths")), 2)


if __name__ == "__main__":
    unittest.main()
