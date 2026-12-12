"""Daily refresh on top of a read-only completed Mewstellation run.

The ordinary two-hop CLI retains its own state. Only this module writes to the
.daily-v1/ overlay. GitHub cursors are never reused between invocations.
A budget counts actual HTTP attempts including following pages and retries.
"""

from collections import Counter, deque
from itertools import islice
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import closing
from datetime import datetime, timezone, timedelta
from pathlib import Path
import csv
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import tempfile
from time import monotonic
import uuid

import analysis
import collector
import graph_scan

UTC = timezone.utc
PROGRESS_SECONDS = 30


def _iso(dt):
    return dt.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _time(value):
    return collector._stamp(value)


def _existing(path):
    return path.expanduser().resolve()


def _base(user, state, baseline):
    """Prefer the most recent completed full run, including an incomplete run's parent."""
    directory = _existing(Path(baseline)) if baseline else state / user.lower()
    if (
        not baseline
        and state.name.casefold() == user.casefold()
        and (state / "current.json").is_file()
    ):
        directory = state
    if (
        not (directory / "current.json").exists()
        and (directory / user.lower() / "current.json").is_file()
    ):
        directory = directory / user.lower()
    if (directory / "meta.json").is_file():
        path = directory
    elif (directory / "current.json").is_file():
        identifier = graph_scan.read(directory / "current.json")["id"]
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", identifier):
            raise ValueError("invalid full-run id")
        path = directory / identifier
    elif baseline:
        raise ValueError("未找到指定基线，请传账号目录或完整扫描批次目录")
    else:
        return None, None
    meta = graph_scan.read(path / "meta.json")
    if not meta.get("complete") and meta.get("previous"):
        key = meta["previous"]
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", key):
            raise ValueError("invalid previous run id")
        path = path.parent / key
        meta = graph_scan.read(path / "meta.json")
    if meta["root"].lower() != user.lower():
        raise ValueError("基线账号与目标账号不符")
    if not meta.get("complete"):
        if baseline:
            raise ValueError("指定的基线尚未完成")
        return None, None
    return path.resolve(), meta


