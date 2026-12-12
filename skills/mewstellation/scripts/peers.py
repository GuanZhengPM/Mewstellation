"""Evidence-backed, bounded collaborative filtering for Mewstellation.

collect(report_directory) is read-only. Explicit seeds restrict every source;
otherwise the existing report supplies all eligible personal stars, while
max_seeds caps *new reverse lookups*. complete refers to successful bounded
sampling, not global recall. See coverage for truncation, error and provenance.
"""

import csv
from collections import Counter, defaultdict
from datetime import datetime, timezone, timedelta
import json
import math
from pathlib import Path
import re
import subprocess

UTC = timezone.utc
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}")
LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}")


def dt(s):
    value = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if value.tzinfo is None:
        raise ValueError("UTC offset required")
    return value.astimezone(UTC)


def iso(t):
    return t.isoformat().replace("+00:00", "Z")


def table(folder, name):
    with (folder / (name + ".csv")).open(encoding="utf-8-sig", newline="") as f:
        yield from csv.DictReader(f)


class Unavailable(Exception):
    pass


class Budget:
    def __init__(self, limit):
        self.limit = limit
        self.requests = 0
        self.stop = ""
        self.cost = 0

    def call(self, query):
        if self.stop or self.requests >= self.limit:
            raise Unavailable(self.stop or "request_budget")
        cmd = ["gh", "api", "--hostname", "github.com"]
        cmd.extend(["graphql", "--input", "-"])
        body = json.dumps(
            {"query": "query{" + query + " rateLimit{remaining cost}}"}
        ).encode()
        self.requests += 1
        try:
            proc = subprocess.run(cmd, capture_output=True, input=body, timeout=40)
        except OSError:
            self.stop = "gh_unavailable"
            raise Unavailable(self.stop) from None
        except subprocess.TimeoutExpired:
            raise Unavailable("timeout") from None
        err = proc.stderr.lower()
        if b"rate limit" in err or b"http 429" in err:
            self.stop = "rate_limit"
        elif b"auth login" in err or b"bad credentials" in err:
            self.stop = "authentication"
        if self.stop:
            raise Unavailable(self.stop)
        try:
            result = json.loads(proc.stdout)
        except (ValueError, UnicodeError):
            raise Unavailable("transport_error") from None
        data = result.get("data") or {}
        meter = data.get("rateLimit") or {}
        self.cost += meter.get("cost", 0)
        if meter.get("remaining", 9999) <= 100:
            self.stop = "graphql_reserve"
        for e in result.get("errors") or []:
            path = e.get("path") or []
            if e.get("type") == "RATE_LIMITED":
                self.stop = "rate_limit"
            if not path:
                raise Unavailable(self.stop or "query_error")
            data.pop(path[0], None)
        return data


def after(cursor):
    return ",after:" + json.dumps(cursor) if cursor else ""


def seed_query(s):
    owner, name = s["name"].split("/")
    return (
        "repository(owner:"
        + json.dumps(owner)
        + ",name:"
        + json.dumps(name)
        + "){databaseId visibility isPrivate stargazerCount "
        "stargazers(first:100,orderBy:{field:STARRED_AT,direction:DESC}"
        + after(s.get("cursor"))
        + "){pageInfo{hasNextPage endCursor} edges{starredAt node{login}}}}"
    )


def actor_query(s):
    size = 100 if "matched" in s else 30
    fields = "databaseId visibility isPrivate"
    if "matched" not in s:
        fields += " nameWithOwner createdAt isFork isArchived description stargazerCount primaryLanguage{name} licenseInfo{spdxId}"
    return (
        "user(login:"
        + json.dumps(s["actor"])
        + "){login starredRepositories(first:"
        + str(size)
        + ",orderBy:{field:STARRED_AT,direction:DESC}"
        + after(s.get("cursor"))
        + "){pageInfo{hasNextPage endCursor} edges{starredAt node{"
        + fields
        + "}}}}"
    )


