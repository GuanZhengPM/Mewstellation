#!/usr/bin/env python3
"""Local-only preference ledger for Mewstellation (Python 3.9+).

A label on the same immutable repository ID corrects the previous one. Undo
restores its predecessor. Only explicit labels and explicitly imported, later
public Stars are observed. Missing feedback carries no negative meaning.
No GitHub calls, tokens, source snapshots or free-form reasons in ranked output.
"""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
import csv
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import sys

UTC = timezone.utc
ACTIONS = ("star", "interested", "skip", "dislike", "undo")
ALIASES = {
    "已收藏": "star",
    "收藏": "star",
    "感兴趣": "interested",
    "跳过": "skip",
    "不感兴趣": "dislike",
    "撤销": "undo",
    "not_interested": "dislike",
}
STRENGTH = {"star": 1.0, "interested": 0.75, "dislike": -1.0}
SKIP_DAYS = 7
HALF_LIFE = 90
MAX_SHIFT = 0.12
REPO = re.compile(r"[a-z0-9][a-z0-9-]{0,38}/[a-z0-9_.-]{1,100}", re.I | re.ASCII)


def _dt(value):
    dt = (
        value
        if isinstance(value, datetime)
        else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    )
    if dt.tzinfo is None:
        raise ValueError("请提供带时区的 ISO 时间，如 2026-06-01T00:00:00Z")
    return dt.astimezone(UTC)


def _iso(dt):
    return _dt(dt).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _now():
    return datetime.now(UTC)


def _account(root):
    if not isinstance(root, str) or not re.fullmatch(
        "[a-z0-9][a-z0-9-]{0,38}", root, re.I | re.ASCII
    ):
        raise ValueError("GitHub 账号格式不正确")
    return root.casefold()


def _path(root, state):
    folder = (
        Path(state).expanduser()
        if state is not None
        else Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
        / "mewstellation"
    )
    return folder / _account(root) / "feedback.sqlite3"


def _open(root, state, write=False):
    path = _path(root, state)
    if write:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
        os.close(fd)
        connection = sqlite3.connect(path, timeout=10)
    else:
        connection = sqlite3.connect(
            path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10
        )
    connection.row_factory = sqlite3.Row
    return connection


def _history(db, root, cutoff):
    return [
        dict(r)
        for r in db.execute(
            "SELECT * FROM labels WHERE account=? AND recorded_at < ? ORDER BY seq",
            (_account(root), _iso(cutoff)),
        )
    ]


def history(root, state=None, as_of=None):
    """Audit history includes private reasons. Keep it out of shared reports."""
    cutoff = _now() if as_of is None else _dt(as_of)
    if not _path(root, state).is_file():
        return []
    with closing(_open(root, state)) as db:
        return _history(db, root, cutoff)


def _stacks(events):
    stacks = defaultdict(list)
    for event in events:
        stack = stacks[event["repo_id"]]
        if event["action"] == "undo":
            if stack:
                stack.pop()
        else:
            stack.append(event)
    return stacks


def _project(row):
    rid = str(row["id"])
    if not rid.isdigit() or int(rid) <= 0 or not REPO.fullmatch(row["name"]):
        raise ValueError("缺少可验证的数字仓库 ID 或全名，请在完整报告中选择")
    return dict(
        repo_id=rid,
        name=row["name"],
        language=row.get("language") or "",
        theme=row.get("theme") or "",
    )


def _load(folder):
    report = json.loads((folder / "discovery.json").read_text(encoding="utf8"))
    stats = report["stats"]
    _account(stats["root"])
    return stats, report["picks"]


def _labels(folder, items):
    by_name = defaultdict(set)
    by_id = {}
    with (folder / "evidence.jsonl").open(encoding="utf8") as handle:
        for line in handle:
            if not line.strip():
                continue
            row = json.loads(line)
            rid = str(row["id"])
            by_id[rid] = row
            for name in [row["name"], *row.get("aliases", [])]:
                by_name[name.casefold()].add(rid)
    result = []
    for i, item in enumerate(items, 1):
        value = str(item.get("repo") or item.get("id") or "").strip()
        name = (
            re.sub(r"^https://github\.com/", "", value, flags=re.I)
            .rstrip("/")
            .casefold()
        )
        ids = {name} if name.isdigit() and name in by_id else by_name.get(name, set())
        action = str(item.get("action", "")).strip().casefold()
        action = ALIASES.get(action, action)
        if len(ids) != 1 or action not in ACTIONS:
            raise ValueError(
                f"第 {i} 条记录无效，请使用报告中的唯一仓库名或 ID 和合法动作"
            )
        reason = (item.get("reason") or "").strip()
        if len(reason) > 500:
            raise ValueError("理由最多 500 字")
        result.append(
            dict(
                _project(by_id[next(iter(ids))]),
                action=action,
                reason=reason,
                source="manual",
                observed_at="",
                source_run="",
            )
        )
    return result


