"""Read public GitHub activity without writing data to disk.

Each account is yielded only after all requested pages have completed. On
RateLimit or CollectionError keep every unyielded login in the caller's queue.
Requires Python 3.9+ and an authenticated GitHub CLI for github.com.
"""

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import re
import subprocess
import time


class CollectionError(RuntimeError):
    """A transport or session failure affecting the whole queue."""


class RateLimit(CollectionError):
    """Pause and retry uncommitted work after the GitHub budget resets."""


RESERVE = 100
LIMIT = {"cost": 0, "remaining": None, "resetAt": None, "requests": 0}
FIELDS = (
    "databaseId nameWithOwner description primaryLanguage{name} "
    "stargazerCount createdAt isFork isArchived isPrivate visibility "
    "licenseInfo{spdxId}"
)
PAGE = "pageInfo{endCursor hasNextPage}"


def _login(name):
    if not isinstance(name, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", name
    ):
        raise ValueError("Invalid GitHub login")
    return name


def _stamp(value):
    if not isinstance(value, str):
        raise ValueError("Expected an ISO UTC timestamp")
    instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if instant.tzinfo is None:
        raise ValueError("Timestamp requires a UTC offset or Z")
    return instant.astimezone(timezone.utc)


def _request(path, query=None):
    cmd = ["gh", "api", "--hostname", "github.com", path]
    payload = None
    if query:
        cmd += ["--input", "-"]
        payload = json.dumps({"query": query}).encode()
    for attempt in range(3):
        try:
            proc = subprocess.run(cmd, input=payload, capture_output=True, timeout=80)
        except subprocess.TimeoutExpired:
            if attempt < 2:
                time.sleep(2**attempt)
                continue
            raise CollectionError(
                "GitHub request timed out. Resume from checkpoint."
            ) from None
        except OSError:
            raise CollectionError(
                "Cannot start gh. Install GitHub CLI and sign in."
            ) from None
        try:
            data = json.loads(proc.stdout)
        except (ValueError, UnicodeError):
            data = None
        # Never surface raw stderr, response bodies or secrets to the caller.
        error = proc.stderr.lower()
        if any(
            token in error
            for token in (b"rate limit", b"rate_limit", b"http 429", b"abuse detection")
        ):
            raise RateLimit("GitHub API rate limit. Pause and check gh api rate_limit.")
        if (
            b"http 401" in error
            or b"auth login" in error
            or b"bad credentials" in error
        ):
            raise CollectionError("Check gh authentication for github.com.")
        if data is not None and (
            not proc.returncode
            or (
                query
                and isinstance(data, dict)
                and ("data" in data or "errors" in data)
            )
        ):
            return data
        if b"http 404" in error or b"http 403" in error:
            raise CollectionError("Public GitHub endpoint unavailable or forbidden.")
        if attempt < 2:
            time.sleep(2**attempt)
    raise CollectionError(
        "GitHub request failed. Check network and resume from checkpoint."
    )


def following(login):
    """REST preserves organization types even when the GraphQL connection omits them."""
    user = _login(login)
    result = []
    seen = set()
    page = 1
    while True:
        items = _request(f"users/{user}/following?per_page=100&page={page}")
        if not isinstance(items, list):
            raise CollectionError("Unexpected GitHub following response")
        for item in items:
            name = _login(item["login"])
            if name.casefold() in seen:
                raise CollectionError(
                    "Following changed during pagination. Retry the list."
                )
            seen.add(name.casefold())
            result.append((name, item["type"]))
        if len(items) < 100:
            return result
        page += 1


def _limit(value):
    if value:
        LIMIT.update(value)
        LIMIT["requests"] += 1
    if LIMIT["remaining"] is not None and LIMIT["remaining"] <= RESERVE:
        reset = LIMIT.get("resetAt")
        if reset and _stamp(reset) <= datetime.now(timezone.utc):
            LIMIT["remaining"] = None
        else:
            raise RateLimit(
                f"GraphQL reserve reached ({RESERVE}). Reset {reset or 'unknown'}."
            )