def batches(api, items, builder, max_pages):
    """Breadth first: each participant gets a first page before any second page."""
    current = list(items)
    for _ in range(max_pages):
        more = []
        for start in range(0, len(current), 5):
            group = current[start : start + 5]
            try:
                data = api.call(
                    " ".join(
                        "r" + str(i) + ":" + builder(s) for i, s in enumerate(group)
                    )
                )
            except Unavailable as exc:
                # Retry only transient failures, using the same bounded split below.
                if (
                    str(exc) in {"transport_error", "timeout"}
                    and len(group) > 1
                    and builder != seed_query
                    and not api.stop
                ):
                    data = {}
                else:
                    for s in group:
                        s["error"] = str(exc)
                    continue
            # Large batches may hit GitHub's per-query resource cap.
            # Split only missing aliases once. Every retry consumes budget.
            missing = [i for i in range(len(group)) if not data.get("r" + str(i))]
            if len(group) > 1 and builder != seed_query:
                for start_retry in range(0, len(missing), 2):
                    ix = missing[start_retry : start_retry + 2]
                    try:
                        recovered = api.call(
                            " ".join("r" + str(i) + ":" + builder(group[i]) for i in ix)
                        )
                        data.update(
                            {
                                q: v
                                for q, v in recovered.items()
                                if q in {"r" + str(i) for i in ix}
                            }
                        )
                    except Unavailable:
                        break
            for i, s in enumerate(group):
                row = data.get("r" + str(i))
                if not row:
                    s["error"] = "missing_or_incomplete_alias"
                    continue
                s["pages"] += 1
                try:
                    if builder == seed_query:
                        if (
                            row["visibility"] != "PUBLIC"
                            or row["isPrivate"] is not False
                            or str(row["databaseId"]) != s["id"]
                        ):
                            s["error"] = "visibility_or_id_mismatch"
                            continue
                        s["stars"] = row["stargazerCount"]
                        conn = row["stargazers"]
                        if not conn["edges"] and row["stargazerCount"] > 0:
                            s["error"] = "stargazer_count_mismatch"
                            continue
                    else:
                        if row["login"].lower() != s["actor"].lower():
                            s["error"] = "login_mismatch"
                            continue
                        conn = row["starredRepositories"]
                    pi = conn["pageInfo"]
                    if type(pi["hasNextPage"]) != bool or not isinstance(
                        conn["edges"], list
                    ):
                        raise ValueError()
                    yield s, conn["edges"]
                    if s.get("error") or s.get("crossed"):
                        continue
                    if pi["hasNextPage"]:
                        if (
                            not pi["endCursor"]
                            or pi["endCursor"] == s.get("cursor")
                            or not conn["edges"]
                        ):
                            raise ValueError()
                        s["cursor"] = pi["endCursor"]
                        more.append(s)
                    else:
                        s["exhausted"] = True
                except (TypeError, KeyError, AttributeError, ValueError):
                    s["error"] = "invalid_page"
        current = more
        if not current:
            break
    for s in current:
        s["truncated"] = True


def eligible(project):
    return project["fork"] == "False" and project["archived"] == "False"


def weight(stars):
    return 1 / math.log10(10 + stars)