def _encoded(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _cache(db, folder, meta):
    """Import once into overlay, transactionally. Never promote a partial import."""
    db.execute(
        "CREATE TABLE IF NOT EXISTS nodes (key TEXT PRIMARY KEY, datum TEXT NOT NULL)"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS notes (key TEXT PRIMARY KEY, datum TEXT NOT NULL)"
    )
    notes = {k: json.loads(v) for k, v in db.execute("SELECT key,datum FROM notes")}
    if meta and "base" not in notes:
        first = {meta["root"].casefold(), *(u.casefold() for u, _ in meta["following"])}

        def chunks():
            # Network workers are separate. At most 12 local gzip readers, with
            # bounded prefetch; Python <3.14 eagerly schedules a whole map().
            files = iter((folder / "accounts").glob("*.json.gz"))
            with ThreadPoolExecutor(max_workers=12) as pool:
                while True:
                    group = list(islice(files, 256))
                    if not group:
                        break
                    yield from pool.map(graph_scan.read, group)

        def imported():
            count = 0
            for raw in chunks():
                name = graph_scan.login(raw["login"])
                k = name.casefold()
                d = raw["data"]
                if "error" in d:
                    continue
                # Earlier runs sometimes reused an older first-hop Star cache.
                stamp = d.get("scanned_at") or meta["start"]
                if k in first and meta.get("stars_as_of"):
                    stamp = min(stamp, meta["stars_as_of"])
                yield k, _encoded(
                    dict(
                        login=name,
                        checked=stamp,
                        attempt=stamp,
                        scope="full" if k in first else meta["since"],
                        source="baseline",
                        data=d,
                    )
                )
                count += 1
            if "direct" in meta and count < meta["direct"]:
                raise ValueError("完整基线缺少账号文件")

        notes = dict(
            base=meta["id"], following=meta["following"], following_at=meta["start"]
        )
        with db:
            db.executemany("INSERT INTO nodes VALUES(?,?)", imported())
            db.executemany(
                "INSERT INTO notes VALUES(?,?)",
                [(k, _encoded(v)) for k, v in notes.items()],
            )
    nodes = {k: json.loads(v) for k, v in db.execute("SELECT key,datum FROM nodes")}
    return nodes, notes


class _Stopped(RuntimeError):
    pass


def _github(path, query):
    """One invocation, at most one API call; retries are handled by the scheduler."""
    cmd = ["gh", "api", "--hostname", "github.com", path]
    body = None
    if query is not None:
        cmd += ["--input", "-"]
        body = json.dumps({"query": query}).encode()
    try:
        proc = subprocess.run(cmd, input=body, capture_output=True, timeout=75)
    except OSError:
        raise _Stopped("GitHub CLI unavailable") from None
    except subprocess.TimeoutExpired:
        raise RuntimeError("GitHub timeout") from None
    msg = proc.stderr.lower()
    if any(
        x in msg
        for x in (b"rate limit", b"http 429", b"rate_limit", b"secondary limit")
    ):
        raise _Stopped("GitHub rate limit")
    if any(x in msg for x in (b"http 401", b"auth login", b"bad credentials")):
        raise _Stopped("GitHub authentication failed")
    try:
        value = json.loads(proc.stdout)
    except (TypeError, ValueError):
        raise RuntimeError("GitHub response unavailable") from None
    if proc.returncode and not (query and isinstance(value, dict) and "data" in value):
        raise RuntimeError("GitHub request rejected")
    return value


class _Meter:
    def __init__(self, budget, request):
        self.budget = budget
        self.request = request
        self.used = 0
        self.points = 0
        self.stop = ""
        self.failures = 0

    def allowed(self, ceiling=None):
        return (
            not self.stop
            and (self.budget is None or self.used < self.budget)
            and (ceiling is None or self.used < ceiling)
        )

    def result(self, fn):
        try:
            result = fn()
            self.failures = 0
            return result
        except _Stopped as exc:
            self.stop = str(exc)
        except (
            OSError,
            RuntimeError,
            ValueError,
            TypeError,
            subprocess.SubprocessError,
        ):
            self.failures += 1
            if self.failures >= 3 and not self.stop:
                self.stop = (
                    "GitHub transport interrupted; retry from saved account checkpoints"
                )
        return None


def _following(meter, user):
    names = {}
    page = 1
    while meter.allowed():
        meter.used += 1
        rows = meter.result(
            lambda: meter.request(
                f"users/{user}/following?per_page=100&page={page}", None
            )
        )
        if not isinstance(rows, list):
            return None
        for row in rows:
            try:
                name = graph_scan.login(row["login"])
                k = name.casefold()
                if k in names or row["type"] not in ("User", "Organization"):
                    return None
                names[k] = [name, row["type"]]
            except (TypeError, ValueError, KeyError, AttributeError):
                return None
        if len(rows) < 100:
            return list(names.values())
        page += 1
    return None  # A partial following list must never silently remove owners.


def _merge(prior, account, window):
    """Replace the proven slice only. Unknown older edges remain observations.

    If a page ends mid-second, we do not remove other records tied at the
    boundary. An exhausted connection is authoritative for the entire domain
    (the complete history for direct accounts, the window for secondary ones).
    """
    state = {"kind": account.kind}
    removed = {"repos": 0, "stars": 0}
    for group, attr in (("repos", "created"), ("stars", "starred")):
        seen = {str(r["id"]): r for r in account.records[group]}
        open_end = group in account.cursors
        fence = account.last.get(group)
        for item in prior.get(group, []):
            rid = str(item["id"])
            if rid in seen:
                continue
            if group == "repos" and item.get("fork"):
                continue
            t = _time(item[attr]) if item.get(attr) else None
            if window and (not t or t < window):
                continue
            if open_end and (not t or not fence or t <= fence):
                seen[rid] = item
            else:
                removed[group] += 1
        state[group] = list(seen.values())
    return state, removed


def _graph(group, quick):
    return (
        "query{"
        + " ".join(
            "a" + str(i) + ":" + s.query(quick, len(group)) for i, s in enumerate(group)
        )
        + " rateLimit{cost remaining resetAt}}"
    )


def _refresh(meter, queue, since, workers, width, ceiling, commit, tick=None):
    """Fair round-robin pages. Persist only whole accounts or explicit partials."""
    states = deque(collector._Account(name) for name in queue)
    in_flight = {}
    retries = deque()
    fast = meter.budget is not None

    def retry_or_fail(group, retry):
        if retry < 2 and not meter.stop:
            size = max(1, (len(group) + 1) // 2)
            for i in range(0, len(group), size):
                retries.append((group[i : i + size], retry + 1))
        else:
            for state in group:
                commit(state, "failed", "接口未返回完整数据")

    def receive(future, group, retry):
        raw = meter.result(future.result)
        if not raw or not isinstance(raw, dict):
            retry_or_fail(group, retry)
            return
        data = raw.get("data") or {}
        rate = data.get("rateLimit") or {}
        meter.points += rate.get("cost", 0)
        if rate.get("remaining", 9999) <= collector.RESERVE:
            meter.stop = "GraphQL reserve reached; reset " + str(
                rate.get("resetAt", "unknown")
            )
        corrupt = set()
        for err in raw.get("errors") or []:
            if (
                err.get("type") == "RATE_LIMITED"
                or "rate limit" in str(err.get("message", "")).lower()
            ):
                meter.stop = "GitHub rate limit"
            path = err.get("path") or []
            if not path:
                retry_or_fail(group, retry)
                return
            corrupt.add(path[0])
        failed = []
        for i, account in enumerate(group):
            key = "a" + str(i)
            obj = data.get(key)
            if not obj or key in corrupt:
                failed.append(account)
                continue
            try:
                if obj["login"].casefold() != account.login.casefold():
                    raise ValueError("account changed")
                account.append(obj, since)
            except (ValueError, KeyError, IndexError, AttributeError, TypeError):
                commit(account, "failed", "分页数据不一致")
                continue
            if not account.cursors:
                commit(account, "ok", "")
            elif fast:
                # A bounded scan retains proven changes and older tails explicitly.
                commit(account, "partial", "只核对最新页，早期记录未重新验证")
            else:
                states.append(account)
        if failed:
            retry_or_fail(failed, retry)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        while states or retries or in_flight:
            while (
                len(in_flight) < workers
                and meter.allowed(ceiling)
                and (states or retries)
            ):
                if retries:
                    group, retry = retries.popleft()
                else:
                    group = [states.popleft() for _ in range(min(width, len(states)))]
                    retry = 0
                query = _graph(group, fast or since is not None)
                meter.used += 1
                in_flight[pool.submit(meter.request, "graphql", query)] = (group, retry)
            if not in_flight:
                break
            # A progress heartbeat never cancels a request or limits scan duration.
            interval = PROGRESS_SECONDS if tick else None
            for future in wait(
                in_flight, timeout=interval, return_when=FIRST_COMPLETED
            ).done:
                receive(future, *in_flight.pop(future))
            if tick:
                tick()


def _scope_ok(rec, direct, cutoff):
    scope = rec.get("scope")
    return scope == "full" or (not direct and scope and _time(scope) <= cutoff)


def _freshness(rec, direct, cutoff, now, ttl, run_id):
    if not rec or "data" not in rec:
        return "missing"
    if rec.get("error"):
        return "failed_cached"
    if rec.get("partial"):
        return "partial"
    if not _scope_ok(rec, direct, cutoff):
        return "short_window"
    if rec.get("run") == run_id:
        return "refreshed"
    if not 0 <= (now - _time(rec["checked"])).total_seconds() < ttl:
        return "stale"
    return "reused"


def _collect(
    db, meta, nodes, notes, meter, started, ttl, workers, width, force, clock, progress
):
    root = meta["root"]
    since = _time(meta["since"])
    token = meta["id"]
    stamp = notes.get("following_at")
    fresh = bool(stamp) and 0 <= (started - _time(stamp)).total_seconds() < ttl
    relation = "reused" if fresh else ("stale" if stamp else "missing")
    if (force or not fresh) and meter.allowed():
        if progress:
            progress("Fetching the following list")
        result = _following(meter, root)
        if result is not None:
            relation = "refreshed"
            updates = dict(following=result, following_at=_iso(clock()))
            notes.update(updates)
            with db:
                db.executemany(
                    "INSERT OR REPLACE INTO notes VALUES(?,?)",
                    [(k, _encoded(v)) for k, v in updates.items()],
                )
        else:
            relation = "failed_cached" if stamp else "missing"
    following = notes.get("following", [])
    if progress:
        progress(
            f"Following list {relation} · {len(following)} accounts · {meter.used} graph requests"
        )
    first = graph_scan.direct_names(root, [u for u, k in following])
    keys = {u.lower() for u in first}
    outcomes = Counter()
    changes = []

    def commit(account, status, reason):
        key = account.login.lower()
        old = nodes.get(key, {})
        direct = key in keys
        at = _iso(clock())
        if status == "failed":
            item = dict(old, login=account.login, error=reason, attempt=at, run=token)
        else:
            old_data = old.get("data", {})
            data, removed = _merge(old_data, account, None if direct else since)
            data["scanned_at"] = at
            item = dict(
                login=account.login,
                run=token,
                checked=at,
                attempt=at,
                data=data,
                scope="full" if direct else meta["since"],
                source="daily",
                partial=status == "partial",
                note=reason,
            )
            if status == "partial":
                item["tail_as_of"] = old.get("tail_as_of") or old.get("checked", "")
            outcomes["removed_stars"] += removed["stars"]
            outcomes["removed_repos"] += removed["repos"]
            old_ids = {
                str(r["id"]): r.get("starred") for r in old_data.get("stars", [])
            }
            for r in account.records["stars"]:
                if (
                    r.get("starred") != old_ids.get(str(r["id"]))
                    and _time(r["starred"]) >= since
                ):
                    changes.append(
                        dict(
                            actor=account.login,
                            id=str(r["id"]),
                            name=r["name"],
                            at=r["starred"],
                        )
                    )
        outcomes[status] += 1
        nodes[key] = item
        with db:
            db.execute(
                "INSERT OR REPLACE INTO nodes VALUES(?,?)", (key, _encoded(item))
            )

    def due(names, direct):
        items = []
        for i, name in enumerate(names):
            rec = nodes.get(name.lower(), {})
            state = _freshness(rec, direct, since, started, ttl, token)
            if not force and state == "reused":
                continue
            if (
                not force
                and meter.budget is not None
                and state == "partial"
                and _scope_ok(rec, direct, since)
                and 0 <= (started - _time(rec["checked"])).total_seconds() < ttl
            ):
                # Re-reading the same first page cannot verify older records.
                # Keep it explicitly partial until expiry or an unlimited run.
                continue
            # New additions first, then oldest attempt. With a bounded budget
            # even failed and partial actors rotate rather than starving others.
            items.append((rec.get("attempt", ""), i, name))
        return [name for _, _, name in sorted(items)]

    def stage(label, names, queue, direct, ceiling=None):
        # Report account state after the per-account SQLite transactions commit.
        # A long pagination chain can use many requests without a completed account.
        last = 0

        def tick(event="running"):
            nonlocal last
            now = monotonic()
            if event == "running" and now - last < PROGRESS_SECONDS:
                return
            last = now
            counts = Counter()
            for name in names:
                rec = nodes.get(name.lower(), {})
                state = _freshness(rec, direct, since, started, ttl, token)
                if force and event != "finished" and state == "reused":
                    state = "queued"
                counts[state] += 1
            pending = len(names) - counts["refreshed"] - counts["reused"]
            progress(
                f"{label} {event} · {len(names)} accounts · {counts['reused']} reused · "
                f"{counts['refreshed']} refreshed · {pending} pending "
                f"({counts['partial']} partial) · {meter.used} graph requests"
            )

        if progress:
            tick("started")
        if queue:
            _refresh(
                meter,
                queue,
                None if direct else since,
                workers,
                width,
                ceiling,
                commit,
                tick if progress else None,
            )
        if progress:
            tick("finished")

    direct_order = due(first, True)
    if root in direct_order:
        direct_order.remove(root)
        direct_order.insert(0, root)
    # Reserve a share for owners if a seed graph is already available.
    ceiling = None
    if meter.budget and any(
        nodes.get(k, {}).get("data", {}).get("stars") for k in keys
    ):
        room = meter.budget - meter.used
        ceiling = meter.budget - max(0, room // 3)
    stage("Account and following", first, direct_order, True, ceiling)
    direct_data = {
        u: nodes[u.lower()]["data"] for u in first if "data" in nodes.get(u.lower(), {})
    }
    owners = graph_scan.owners(root, first, direct_data)
    secondary = [u for u in owners if u.lower() not in keys]
    stage(
        "Additional owners",
        secondary,
        due(secondary, False) if meter.allowed() else [],
        False,
    )
    meta.update(following=following, direct=len(first), owners=len(owners))
    meta["daily"].update(
        following_status=relation,
        following_checked=notes.get("following_at"),
        changes=dict(outcomes),
        new_observed_stars=len(changes),
    )
    return first, owners, changes


def _report(folder, meta, nodes, first, owners, meter, started, ttl, changes):
    cutoff = _time(meta["since"])
    token = meta["id"]
    first_keys = {u.lower() for u in first}
    owner_keys = {u.lower() for u in owners}
    names = first + [u for u in owners if u.lower() not in first_keys]
    data = {}
    missing = failed = 0
    counts = Counter()
    fresh_by_role = Counter()
    freshness = {}
    last_checks = []
    for user in names:
        key = user.lower()
        rec = nodes.get(key, {})
        is_first = key in first_keys
        state = _freshness(rec, is_first, cutoff, started, ttl, token)
        freshness[key] = state
        counts[state] += 1
        if state in ("refreshed", "reused"):
            fresh_by_role["direct" if is_first else "secondary"] += 1
            if key in owner_keys:
                fresh_by_role["owners"] += 1
        if "data" in rec:
            data[user] = rec["data"]
            last_checks.append(rec["checked"])
        else:
            missing += 1
            if rec.get("error"):
                failed += 1
                data[user] = {"error": rec["error"]}
    available = {u.lower() for u, info in data.items() if "error" not in info}
    follow_ok = meta["daily"]["following_status"] in {"refreshed", "reused"}
    pending = len(names) - counts["refreshed"] - counts["reused"]
    complete = follow_ok and not pending and not meter.stop
    meta.update(
        direct_ok=len(first_keys & available),
        owners_ok=len(owner_keys & available),
        pending=missing,
        failures=failed,
        complete=complete,
        stop=meter.stop,
    )
    personal = nodes.get(meta["root"].lower(), {})
    meta["stars_as_of"] = personal.get("tail_as_of") or personal.get("checked")
    meta["root_stars_complete"] = freshness[meta["root"].lower()] in (
        "reused",
        "refreshed",
    )
    stats = meta["daily"]
    stats.update(
        requests=meter.used,
        graphql_points=meter.points,
        fresh_direct=fresh_by_role["direct"],
        fresh_owners=fresh_by_role["owners"],
        fresh_secondary=fresh_by_role["secondary"],
        accounts=len(names),
        refresh_pending=pending,
        status=dict(counts),
        oldest_checked=min(last_checks, default=None),
        newest_checked=max(last_checks, default=None),
        updated_in_run=counts["refreshed"] + counts["partial"],
        budget_exhausted=meter.budget is not None
        and meter.used >= meter.budget
        and (pending > 0 or not follow_ok),
    )
    if not meta["stop"] and stats["budget_exhausted"]:
        meta["stop"] = "request_budget"
    stats["checked_age_at_start_seconds"] = (
        max(0, int((started - _time(stats["oldest_checked"])).total_seconds()))
        if stats["oldest_checked"]
        else None
    )
    stats["status_scope"] = (
        "refresh_status per account; daily.refresh_pending excludes membership. A full refresh may revisit cached older stars, while a partial refresh only invalidates absent records strictly newer than the last fetched timestamp."
    )
    if meta["root"].lower() not in available:
        raise ValueError(
            "未获得本人账号数据，请检查账号、网络和每日预算后重试。"
            + (meta["stop"] or "")
        )
    analysis.analyze(meta["root"], first[1:], data, meta["since"], None, folder)
    meta["owner_activity"] = graph_scan.owner_events(
        data, meta["root"], first[1:], meta["since"], folder
    )
    with (folder / "freshness.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(
            [
                "login",
                "layer",
                "refresh_status",
                "source",
                "checked_utc",
                "last_attempt_utc",
                "scope",
                "unverified_tail_as_of",
                "note",
            ]
        )
        for u in names:
            k = u.lower()
            rec = nodes.get(k, {})
            w.writerow(
                [
                    u,
                    "direct" if k in first_keys else "owner",
                    freshness[k],
                    rec.get("source", ""),
                    rec.get("checked", ""),
                    rec.get("attempt", ""),
                    rec.get("scope", ""),
                    rec.get("tail_as_of", ""),
                    rec.get("error") or rec.get("note", ""),
                ]
            )
    # Keep all old columns while explicitly distinguishing coverage from freshness.
    path = folder / "coverage.csv"
    with path.open(encoding="utf-8-sig", newline="") as f:
        coverage = list(csv.reader(f))
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(coverage[0] + ["refresh_status", "checked_utc"])
        for row in coverage[1:]:
            k = row[0].lower()
            w.writerow(
                row + [freshness.get(k, "missing"), nodes.get(k, {}).get("checked", "")]
            )
    # Stable cache identity for downstream discovery inputs even if a new
    # daily report timestamp and its run id change. Include ownership and
    # the full project metadata, not just counts that can collide.
    fingerprint = hashlib.sha256()
    fingerprint.update(
        _encoded([meta["root"].lower(), meta["following"], meta["complete"]]).encode()
    )
    for name in ("projects.csv", "star_sources.csv", "ownership.csv"):
        with (folder / name).open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                fingerprint.update(block)
    stats["network_fingerprint"] = fingerprint.hexdigest()
    report = folder / "summary.md"
    preface = [
        "> 每日增量 · "
        + ("在 TTL 范围内覆盖完整" if complete else "**覆盖不全，请勿视为完整扫描**"),
        f"> 关注名单 {stats['following_status']}。首层数据在有效期内 {stats['fresh_direct']}/{len(first)}，所有者 {stats['fresh_owners']}/{len(owners)}（含与首层重叠的账号）。",
        f"> 本轮完整刷新 {counts['refreshed']}，有效复用 {counts['reused']}，局部更新 {counts['partial']}，需要补查 {pending}。实际请求 {meter.used}，TTL {ttl} 秒。",
        "> 本报告按最近一次观测汇总。Star 可能在未复查期间被取消。短窗口、过期、缺失和未覆盖的旧记录请查 freshness.csv；下文成功数仅代表有可用数据。",
        f"> 已核验范围内不再出现的 Star {stats['changes'].get('removed_stars',0)} 条。消失不一定代表主动取消，可能涉及权限变化或仓库删除。",
        "",
    ]
    report.write_text(
        "\n".join(preface) + "\n" + report.read_text(encoding="utf-8"), encoding="utf-8"
    )
    graph_scan.write(
        folder / "daily_changes.json",
        {
            "run": token,
            "newly_observed_stars": changes,
            "note": "Compared to each account's last observation. A first observation is not proof of a new star since the previous report.",
        },
    )
    rec = graph_scan.read(folder / "recommendations.json")
    rec.update(daily=stats, complete=complete)
    graph_scan.write(folder / "recommendations.json", rec)
    graph_scan.write(folder / "scan.json", meta)


def run(
    user,
    state,
    out,
    days=7,
    ttl=86400,
    budget=None,
    workers=3,
    *,
    force=False,
    baseline=None,
    batch_size=20,
    since=None,
    now=None,
    request=None,
    progress=None,
):
    """Generate network evidence without modifying a complete baseline.

    Pass the full CLI's --state root. Set baseline to an existing account or
    run directory to use external, read-only input. Cache TTL is in seconds.
    No request budget means complete pagination for every missing, stale, or
    insufficiently covered account. A numeric budget enables one recent page
    per connection; zero is offline. Freshness and missing records are separate.
    now is an optional UTC string or datetime for deterministic offline fixtures.
    request(path, graph_query_or_none) must perform at most one request.
    progress(message) optionally receives stage updates and checkpoint status.
    """
    if type(days) != int or not 1 <= days <= 3650:
        raise ValueError("days must be 1..3650")
    if type(ttl) != int or ttl < 0:
        raise ValueError("ttl must be non-negative seconds")
    if budget is not None and (type(budget) != int or budget < 0):
        raise ValueError("budget must be non-negative or None")
    if type(workers) != int or not 1 <= workers <= 3:
        raise ValueError("workers must be 1..3")
    if type(batch_size) != int or not 1 <= batch_size <= 40:
        raise ValueError("batch_size must be 1..40")
    user = graph_scan.login(user)
    if now is None:
        clock = lambda: datetime.now(UTC)
    else:
        frozen = _time(now) if isinstance(now, str) else now
        if frozen.tzinfo is None:
            raise ValueError("now requires timezone")
        clock = lambda: frozen.astimezone(UTC)
    started = clock()
    cutoff = _time(graph_scan.instant(since)) if since else started - timedelta(days=days)
    if cutoff > started:
        raise ValueError("since cannot be in the future")
    out = _existing(Path(out))
    state = _existing(Path(state))
    directory, seed = _base(user, state, baseline)
    base_id = seed["id"] if seed else None
    signature = hashlib.sha256(_encoded((str(directory), seed)).encode()).hexdigest()[
        :20
    ]
    cache = state / ".daily-v1" / user.lower() / signature
    if directory and (
        directory == out or directory in out.parents or directory in cache.parents
    ):
        raise ValueError("每日输出和缓存不得写入完整基线批次")
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    meter = _Meter(budget, request or _github)
    token = "daily-" + uuid.uuid4().hex[:16]
    meta = dict(
        id=token,
        root=user,
        start=_iso(started),
        since=_iso(cutoff),
        days=None if since else days,
        previous=base_id,
        mode="daily",
        daily=dict(
            baseline=base_id,
            ttl_seconds=ttl,
            budget=budget,
            forced=bool(force),
            policy=(
                "all_due" if budget is None else "offline" if budget == 0 else "bounded"
            ),
            meaning="complete = current membership and all required accounts observed within TTL, with full relevant paging. pending counts missing accounts only; daily.refresh_pending also includes stale and partial accounts.",
        ),
    )
    if progress:
        progress("Opening graph cache · each completed account is saved locally")
    with closing(sqlite3.connect(cache / "overlay.sqlite", timeout=20)) as db:
        nodes, notes = _cache(db, directory, seed)
        first, owners, changes = _collect(
            db,
            meta,
            nodes,
            notes,
            meter,
            started,
            ttl,
            workers,
            batch_size,
            force,
            clock,
            progress,
        )
    meta["finished"] = _iso(clock())
    if progress:
        if "data" not in nodes.get(user.lower(), {}):
            reason = meter.stop or (
                "request_budget"
                if budget is not None and meter.used >= budget
                else "root unavailable"
            )
            progress(
                f"No report yet ({reason}) · {meter.used} graph requests. "
                "Resume with the same state and baseline without --budget or --force-refresh "
                "once access is available."
            )
        else:
            progress("Writing graph reports")
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(dir=out) as tmp:
        staging = Path(tmp)
        _report(staging, meta, nodes, first, owners, meter, started, ttl, changes)
        for f in sorted(staging.iterdir(), key=lambda path: path.name == "scan.json"):
            os.replace(f, out / f.name)
    if progress:
        stats = meta["daily"]
        counts = stats["status"]
        progress(
            f"Graph saved · {stats['accounts']} accounts · {counts.get('reused', 0)} reused · "
            f"{counts.get('refreshed', 0)} refreshed · {stats['refresh_pending']} pending · "
            f"{meter.used} graph requests"
        )
        if not meta["complete"]:
            reason = meta.get("stop") or (
                "partial pages" if counts.get("partial") else "incomplete account data"
            )
            progress(
                f"Incomplete graph ({reason}) · following list {stats['following_status']}. "
                "Check freshness.csv. Resume with the same state and baseline "
                "without --budget or --force-refresh once access is available."
            )
    return meta