def _connection(name, first, after, attr, extra, body):
    cursor = (",after:" + json.dumps(after)) if after else ""
    return (
        f"{name}(first:{first}{cursor},{extra}orderBy:{{field:{attr},direction:DESC}})"
        + "{"
        + PAGE
        + body
        + "}"
    )


@dataclass
class _Account:
    login: str
    kind: str = ""
    cursors: dict = field(default_factory=lambda: {"repos": None, "stars": None})
    seen: dict = field(default_factory=lambda: {"repos": set(), "stars": set()})
    records: dict = field(default_factory=lambda: {"repos": [], "stars": []})
    ids: dict = field(default_factory=lambda: {"repos": set(), "stars": set()})
    last: dict = field(default_factory=dict)

    def query(self, recent, width):
        parts = ["__typename login "]
        for group, cursor in self.cursors.items():
            # Most second-hop accounts have no recent events. Keep their first
            # page small; use a wider page only on subsequent requests.
            first = 6 if recent and cursor is None else min(100, max(12, 600 // width))
            if group == "repos":
                parts.append(
                    _connection(
                        "repos:repositories",
                        first,
                        cursor,
                        "CREATED_AT",
                        "privacy:PUBLIC,isFork:false,ownerAffiliations:[OWNER],",
                        "nodes{" + FIELDS + "}",
                    )
                )
            else:
                parts.append(
                    "... on User{"
                    + _connection(
                        "stars:starredRepositories",
                        first,
                        cursor,
                        "STARRED_AT",
                        "",
                        "edges{starredAt node{" + FIELDS + "}}",
                    )
                    + "}"
                )
        return (
            "repositoryOwner(login:"
            + json.dumps(self.login)
            + "){"
            + " ".join(parts)
            + "}"
        )

    def append(self, obj, since):
        kind = obj["__typename"]
        if kind not in ("User", "Organization") or (self.kind and kind != self.kind):
            raise ValueError("Unstable account type")
        self.kind = kind
        if kind == "Organization":
            self.cursors.pop("stars", None)
        for group in list(self.cursors):
            starred = group == "stars"
            conn = obj[group]
            entries = conn["edges" if starred else "nodes"]
            page = conn["pageInfo"]
            if not isinstance(entries, list) or type(page["hasNextPage"]) is not bool:
                raise ValueError("Invalid connection")
            done = not page["hasNextPage"]
            for entry in entries:
                repo = entry["node"] if starred else entry
                stamp = entry["starredAt"] if starred else repo["createdAt"]
                timestamp = _stamp(stamp)
                if group in self.last and self.last[group] < timestamp:
                    raise ValueError("Unexpected time order")
                self.last[group] = timestamp
                if since and timestamp < since:
                    done = True
                    break
                # StarredRepo lacks a privacy argument. Apply a fail-closed
                # visibility filter before retaining metadata.
                if repo["isPrivate"] is not False or repo["visibility"] != "PUBLIC":
                    continue
                if (
                    not starred
                    and repo["nameWithOwner"].split("/")[0].casefold()
                    != obj["login"].casefold()
                ):
                    raise ValueError("Unexpected non-owned repository")
                if type(repo["databaseId"]) is not int:
                    raise ValueError("Repository databaseId missing")
                rid = str(repo["databaseId"])
                if rid in self.ids[group]:
                    raise ValueError("Page overlap")
                self.ids[group].add(rid)
                license_id = (repo.get("licenseInfo") or {}).get("spdxId")
                row = dict(
                    id=rid,
                    name=repo["nameWithOwner"],
                    description=repo["description"] or "",
                    language=(repo["primaryLanguage"] or {}).get("name") or "",
                    stars=repo["stargazerCount"],
                    created=repo["createdAt"],
                    fork=repo["isFork"],
                    archived=repo["isArchived"],
                    license="" if license_id in (None, "NOASSERTION") else license_id,
                )
                if starred:
                    row["starred"] = stamp
                self.records[group].append(row)
            if done:
                self.cursors.pop(group)
            else:
                cursor = page["endCursor"]
                if not cursor or not entries or cursor in self.seen[group]:
                    raise ValueError("Pagination did not advance")
                self.seen[group].add(cursor)
                self.cursors[group] = cursor


def _batch(states, since, attempt=0):
    _limit(None)
    aliases = {"a" + str(n): state for n, state in enumerate(states)}
    q = "query{" + " ".join(
        k + ":" + s.query(since is not None, len(states)) for k, s in aliases.items()
    )
    response = _request("graphql", q + " rateLimit{cost remaining resetAt}}")
    data = response.get("data") or {}
    _limit(data.get("rateLimit"))
    errors = {}
    all_bad = False
    for e in response.get("errors") or []:
        code = str(e.get("type", "")).upper()
        msg = str(e.get("message", "")).lower()
        if code == "RATE_LIMITED" or "rate limit" in msg or "secondary rate" in msg:
            raise RateLimit(
                "GitHub rate limit reached. Pause and check gh api rate_limit."
            )
        path = e.get("path") or []
        if not path or path[0] not in aliases:
            if (
                code in ("NOT_FOUND", "FORBIDDEN")
                or "resource" in msg
                or "timeout" in msg
                or "time out" in msg
            ):
                all_bad = True
                continue
            raise CollectionError(
                "GraphQL query rejected. Check schema and gh authorization."
            )
        errors[path[0]] = code
    if not data and not errors and not all_bad:
        raise CollectionError("Empty GraphQL response; not marking accounts complete.")
    retry = []
    for alias, state in aliases.items():
        if all_bad or alias in errors or data.get(alias) is None:
            if errors.get(alias) in {"NOT_FOUND", "FORBIDDEN"}:
                yield state, {"error": "Account unavailable or forbidden"}
            elif len(states) == 1 and attempt:
                yield state, {
                    "error": "Incomplete GraphQL response after isolated retry"
                }
            else:
                retry.append(state)
            continue
        try:
            state.append(data[alias], since)
        except (ValueError, KeyError, TypeError, AttributeError, IndexError):
            yield state, {
                "error": "Invalid or inconsistent page. Retry account from the beginning."
            }
            continue
        if state.cursors:
            yield state, None
        else:
            yield state, dict(kind=state.kind, **state.records)
    if retry:
        width = max(1, len(retry) // 2)
        for n in range(0, len(retry), width):
            yield from _batch(retry[n : n + width], since, attempt + 1)


def scan(logins, since=None, batch_size=20, repos_only=False):
    """Yield (login, result) in completion order, or a per-account error.

    since is an inclusive timestamp in UTC ISO format. Duplicated logins are
    merged without regard to case. Use LIMIT for the last GraphQL budget.
    repos_only skips all Star queries, leaving the output stars list empty.
    """
    if type(batch_size) != int or not 1 <= batch_size <= 50:
        raise ValueError("batch_size must be in 1..50")
    cutoff = _stamp(since) if since is not None else None
    queue = deque()
    seen = set()
    if isinstance(logins, str):
        logins = [logins]
    for login in logins:
        try:
            name = _login(login)
        except ValueError:
            yield login, {"error": "Invalid GitHub login"}
            continue
        if name.casefold() not in seen:
            state = _Account(name)
            if repos_only:
                state.cursors.pop("stars")
            queue.append(state)
            seen.add(name.casefold())
    while queue:
        states = [queue.popleft() for _ in range(min(batch_size, len(queue)))]
        for state, result in _batch(states, cutoff):
            if result is None:
                queue.append(state)
            else:
                yield state.login, result