def collect(
    folder,
    seeds=None,
    max_seeds=12,
    max_peers=20,
    min_shared=2,
    days=30,
    *,
    max_requests=36,
    seed_pages=2,
    peer_pages=3,
    peer_pool=None,
    pool_pages=1,
    expand=0,
    authorized_stargazers=False,
    now=None,
    request=None,
):
    """No disk writes. Set max_requests=0 for explicit offline evidence only."""
    for n in (
        max_seeds,
        max_peers,
        min_shared,
        days,
        seed_pages,
        peer_pages,
        pool_pages,
    ):
        if type(n) != int or n < 1:
            raise ValueError("positive integer limits required")
    if type(max_requests) != int or max_requests < 0:
        raise ValueError("invalid max_requests")
    api = request if request is not None else Budget(max_requests)
    folder = Path(folder)
    meta = json.loads((folder / "scan.json").read_text(encoding="utf-8"))
    root = meta["root"].lower()
    until = dt(now) if now else datetime.now(UTC)
    since = until - timedelta(days=days)
    projects = {p["id"]: p for p in table(folder, "projects")}
    mine = {}
    known = set()
    for edge in table(folder, "star_sources"):
        if edge["actor"].lower() != root:
            continue
        rid = edge["repo_id"]
        known.add(rid)
        p = projects[rid]
        if (
            eligible(p)
            and p["owner"].lower() != root
            and edge["starred_utc"]
            and NAME.fullmatch(p["name"])
            and p["name"].split("/")[1] not in (".", "..")
        ):
            mine[rid] = edge["starred_utc"]
    if seeds is not None:
        if isinstance(seeds, str):
            seeds = seeds.split(",")
        keys = {s.strip().lower() for s in seeds}
        mine = {
            rid: t for rid, t in mine.items() if projects[rid]["name"].lower() in keys
        }
        if not mine or len(mine) != len(keys):
            raise ValueError(
                "Seeds must be eligible public non-fork projects starred by the root account"
            )
    # Adjacent shelves sample niche, medium-sized and large ecosystems. Prefer
    # distinct maintainers and fresh stars within each shelf.
    seen_owners = set()
    shelves = [[], [], []]
    for rid in sorted(mine, key=lambda i: mine[i], reverse=True):
        p = projects[rid]
        star_count = int(p["stars"])
        shelf = 0 if star_count <= 200 else 1 if star_count <= 5000 else 2
        shelves[shelf].append(rid)
    ordering = []
    while any(shelves):
        for i in (1, 0, 1, 2, 0):
            if shelves[i]:
                ordering.append(shelves[i].pop(0))
    priority = []
    extras = []
    for rid in ordering:
        owner = projects[rid]["owner"].lower()
        (extras if owner in seen_owners else priority).append(rid)
        seen_owners.add(owner)
    selected = [
        dict(
            id=i,
            name=projects[i]["name"],
            stars=int(projects[i]["stars"]),
            root_at=mine[i],
            pages=0,
            observed=0,
        )
        for i in (priority + extras)[:max_seeds]
    ]
    actors = {}
    shared = defaultdict(dict)
    saved = defaultdict(dict)
    invalid = 0

    def overlap(user, rid, t, source):
        key = user.lower()
        if (
            key == root
            or key == projects[rid]["owner"].lower()
            or not LOGIN.fullmatch(user)
            or dt(t) > until
        ):
            return
        actors[key] = user
        shared[key][rid] = dict(
            name=projects[rid]["name"], id=rid, at=t, root_at=mine[rid], source=source
        )

    # Reuse actual Star edges, never infer stars from repo ownership or being followed.
    for e in table(folder, "star_sources"):
        k = e["actor"].lower()
        if k == root or e["kind"] != "User" or e["self_star"] != "False":
            continue
        t = e["starred_utc"]
        if not t:
            invalid += 1
            continue
        rid = e["repo_id"]
        if rid in mine:
            overlap(e["actor"], rid, t, "report_" + e["role"])
        elif since <= dt(t) <= until and rid not in known:
            saved[k][rid] = (t, "report_" + e["role"])
    base_peers = sum(len(v) >= min_shared for v in shared.values())

    def observe(s, user, t, source):
        overlap(user, s["id"], t, source)
        s["observed"] += 1
        s["oldest"] = min(t, s.get("oldest", t))
        s["newest"] = max(t, s.get("newest", t))

    # Outside the first layer the scan only includes recent stars. Recheck a
    # bounded sample of those public accounts for older interest overlap.
    if type(expand) != int or not 0 <= expand <= 50:
        raise ValueError("expand must be 0..50")
    first = {k[0].casefold() for k in meta.get("following", [])}

    def affinity(k):
        per_owner = {}
        for rid in shared[k]:
            p = projects[rid]
            owner = p["owner"].lower()
            per_owner[owner] = max(per_owner.get(owner, 0), weight(int(p["stars"])))
        return sum(per_owner.values())

    if isinstance(peer_pool, str):
        peer_pool = peer_pool.split(",")
    pool = {}
    for user in peer_pool or []:
        user = user.strip()
        if not LOGIN.fullmatch(user):
            raise ValueError("Invalid peer login")
        if user.lower() != root:
            pool.setdefault(user.lower(), user)
    if len(pool) > 50:
        raise ValueError("peer_pool is limited to 50 accounts")
    auto = sorted(
        [
            k
            for k, v in shared.items()
            if k not in first and k not in pool and 0 < len(v) < min_shared
        ],
        key=lambda k: (-len(shared[k]), -affinity(k), k),
    )[: min(50 - len(pool), expand)]
    pool.update({k: actors[k] for k in auto})
    pool_evidence = [
        dict(actor=user, pages=0, scanned=0, matched=0) for user in pool.values()
    ]
    if not authorized_stargazers:
        selected = []
    # GitHub restricts lists of stargazers to administrators/collaborators.
    # Public READ alone is not sufficient evidence of access.
    for start in range(0, len(selected), 10):
        group = selected[start : start + 10]
        queries = []
        for i, seed in enumerate(group):
            o, n = seed["name"].split("/")
            queries.append(
                f'r{i}:repository(owner:"{o}",name:"{n}")'
                + "{databaseId visibility isPrivate viewerPermission}"
            )
        try:
            data = api.call(" ".join(queries))
        except Unavailable as exc:
            for s in group:
                s["error"] = str(exc)
            continue
        for i, s in enumerate(group):
            row = data.get("r" + str(i))
            if (
                not row
                or row.get("isPrivate") is not False
                or row.get("visibility") != "PUBLIC"
                or str(row.get("databaseId")) != s["id"]
            ):
                s["error"] = "seed_not_public_or_unavailable"
                continue
            s["permitted"] = row.get("viewerPermission") in (
                "WRITE",
                "MAINTAIN",
                "ADMIN",
            )
            if not s["permitted"]:
                s["restricted"] = True
    permitted = [s for s in selected if s.get("permitted")]
    for s, edges in batches(api, permitted, seed_query, seed_pages):
        for edge in edges:
            try:
                observe(s, edge["node"]["login"], edge["starredAt"], "github_graphql")
            except (ValueError, TypeError, KeyError, AttributeError):
                s["error"] = "invalid_stargazer"
    for s in permitted:
        if s.get("exhausted") and s["observed"] < s["stars"]:
            s["error"] = "stargazer_count_mismatch"
    # Additional logins form a distinct, forward-only sample. Retain only
    # the overlap, without treating historical matches as current activity.
    for s, edges in batches(api, pool_evidence, actor_query, pool_pages):
        for e in edges:
            try:
                r = e["node"]
                if r["isPrivate"] is not False or r["visibility"] != "PUBLIC":
                    continue
                s["scanned"] += 1
                rid = str(r["databaseId"])
                if (
                    rid in mine
                    and projects[rid]["owner"].lower() != s["actor"].lower()
                    and dt(e["starredAt"]) <= until
                ):
                    overlap(s["actor"], rid, e["starredAt"], "peer_pool")
                    s["matched"] += 1
            except (KeyError, ValueError, TypeError, AttributeError):
                s["error"] = "invalid_pool_edge"
    for s in pool_evidence:
        if s.pop("truncated", False):
            s["more_available"] = True

    matches = [k for k, v in shared.items() if len(v) >= min_shared]
    matches.sort(key=lambda k: (-affinity(k), -len(shared[k]), k))
    # Reserve up to one third of a bounded review for people not followed.
    outside = [k for k in matches if k not in first]
    reserve = outside[: max_peers // 3]
    ranked = reserve + [k for k in matches if k not in reserve]
    peers = [
        dict(
            actor=actors[k],
            shared_count=len(shared[k]),
            weight=round(affinity(k), 6),
            pages=0,
            scanned=0,
            recent=0,
        )
        for k in ranked[:max_peers]
    ]
    live = defaultdict(dict)
    detail = {}
    for s, edges in batches(api, peers, actor_query, peer_pages):
        k = s["actor"].lower()
        for edge in edges:
            try:
                stamp = edge["starredAt"]
                t = dt(stamp)
                if t < since:
                    s["crossed"] = True
                    break
                if t > until:
                    continue
                p = edge["node"]
                if p["visibility"] != "PUBLIC" or p["isPrivate"] is not False:
                    continue
                rid = str(p["databaseId"])
                name = p["nameWithOwner"]
                if not rid.isdigit() or not NAME.fullmatch(name):
                    raise ValueError()
                s["scanned"] += 1
                if (
                    rid in known
                    or name.split("/")[0].lower() in (root, k)
                    or p["isFork"]
                    or p["isArchived"]
                ):
                    continue
                spdx = (p.get("licenseInfo") or {}).get("spdxId") or ""
                detail[rid] = dict(
                    id=rid,
                    name=name,
                    stars=p["stargazerCount"],
                    description=p["description"] or "",
                    language=(p.get("primaryLanguage") or {}).get("name") or "",
                    license="" if spdx == "NOASSERTION" else spdx,
                    created=p["createdAt"],
                    fork=False,
                    archived=False,
                )
                live[k][rid] = (stamp, "github_graphql")
            except (KeyError, ValueError, TypeError, AttributeError):
                s["error"] = "invalid_star_edge"
    found = {}
    for s in peers:
        k = s["actor"].lower()
        evidence = sorted(shared[k].values(), key=lambda x: x["name"])
        names = [x["name"] for x in evidence]
        stars = live[k].copy()
        if s.get("error") or s.get("truncated"):
            for rid, item in saved[k].items():
                stars.setdefault(rid, item)
        s["shared"] = names
        s["shared_evidence"] = evidence
        usable = []
        for rid, (t, source) in stars.items():
            p = detail.get(rid)
            if p is None:
                prior = projects[rid]
                if not eligible(prior):
                    continue
                p = dict(
                    id=rid,
                    name=prior["name"],
                    description=prior["description"],
                    stars=int(prior["stars"]),
                    language=prior["language"],
                    license=prior["license"],
                    created=prior["created_utc"],
                    fork=False,
                    archived=False,
                )
            if p["name"].split("/")[0].lower() in (root, k) or rid in known:
                continue
            usable.append((p, t, source))
        s["recent"] = len(usable)
        for p, t, source in usable:
            item = found.setdefault(p["id"], dict(**p, evidence=[], score=0.0))
            # Damp prolific peers and global popularity. Neither grants a vote.
            contribution = (
                s["weight"] * weight(p["stars"]) / math.sqrt(max(1, len(usable)))
            )
            item["score"] += contribution
            item["evidence"].append(
                dict(
                    actor=s["actor"],
                    at=t,
                    source=source,
                    shared=names,
                    shared_evidence=evidence,
                    weight=round(contribution, 8),
                )
            )
    for entry in selected + pool_evidence + peers:
        entry.pop("cursor", None)
    rows = sorted(
        found.values(),
        key=lambda x: (-x["score"], -len(x["evidence"]), x["name"].lower()),
    )
    for row in rows:
        row["score"] = round(row["score"], 8)
    errors = sum(bool(x.get("error")) for x in selected + peers + pool_evidence)
    trunc = sum(bool(x.get("truncated")) for x in selected + peers + pool_evidence)
    coverage = dict(
        root=meta["root"],
        source_run=meta.get("id", ""),
        source_complete=bool(meta.get("complete")),
        since=iso(since),
        until=iso(until),
        days=days,
        min_shared=min_shared,
        personal_seeds=len(mine),
        reverse_enabled=authorized_stargazers,
        restricted_seeds=sum(1 for s in selected if s.get("restricted")),
        authorized_seeds=len(permitted),
        peer_pool=pool_evidence,
        pool_pages=pool_pages,
        seed_sample=selected,
        seed_pages=seed_pages,
        peer_pages=peer_pages,
        sample_policy="All eligible root seeds for existing report edges; new reverse sample by owner-diverse popularity shelves, newest first, 100/page. Reverse lookups only with explicit WRITE/MAINTAIN/ADMIN. Optional peer_pool matches recent pages without claiming exhaustive recall. Peer stars newest first, 30/page, inclusive UTC window. Explicit peer_pool samples 100/page.",
        expanded=len(auto),
        outside_matches=len(outside),
        outside_selected=sum(p["actor"].lower() not in first for p in peers),
        eligible_from_report=base_peers,
        eligible_peers=len(matches),
        selected_peers=len(peers),
        peers=peers,
        requests=api.requests,
        max_requests=api.limit,
        graphql_points=api.cost,
        stop=api.stop,
        errors=errors,
        truncated=trunc,
        missing_time=invalid,
        candidates=len(rows),
    )
    return dict(
        rows=rows,
        coverage=coverage,
        complete=bool(mine) and not (errors or trunc or invalid or api.stop),
    )
