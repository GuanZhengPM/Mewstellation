#!/usr/bin/env python3
"""Scan a two-hop public GitHub graph, preserving checkpoints between invocations."""
import argparse
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import gzip
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

UTC = timezone.utc


def instant(value):
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def now():
    return instant(datetime.now(UTC).isoformat())


def login(value):
    name = (
        re.sub(r"^https?://(?:www\.)?github\.com/", "", value.strip(), flags=re.I)
        .lstrip("@")
        .rstrip("/")
    )
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,38}", name):
        raise ValueError("请提供 GitHub 用户名或个人主页链接")
    return name


def identify():
    p = subprocess.run(
        ["gh", "api", "--hostname", "github.com", "user", "--jq", ".login"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if p.returncode:
        raise ValueError("无法确定当前用户，请明确传入用户名并检查 gh auth status")
    return login(p.stdout)


def read(file):
    if file.suffix == ".gz":
        with gzip.open(file, "rt", encoding="utf-8") as stream:
            return json.load(stream)
    return json.loads(file.read_text(encoding="utf-8"))


def write(file, data):
    file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    body = json.dumps(
        data, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode()
    if file.suffix == ".gz":
        body = gzip.compress(body, compresslevel=3)
    with tempfile.NamedTemporaryFile(dir=file.parent, delete=False) as f:
        f.write(body)
    os.replace(f.name, file)


def direct_names(root, following):
    mapping = {root.casefold(): root}
    for name in following:
        mapping.setdefault(login(name).casefold(), name)
    return list(mapping.values())


def owners(root, following, data):
    # Scan every distinct owner once. The order only determines what is ready
    # first if a user stops the run before it is complete.
    stats = {}
    by_login = {k.casefold(): v for k, v in data.items()}
    for person in direct_names(root, following):
        for row in by_login.get(person.casefold(), {}).get("stars", []):
            name = login(row["name"].split("/")[0])
            entry = stats.setdefault(name.casefold(), [name, False, set(), "", set()])
            entry[1] |= person.casefold() == root.casefold()
            entry[2].add(person.casefold())
            entry[3] = max(entry[3], row["starred"])
            entry[4].add(row["id"])
    ordered = sorted(
        stats.values(),
        key=lambda e: (e[1], len(e[2]), e[3], len(e[4]), e[0]),
        reverse=True,
    )
    return [s[0] for s in ordered]


def init(args, state, root, api):
    current = state / "current.json"
    if current.exists():
        current_run = state / read(current)["id"]
        meta = read(current_run / "meta.json")
        if args.report_only or (not args.fresh and not meta.get("complete")):
            if not args.report_only and (args.since or args.days or args.since_last):
                same = (
                    (args.since and instant(args.since) == meta["since"])
                    or (args.days == meta.get("days") and args.days)
                    or (args.since_last and meta.get("since_last"))
                )
                if not same:
                    raise ValueError(
                        "当前任务尚未完成。去掉日期参数可续查；使用 --fresh 开启新窗口。"
                    )
            return current_run, meta
    else:
        meta = {}
        if args.report_only:
            raise ValueError("没有可读取的运行记录")
    previous = meta.get("id") if meta.get("complete") else meta.get("previous")
    if args.since_last and not previous:
        raise ValueError("还没有完整基线，请先完成首次扫描。")
    when = now()
    period = args.days or 7
    if args.since_last:
        old = read(state / previous / "meta.json")
        start = min(old["start"], old.get("stars_as_of", old["start"]))
    else:
        start = (
            instant(args.since)
            if args.since
            else instant((datetime.now(UTC) - timedelta(days=period)).isoformat())
        )
    if start > when:
        raise ValueError("起始日期不能晚于当前时间")
    following = api.following(root)
    dest = Path(tempfile.mkdtemp(prefix="scan-", dir=state))
    meta = dict(
        id=dest.name,
        root=root,
        start=when,
        since=start,
        days=None if args.since or args.since_last else period,
        since_last=args.since_last,
        previous=previous,
        following=following,
        complete=False,
    )
    write(dest / "meta.json", meta)
    write(current, {"id": dest.name})
    return dest, meta


def account_path(folder, name):
    return folder / "accounts" / (login(name).lower() + ".json.gz")


def load_run(folder):
    data = {}
    for f in (folder / "accounts").glob("*.json.gz"):
        saved = read(f)
        data[saved["login"]] = saved["data"]
    return data


def batched(api, names, opts, workers):
    """Keep only a bounded number of graph queries in flight and commit results
    on the main thread. Stop queuing work at the first transport/budget signal."""
    from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED

    if workers == 1 or len(names) <= opts["batch_size"]:
        yield from api.scan(names, **opts)
        return
    width = opts["batch_size"]
    chunks = iter(names[i : i + width] for i in range(0, len(names), width))

    def consume(group):
        finished = []
        try:
            finished.extend(api.scan(group, **opts))
            return finished, None
        except (api.RateLimit, api.CollectionError) as exc:
            return finished, exc

    with ThreadPoolExecutor(max_workers=workers) as pool:
        jobs = {
            pool.submit(consume, next(chunks))
            for _ in range(min(workers, (len(names) + width - 1) // width))
        }
        stop = None
        while jobs:
            for task in wait(jobs, return_when=FIRST_COMPLETED).done:
                jobs.remove(task)
                records, error = task.result()
                yield from records
                stop = stop or error
            while not stop and len(jobs) < workers:
                group = next(chunks, None)
                if not group:
                    break
                jobs.add(pool.submit(consume, group))
        if stop:
            raise stop


def scan(meta, folder, args, api):
    root = meta["root"]
    following = [u for u, k in meta["following"]]
    data = load_run(folder)
    first = direct_names(root, following)
    first_keys = {u.casefold() for u in first}
    errors = {}
    reason = ""

    def collect(names, since=None, preloaded=None):
        nonlocal reason
        if not names or reason:
            return
        expected = {u.casefold(): u for u in names}
        try:
            opts = dict(since=since, batch_size=args.batch_size)
            if preloaded is not None:
                opts["repos_only"] = True
            for user, account in batched(api, names, opts, args.workers):
                name = expected[user.casefold()]
                if "error" in account:
                    errors[name] = dict(error=str(account["error"])[:180])
                    continue
                if preloaded is not None:
                    account["stars"] = preloaded[name.casefold()]["stars"]
                account["scanned_at"] = now()
                data[name] = account
                write(account_path(folder, name), {"login": name, "data": account})
                if len(data) % 100 == 0 or len(data) == len(first):
                    print(f"已保存 {len(data)} 个账号", file=sys.stderr, flush=True)
        except (api.RateLimit, api.CollectionError) as exc:
            reason = str(exc)[:250]
        except KeyboardInterrupt:
            reason = "已中断，可继续"

    if not args.report_only:
        missing = [u for u in first if u not in data]
        if args.stars_cache and missing:
            seed = read(args.stars_cache)
            preloaded = {login(k).casefold(): v for k, v in seed["accounts"].items()}
            stamp = instant(seed["as_of"])
            for entry in preloaded.values():
                for item in entry["stars"]:
                    if (
                        item.get("private")
                        or item.get("visibility", "public").lower() != "public"
                    ):
                        raise ValueError("缓存中有非公开项目，拒绝导入")
                    if not item.get("starred") or not item.get("id"):
                        raise ValueError("缓存缺少 starred 或 id")
            if stamp > meta["start"] or stamp < meta["since"]:
                raise ValueError("Star 快照必须处于当前观察窗口内")
            if meta.get("stars_as_of", stamp) != stamp:
                raise ValueError("请保持同一批次的 Star 快照时间一致")
            meta["stars_as_of"] = stamp
            write(folder / "meta.json", meta)
            matching = [u for u in missing if u.casefold() in preloaded]
            collect(matching, preloaded=preloaded)
            missing = [u for u in missing if u not in matching]
        collect(missing)
    all_owners = owners(root, following, data)
    complete_logins = {u.casefold() for u in data}
    todo = [
        u
        for u in all_owners
        if u.casefold() not in first_keys and u.casefold() not in complete_logins
    ]
    if not args.report_only:
        collect(todo[: args.limit], meta["since"])
    pending = [u for u in first if u not in data] + [u for u in todo if u not in data]
    complete_logins = {u.casefold() for u in data}
    meta.update(
        direct=len(first),
        direct_ok=sum(u in data for u in first),
        owners=len(all_owners),
        owners_ok=sum(u.casefold() in complete_logins for u in all_owners),
        pending=len(pending),
        complete=not pending,
    )
    if not args.report_only:
        if meta["complete"]:
            meta["finished"] = now()
        meta["stop"] = reason
        meta["failures"] = len(errors)
        write(folder / "pending.json", {"remaining": pending, "errors": errors})
        write(folder / "meta.json", meta)
    elif (folder / "pending.json").exists():
        errors = read(folder / "pending.json")["errors"]
    for login_key in errors:
        if login_key not in data:
            data[login_key] = errors[login_key]
    return data


def owner_events(data, root, following, since, out):
    """One row per recent event. Keep a single reproducible bridge to each owner."""
    from analysis import _csv, _time, _key

    paths = defaultdict(list)
    direct = direct_names(root, following)
    first = {u.casefold() for u in direct}
    accounts = {k.casefold(): v for k, v in data.items()}
    for actor in direct:
        for r in accounts.get(actor.casefold(), {}).get("stars", []):
            key = r["name"].split("/")[0].casefold()
            paths[key].append(
                (
                    actor.casefold() != key,
                    actor.casefold() == root.casefold(),
                    _time(r.get("starred")),
                    actor,
                    r["name"],
                    str(r["id"]),
                )
            )
    events = []
    tally = {}
    for owner, links in paths.items():
        info = accounts.get(owner, {})
        if not info or "error" in info:
            continue
        name = next(iter(links))[4].split("/")[0]
        links.sort(reverse=True)
        for group, field, action in [
            ("repos", "created", "created"),
            ("stars", "starred", "starred"),
        ]:
            seen = set()
            for r in info.get(group, []):
                if group == "repos" and r.get("fork"):
                    continue
                stamp = _time(r.get(field))
                rid = str(r["id"])
                if not stamp or _key(stamp) < _key(since) or rid in seen:
                    continue
                seen.add(rid)
                via = next((b for b in links if b[-1] != rid and b[0]), links[0])
                creator = r["name"].split("/")[0].casefold()
                events.append(
                    (
                        stamp,
                        action,
                        name,
                        info["kind"],
                        "https://github.com/" + name,
                        r["name"],
                        rid,
                        "https://github.com/" + r["name"],
                        r.get("license") or "",
                        via[3],
                        via[4],
                        "https://github.com/" + via[4],
                        via[2],
                        len(links),
                        owner in first,
                        owner == creator and group == "stars",
                        not via[0],
                        rid == via[5],
                        bool(r.get("archived")),
                        bool(r.get("fork")),
                    )
                )
                tally.setdefault(action, set()).add(rid)
    with _csv(
        out,
        "owner_events.csv",
        "utc action owner kind owner_url project id url license via seed seed_url seed_starred_utc paths also_first self_star seed_self_star same_as_seed archived fork",
    ) as emit:
        for row in sorted(events, reverse=True):
            emit(*row)
    return dict(
        events=len(events),
        unique_created=len(tally.get("created", set())),
        unique_starred=len(tally.get("starred", set())),
        seed_repos=len({p[-1] for li in paths.values() for p in li}),
    )


def delta(folder, meta, data, out):
    """Time-stamped changes for accounts covered in both runs."""
    from analysis import _time, _key

    prev = meta.get("previous")
    if not prev:
        return None
    parent = folder.parent / prev
    old = read(parent / "meta.json")
    prior = {old["root"].casefold(), *(u.casefold() for u, k in old["following"])}
    changes = []
    comparable = 0
    for user, d in data.items():
        path = account_path(parent, user)
        if not path.exists() or "error" in d:
            continue
        comparable += 1
        before = read(path)["data"]
        for category, field in [("repos", "created"), ("stars", "starred")]:
            seen = {str(r["id"]): r.get(field, "") for r in before[category]}
            for r in d[category]:
                if category == "repos" and r["fork"]:
                    continue
                stamp = _time(r.get(field, ""))
                if not stamp or _key(stamp) < _key(meta["since"]):
                    continue
                if user.casefold() not in prior and _key(stamp) < _key(old["since"]):
                    continue
                if str(r["id"]) not in seen or (
                    category == "stars"
                    and _key(stamp) > _key(_time(seen[str(r["id"])]))
                ):
                    changes.append(
                        dict(
                            account=user,
                            kind=category,
                            name=r["name"],
                            date=stamp,
                            url="https://github.com/" + r["name"],
                        )
                    )
    changes.sort(key=lambda x: _key(x["date"]), reverse=True)
    write(
        out / "changes.json",
        dict(baseline=old["start"], comparable=comparable, events=changes),
    )
    return dict(baseline=old["start"], comparable=comparable, count=len(changes))


def main(argv=None, api=None):
    parser = argparse.ArgumentParser(
        description="GitHub 公开项目、Star 与两跳作者活动分析"
    )
    parser.add_argument(
        "user", nargs="?", help="GitHub 账号或主页 URL，省略则使用 gh 当前账号"
    )
    parser.add_argument(
        "--state",
        type=Path,
        default=Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
        / "mewstellation",
    )
    parser.add_argument("--out", type=Path, required=True)
    dates = parser.add_mutually_exclusive_group()
    dates.add_argument("--days", type=int)
    dates.add_argument("--since")
    dates.add_argument("--since-last", action="store_true")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--fresh", action="store_true", help="开始新窗口，不续查旧任务")
    modes.add_argument(
        "--report-only",
        action="store_true",
        help="不请求 GitHub，只基于本地生成报告；请显式传账号",
    )
    parser.add_argument(
        "--limit", type=int, help="本次最多新增扫描的二跳账号数，不传则全量；0 只建一跳"
    )
    parser.add_argument(
        "--workers", type=int, choices=[1, 2, 3], default=2, help="并发查询批数"
    )
    parser.add_argument("--batch-size", type=int, default=20)
    parser.add_argument(
        "--stars-cache", type=Path, help="复用带时间和来源的首层公开 Star 缓存"
    )
    args = parser.parse_args(argv)
    if args.days is not None and not 1 <= args.days <= 3650:
        parser.error("days 应为 1 至 3650")
    if args.limit is not None and args.limit < 0:
        parser.error("limit 不可为负")
    if not 1 <= args.batch_size <= 40:
        parser.error("batch-size 应为 1 至 40")
    if args.report_only and not args.user:
        parser.error("离线读取需要指定账号")
    if api is None:
        import collector as api
    try:
        user = login(args.user or identify())
        state = args.state.expanduser() / user.lower()
        state.mkdir(parents=True, mode=0o700, exist_ok=True)
        folder, meta = init(args, state, user, api)
        data = scan(meta, folder, args, api)
        args.out.mkdir(parents=True, exist_ok=True)
        write(args.out / "scan.json", meta)
        if not meta["direct_ok"]:
            raise ValueError(
                meta.get("stop") or "首层账号未成功读取，请检查登录和配额后继续。"
            )
        from analysis import analyze

        analyze(
            meta["root"],
            [u for u, k in meta["following"]],
            data,
            meta["since"],
            None,
            args.out,
        )
        following = [u for u, k in meta["following"]]
        metrics = owner_events(data, meta["root"], following, meta["since"], args.out)
        write(args.out / "scan.json", {**meta, "owner_activity": metrics})
        diff = delta(folder, meta, data, args.out)
        extra = [
            "",
            "## 所有者动态全表",
            "",
            f"首层共 {metrics['seed_repos']:,} 个不同 Star 仓库。在已扫描的所有者中，近期新建 {metrics['unique_created']:,} 个不同公开非 Fork 项目，近期 Star {metrics['unique_starred']:,} 个不同项目。",
            "见 owner_events.csv。这里包含同时属于关注圈的所有者，也保留单独标记的自收藏；精选分组将同一项目只展示一次。来源路径只表示如何发现该作者，不代表行为因果。",
        ]
        if meta.get("stars_as_of"):
            extra.append(
                "首层使用已有 Star 快照，快照起点 " + meta["stars_as_of"] + "。"
            )
        if not meta["complete"]:
            extra.append(
                "本次覆盖不完整，还有 "
                + str(meta["pending"])
                + " 个账号待处理。请复用相同状态目录继续。"
            )
        if diff:
            extra.append(
                f"与上个完整批次可比较的账号 {diff['comparable']} 个，观察期内新增记录 {diff['count']} 条。详见 changes.json。"
            )
        with (args.out / "summary.md").open("a", encoding="utf-8") as f:
            f.write("\n".join(extra) + "\n")
        if not diff and (args.out / "changes.json").is_file():
            write(
                args.out / "changes.json", dict(baseline=None, comparable=0, events=[])
            )
        print(
            json.dumps(
                dict(
                    run=meta["id"],
                    direct=[meta["direct_ok"], meta["direct"]],
                    owners=[meta["owners_ok"], meta["owners"]],
                    pending=meta["pending"],
                    complete=meta["complete"],
                    stop=meta.get("stop", ""),
                    since=meta["since"],
                    diff=diff,
                    report=str(args.out / "summary.md"),
                ),
                ensure_ascii=False,
            )
        )
        return 0 if meta["complete"] else 3
    except (
        ValueError,
        OSError,
        RuntimeError,
        KeyError,
        TypeError,
        subprocess.SubprocessError,
    ) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    sys.exit(main())
