"""Offline tests for the peer channel. No gh, network calls or test fixture files."""

import sys, json
from pathlib import Path
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "skills" / "mewstellation" / "scripts"
sys.path.insert(0, str(SCRIPT))
import peers

NOW = "2026-12-12T08:00:00Z"
RECENT = "2026-12-07T10:00:00Z"
OLD = "2023-10-11T11:30:00Z"


def project(i):
    return dict(
        id=str(i),
        name=f"seed{i}/repo",
        owner=f"seed{i}",
        stars=i * 500,
        description="test",
        language="Python",
        license="MIT",
        created_utc=OLD,
        archived="False",
        fork="False",
    )


def edge(actor, i):
    return dict(
        actor=actor,
        role="root" if actor == "root" else "followed",
        kind="User",
        self_star="False",
        starred_utc=RECENT,
        repo_id=str(i),
    )


def repo(i, name=None, private=False):
    return dict(
        databaseId=i,
        nameWithOwner=name or f"other/r{i}",
        visibility="PRIVATE" if private else "PUBLIC",
        isPrivate=private,
        description="",
        stargazerCount=i,
        isFork=False,
        isArchived=False,
        createdAt=OLD,
    )


class FakeAPI:
    def __init__(self, allow=False):
        self.allow = allow
        self.requests = self.cost = 0
        self.limit = 100
        self.stop = ""
        self.queries = []

    def call(self, q):
        self.requests += 1
        self.queries.append(q)
        if "viewerPermission" in q:
            return {
                f"r{n}": dict(
                    repo(n + 1), viewerPermission="WRITE" if self.allow else "READ"
                )
                for n in range(2)
            }
        if "stargazers(" in q:
            assert self.allow
            more = "after:" not in q

            def response(i):
                return dict(
                    repo(i),
                    stargazerCount=2,
                    stargazers=dict(
                        edges=[
                            dict(
                                node=dict(login="peer" if more else "late"),
                                starredAt=RECENT,
                            )
                        ],
                        pageInfo=dict(
                            hasNextPage=more, endCursor="ccc" if more else None
                        ),
                    ),
                )

            return dict(r0=response(1), r1=response(2))
        if "starredRepositories(" in q:
            data = {}
            for alias, login in peers.re.findall(r'(r\d+):user\(login:"([^"]+)"', q):
                rows = [
                    repo(3),
                    repo(3),
                    repo(4, private=True),
                    repo(5, login + "/mine"),
                    repo(6, "root/own"),
                    repo(1),
                    repo(2),
                ]
                data[alias] = dict(
                    login=login,
                    starredRepositories=dict(
                        edges=[dict(starredAt=RECENT, node=n) for n in rows]
                        + [dict(starredAt=OLD, node=repo(7))],
                        pageInfo=dict(hasNextPage=True, endCursor="next"),
                    ),
                )
            return data
        raise AssertionError(q)


class Tests(unittest.TestCase):
    def run_peer(self, api, other=(), **kwargs):
        rows = [edge("root", 1), edge("root", 2)] + list(other)
        with patch(
            "peers.table",
            side_effect=lambda f, n: (
                rows if n == "star_sources" else [project(1), project(2), project(3)]
            ),
        ), patch.object(
            Path, "read_text", return_value=json.dumps(dict(root="root", complete=True))
        ):
            return peers.collect(".", request=api, now=NOW, **kwargs)

    def test_restricted_and_dedup(self):
        api = FakeAPI()
        result = self.run_peer(
            api,
            [edge("peer", 1), edge("PEER", 2), edge("other", 2)],
            authorized_stargazers=True,
        )
        self.assertTrue(result["complete"])
        self.assertFalse(any("stargazers(" in q for q in api.queries))
        self.assertEqual(result["coverage"]["restricted_seeds"], 2)
        self.assertEqual([r["id"] for r in result["rows"]], ["3"])
        evidence = result["rows"][0]["evidence"]
        self.assertEqual(len(evidence), 1)
        self.assertEqual(evidence[0]["shared"], ["seed1/repo", "seed2/repo"])
        self.assertEqual(evidence[0]["shared_evidence"][0]["at"], RECENT)

    def test_default_skips_stargazer_lists(self):
        api = FakeAPI(True)
        self.run_peer(api, [edge("peer", 1), edge("peer", 2)])
        self.assertFalse(
            any("viewerPermission" in q or "stargazers(" in q for q in api.queries)
        )

    def test_nothing_without_overlap(self):
        result = self.run_peer(FakeAPI(), [edge("peer", 1), edge("peer", 1)])
        self.assertEqual(result["rows"], [])

    def test_pool(self):
        result = self.run_peer(FakeAPI(), peer_pool=["external", "EXTERNAL"])
        self.assertEqual(result["rows"][0]["evidence"][0]["actor"], "external")
        self.assertEqual(result["coverage"]["peer_pool"][0]["matched"], 2)

    def test_authorized_pagination(self):
        api = FakeAPI(True)
        result = self.run_peer(api, authorized_stargazers=True)
        self.assertEqual(result["coverage"]["eligible_peers"], 2)
        self.assertEqual(len(result["rows"][0]["evidence"]), 2)
        self.assertEqual(result["coverage"]["seed_sample"][0]["pages"], 2)

    def test_budget_partial(self):
        api = FakeAPI()
        api.call = lambda q: (_ for _ in ()).throw(peers.Unavailable("request_budget"))
        result = self.run_peer(api, [edge("peer", 1), edge("peer", 2), edge("peer", 3)])
        self.assertFalse(result["complete"])
        self.assertEqual(result["rows"][0]["evidence"][0]["source"], "report_followed")

    def test_explicit_nonstar(self):
        with self.assertRaises(ValueError):
            self.run_peer(FakeAPI(), seeds=["not/mine"])

    def test_saturation(self):
        self.assertGreater(peers.weight(100), peers.weight(100000))
        self.assertEqual(peers.Budget(0).requests, 0)
        with self.assertRaises(peers.Unavailable):
            peers.Budget(0).call("query")


if __name__ == "__main__":
    unittest.main()