def _sync(stats, picks, base, exposed_at=None):
    """Only import observed public Stars on the actual shortlist after exposure."""
    meta = json.loads((base / "scan.json").read_text(encoding="utf8"))
    root = _account(stats["root"])
    if root != _account(meta["root"]) or stats["baseline"] == meta["id"]:
        raise ValueError("请使用同一账号后续批次的本人公开 Star 数据")
    if not meta.get("complete"):
        raise ValueError("请使用完整的后续关系网报告")
    published = stats.get("generated_at")
    if not published and not exposed_at:
        raise ValueError("旧报告缺少生成时间，请用 --exposed-at 指定实际展示时间")
    lower = max(_dt(x) for x in (published, exposed_at) if x)
    if any(_dt(x) > lower for x in stats.get("source_times", {}).values() if x):
        raise ValueError("展示时间不得早于推荐所依赖的数据")
    upper = _dt(meta.get("stars_as_of") or meta["finished"])
    if upper <= lower or upper > _now():
        raise ValueError("后续 Star 快照必须晚于展示时间且不晚于当前时间")
    shown = {str(row["id"]): row for row in picks if str(row["id"]).isdigit()}
    found = {}
    with (base / "star_sources.csv").open(encoding="utf-8-sig", newline="") as f:
        for edge in csv.DictReader(f):
            rid = edge["repo_id"]
            if (
                rid not in shown
                or edge["role"] != "root"
                or _account(edge["actor"]) != root
            ):
                continue
            if edge["self_star"] != "False" or not edge["starred_utc"]:
                continue
            when = _dt(edge["starred_utc"])
            if lower < when <= upper:
                found[rid] = dict(
                    _project(shown[rid]),
                    action="star",
                    reason="",
                    source="public_star",
                    observed_at=_iso(when),
                    source_run=meta["id"],
                )
    return list(found.values()), _iso(lower)


def record(
    report,
    items=None,
    *,
    state=None,
    sync_stars=None,
    authorize_stars=False,
    exposed_at=None,
    shortlist=None,
):
    """Atomically apply corrections. No automatic Star import without authorization."""
    stats, picks = _load(Path(report))
    root = _account(stats["root"])
    if shortlist:
        import evaluate as ev

        selected = ev.read(shortlist)
        if (
            selected.pop("sha256") != ev.digest(selected)
            or _account(selected["root"]) != root
            or selected.get("baseline") != stats["baseline"]
            or selected.get("generated_at") != stats.get("generated_at")
        ):
            raise ValueError("精选文件与当前报告不符或内容被修改")
        stats = dict(stats, generated_at=selected["captured_at"])
        picks = selected["rows"]
    exposure = stats.get("generated_at") or ""
    if sync_stars is not None:
        if not authorize_stars or items is not None:
            raise ValueError(
                "导入后续公开 Star 需要明确的 --authorize-stars，同次不能混入手动反馈"
            )
        events, exposure = _sync(stats, picks, Path(sync_stars), exposed_at)
    else:
        if not items:
            raise ValueError("没有反馈记录")
        events = _labels(Path(report), items)
    if exposure and _dt(exposure) > _now():
        raise ValueError("推荐展示时间晚于当前时间")
    report_id = str(stats["baseline"])
    applied = []
    ignored = Counter()
    if events:
        with closing(_open(root, state, True)) as db, db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS labels(
              seq INTEGER PRIMARY KEY, account TEXT NOT NULL, repo_id TEXT NOT NULL,
              name TEXT NOT NULL, theme TEXT, language TEXT, action TEXT NOT NULL,
              reason TEXT NOT NULL, source TEXT NOT NULL, source_run TEXT,
              baseline TEXT NOT NULL, exposed_at TEXT, observed_at TEXT,
              recorded_at TEXT NOT NULL, supersedes INTEGER)"""
            )
            db.execute("BEGIN IMMEDIATE")
            current = _now()
            prior = _history(db, root, datetime.max.replace(tzinfo=UTC))
            stacks = _stacks(prior)
            imported = {
                (e["repo_id"], e["observed_at"])
                for e in prior
                if e["source"] == "public_star"
            }
            if prior and _dt(prior[-1]["recorded_at"]) > current:
                raise ValueError("本机时间早于上次记录，已停止写入")
            for e in events:
                key = e["repo_id"]
                stack = stacks[key]
                old = stack[-1] if stack else None
                if e["source"] == "public_star":
                    if (key, e["observed_at"]) in imported:
                        ignored["already_imported"] += 1
                        continue
                    if (
                        old
                        and old["source"] == "manual"
                        and (
                            old["action"] in ("dislike", "star")
                            or old["recorded_at"] >= e["observed_at"]
                        )
                    ):
                        ignored["manual_precedence"] += 1
                        continue
                elif e["action"] == "undo" and not old:
                    raise ValueError("该项目没有可撤销的反馈：" + e["name"])
                elif (
                    old
                    and old["action"] == e["action"]
                    and old["reason"] == e["reason"]
                    and old["source"] == e["source"]
                ):
                    ignored["unchanged"] += 1
                    continue
                e.update(
                    account=root,
                    baseline=report_id,
                    exposed_at=_iso(exposure) if exposure else "",
                    recorded_at=_iso(current),
                    supersedes=old["seq"] if old else None,
                )
                e["seq"] = db.execute(
                    """INSERT INTO labels
                    (account,repo_id,name,theme,language,action,reason,source,source_run,baseline,
                     exposed_at,observed_at,recorded_at,supersedes) VALUES
                    (:account,:repo_id,:name,:theme,:language,:action,:reason,:source,:source_run,:baseline,
                     :exposed_at,:observed_at,:recorded_at,:supersedes)""",
                    e,
                ).lastrowid
                if e["action"] == "undo":
                    stack.pop()
                else:
                    stack.append(e)
                applied.append(
                    dict(
                        seq=e["seq"],
                        repo=e["name"],
                        action=e["action"],
                        effective=stack[-1]["action"] if stack else None,
                    )
                )
    return dict(root=root, applied=len(applied), ignored=dict(ignored), events=applied)


def _attributes(row):
    for key in ("theme", "language"):
        value = (row.get(key) or "").strip()
        if value and value not in ("其他", "未知", "Unknown", "未注明"):
            yield key, value.casefold()


def rerank(ordered, root, state=None, as_of=None):
    """Return (ordered rows, aggregate audit stats). Apply before selecting slots.

    The caller must keep its independent source quotas and owner diversity.
    Explicit star/dislike suppress the exact ID, skip temporarily hides for
    seven days, interested lifts that item. Other projects receive an adjustment
    only after two independent publishers supply signals. At most 12% in either
    direction. Labels are visible only strictly after their local recording time.
    """
    cutoff = _now() if as_of is None else _dt(as_of)
    events = history(root, state, cutoff)
    stacks = _stacks(events)
    active = {k: v[-1] for k, v in stacks.items() if v}
    audit = dict(
        as_of=_iso(cutoff),
        events=len(events),
        active=len(active),
        adjusted=0,
        excluded=0,
        skip_days=SKIP_DAYS,
        max_shift=MAX_SHIFT,
        imported=sum(v["source"] == "public_star" for v in active.values()),
    )
    if not active:
        return ordered, audit
    groups = defaultdict(dict)
    for event in sorted(active.values(), key=lambda e: e["seq"]):
        if event["action"] not in STRENGTH:
            continue
        age = (cutoff - _dt(event["recorded_at"])).total_seconds() / 86400
        value = STRENGTH[event["action"]] * math.pow(0.5, age / HALF_LIFE)
        owner = event["name"].split("/")[0].casefold()
        for feature in _attributes(event):
            groups[feature][owner] = (value, event["seq"])
    result = []
    for original in ordered:
        p = dict(original)
        prior = active.get(str(p["id"]))
        reasons = []
        adjustment = 0
        excluded = False
        if prior:
            act = prior["action"]
            age = (cutoff - _dt(prior["recorded_at"])).total_seconds() / 86400
            excluded = act in ("star", "dislike") or (act == "skip" and age < SKIP_DAYS)
            if excluded or act == "interested":
                reasons.append(
                    dict(signal=act, seq=prior["seq"], source=prior["source"])
                )
            if act == "interested":
                adjustment = MAX_SHIFT * math.pow(0.5, age / HALF_LIFE)
        if not excluded and not adjustment and p["eligible"]:
            for feature in _attributes(p):
                votes = groups.get(feature, {})
                if len(votes) < 2:
                    continue
                weight = (
                    (0.10 if feature[0] == "theme" else 0.04)
                    * sum(x[0] for x in votes.values())
                    / (len(votes) + 3)
                )
                if abs(weight) < 0.0001:
                    continue
                adjustment += weight
                reasons.append(
                    dict(
                        signal=feature[0],
                        value=p[feature[0]],
                        publishers=len(votes),
                        delta=round(weight, 6),
                        sample_seq=[x[1] for x in list(votes.values())[-3:]],
                    )
                )
        adjustment = max(-MAX_SHIFT, min(MAX_SHIFT, adjustment))
        if excluded or adjustment:
            p["feedback"] = dict(
                base_score=p["score"],
                excluded=excluded,
                adjustment=round(adjustment, 6),
                reasons=reasons,
            )
            if excluded:
                p["eligible"] = False
                audit["excluded"] += 1
            else:
                p["score"] = round(p["score"] * (1 + adjustment), 8)
                audit["adjusted"] += 1
        result.append(p)
    result.sort(key=lambda p: (not p["eligible"], -p["score"]))
    return result, audit


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--report", type=Path, required=True, help="五路报告目录")
    p.add_argument("--state", type=Path, help="本地状态目录，和 graph_scan.py 相同")
    cmd = p.add_mutually_exclusive_group(required=True)
    cmd.add_argument("--repo", help="仓库名、GitHub URL 或数字 ID")
    cmd.add_argument(
        "--batch", type=Path, help="JSON 数组、JSONL 或 CSV，每项 repo,action,reason"
    )
    cmd.add_argument(
        "--sync-stars",
        type=Path,
        help="后续关系网报告目录，只导入已推荐仓库的本人公开 Star",
    )
    cmd.add_argument(
        "--history", action="store_true", help="查看自己的本地历史和理由，勿公开"
    )
    p.add_argument("--action", help="star（只记本地）、interested、skip、dislike、undo")
    p.add_argument("--reason", default="")
    p.add_argument("--authorize-stars", action="store_true")
    p.add_argument(
        "--shortlist", type=Path, help="实际展示的精选榜单 JSON，使用时以此替代自动精选"
    )
    p.add_argument("--exposed-at", help="旧报告的实际展示时间，需带时区")
    args = p.parse_args(argv)
    try:
        if bool(args.repo) != bool(args.action) or (args.reason and not args.repo):
            p.error("--repo 与 --action 配套使用，--reason 仅适用于单条")
        if (args.authorize_stars or args.exposed_at) and not args.sync_stars:
            p.error("--authorize-stars 和 --exposed-at 仅适用于 --sync-stars")
        items = None
        if args.history:
            stats, _ = _load(args.report)
            result = history(stats["root"], args.state)
        else:
            if args.repo:
                items = [dict(repo=args.repo, action=args.action, reason=args.reason)]
            if args.batch:
                path = args.batch
                with path.open(encoding="utf-8-sig", newline="") as f:
                    if path.suffix.lower() == ".csv":
                        items = list(csv.DictReader(f))
                    elif path.suffix.lower() == ".jsonl":
                        items = [json.loads(line) for line in f if line.strip()]
                    else:
                        items = json.load(f)
                if not isinstance(items, list):
                    raise ValueError("批量输入应是记录列表")
            result = record(
                args.report,
                items,
                state=args.state,
                sync_stars=args.sync_stars,
                authorize_stars=args.authorize_stars,
                exposed_at=args.exposed_at,
                shortlist=args.shortlist,
            )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (
        OSError,
        sqlite3.Error,
        ValueError,
        KeyError,
        AttributeError,
        TypeError,
        csv.Error,
    ) as exc:
        p.error(str(exc))


if __name__ == "__main__":
    sys.exit(main())
