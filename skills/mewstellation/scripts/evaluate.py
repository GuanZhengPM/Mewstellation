#!/usr/bin/env python3
"""Offline, timestamped prospective and historical evaluation for Mewstellation.

Examples:
  evaluate.py freeze --discovery DISCOVERY --base GRAPH --baseline agent=agent.json --out frozen.json
  evaluate.py freeze --input custom.json --historical --out historical.json
  evaluate.py blind frozen.json --out pool.csv
  evaluate.py score frozen.json --feedback pool.csv --rater human --out review
  evaluate.py observe frozen.json --stars NEXT_GRAPH --observed-at UTC_ISO --out archive
  evaluate.py score frozen.json --stars archive --observed-at UTC_ISO --out audit

A custom input needs root, captured_at, known (personal projects), ordered systems,
and optionally seen (first-layer projects). External baselines need captured_at and
ordered rows. Rows use {id, name, theme?, description?, created?}. Prior snapshots
need an explicit historical declaration. Hashes guard integrity, not trusted time.
"""
import argparse
import csv
import hashlib
import itertools
import json
import math
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

VERSION = "mewstellation-eval/1"
UTC = timezone.utc
NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,38}/[a-zA-Z0-9_.-]{1,100}")
LOGIN = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,38}")
LABEL = re.compile(r"[a-zA-Z0-9_\-\u4e00-\u9fff]{1,60}")
TIMES = (
    "created",
    "created_at",
    "generated_at",
    "starred_utc",
    "latest",
    "created_utc",
    "starred",
    "starred_at",
    "at",
    "seed_at",
    "seed_starred",
    "as_of",
    "captured_at",
    "fetched_at",
    "scanned_at",
    "observed_at",
    "updated_at",
    "pushed_at",
)


def utc(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("请提供含时区的 ISO 时间")
    dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("时间必须注明 UTC 或偏移量")
    return dt.astimezone(UTC)


def stamp(dt):
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def now():
    return datetime.now(UTC)


def digest(data):
    return hashlib.sha256(
        json.dumps(
            data,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
    ).hexdigest()


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def table(path):
    with Path(path).open(encoding="utf-8-sig", newline="") as f:
        yield from csv.DictReader(f)


def save(path, content, exclusive=False):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not isinstance(content, str):
        content = (
            json.dumps(content, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        )
    with path.open("x" if exclusive else "w", encoding="utf8") as f:
        f.write(content)


def check_time(obj, cutoff):
    """Reject any declared feature or provenance timestamp from the future."""
    if isinstance(obj, dict):
        for key, v in obj.items():
            if (
                key in TIMES
                and v
                and not (key == "starred" and isinstance(v, bool))
                and utc(v) > cutoff
            ):
                raise ValueError("候选信息晚于预测时点，拒绝回测：" + key)
            if isinstance(v, (dict, list)):
                check_time(v, cutoff)
    elif isinstance(obj, list):
        for v in obj:
            check_time(v, cutoff)


def same_user(user, root):
    if not isinstance(user, str) or user.casefold() != root.casefold():
        raise ValueError("登录名、快照或标签所属账号不一致")


def sync_time(value, cutoff, max_age):
    when = utc(value)
    if when > cutoff or cutoff - when > timedelta(hours=max_age):
        raise ValueError("候选采集时刻不在本轮冻结区间：" + value)
    return stamp(when)


def repository(row):
    if isinstance(row, str):
        row = {"name": row}
    if not isinstance(row, dict):
        raise ValueError("需要包含 name 的项目对象或 owner/repo 全名")
    name = row.get("name") or row.get("repo") or row.get("full_name") or ""
    if not NAME.fullmatch(name) or name.split("/")[-1] in (".", ".."):
        raise ValueError("仓库需为 owner/repository")
    rid = str(row.get("id") or row.get("repo_id") or "")
    if (
        rid
        and rid.casefold() != name.casefold()
        and not re.fullmatch(r"[a-zA-Z0-9_=-]{1,100}", rid)
    ):
        raise ValueError("无效仓库 ID")
    if rid.casefold() == name.casefold():
        rid = ""
    return rid, name


def eligible(r):
    if not isinstance(r, dict):
        return True
    return (
        not any(
            str(r.get(k) or "").lower() in ("true", "1", "yes")
            for k in ("private", "fork", "archived")
        )
        and r.get("visibility", "public") == "public"
    )


def interleave(*args):
    """Interleave official lists while preserving the sequence in each list."""
    return [
        item
        for pair in itertools.zip_longest(*args)
        for item in pair
        if item is not None
    ]


def discovery(folder, base, cutoff, max_age):
    folder, base = Path(folder), Path(base)
    info = read(folder / "discovery.json")
    stats = info["stats"]
    meta = read(base / "scan.json")
    root = meta["root"]
    same_user(stats["root"], root)
    if not stats.get("baseline") or meta["id"] != stats["baseline"]:
        raise ValueError("关系网与推荐批次不一致")
    source_times = dict(stats.get("source_times", {}))
    if stats.get("generated_at"):
        sync_time(stats["generated_at"], cutoff, max_age)
    if meta.get("root_stars_complete") is False:
        raise ValueError("本人收藏覆盖不完整，需补齐后再冻结")
    if not source_times:
        raise ValueError("缺少数据源时间，无法冻结")
    for key in ("finished", "stars_as_of", "start"):
        if meta.get(key):
            source_times["base_" + key] = meta[key]
    for name in ("peers", "semantic"):
        file = folder / (name + ".json")
        if file.is_file():
            part = read(file)
            same_user(part["root"], root)
            if part.get("run") != meta["id"]:
                raise ValueError("数据源与图谱不同批次 " + name)
            source_times[name + "_snapshot"] = part["as_of"]
    hot = read(folder / "hot_snapshot.json")
    source_times["hot_snapshot"] = hot.get("finished") or hot["as_of"]
    for name, when in source_times.items():
        if when:
            sync_time(when, cutoff, max_age)
    missing = []
    personal = []
    people = []
    for row in table(base / "coverage.csv"):
        if row["role"] == "root":
            same_user(row["login"], root)
            if row["status"] != "ok":
                raise ValueError("无法验证本人的历史收藏")
            people.append(row["login"])
        if row["role"] == "followed" and (
            row["status"] != "ok"
            or row.get("refresh_status", "reused") not in ("refreshed", "reused")
        ):
            missing.append(row["login"])
    if not people:
        raise ValueError("账号记录缺失")
    seen = []
    for file in ("star_sources.csv", "ownership.csv"):
        for r in table(base / file):
            if r["role"] not in ("root", "followed"):
                continue
            if r["role"] == "root":
                same_user(r["actor"], root)
            t = r.get("starred_utc") or r.get("created_utc")
            if t and utc(t) > cutoff:
                raise ValueError("关系网含预测之后的数据")
            item = dict(id=r["repo_id"], name=r["repo"])
            if r["role"] == "root":
                personal.append(item)
            seen.append(item)
    all_rows = []
    with (folder / "evidence.jsonl").open(encoding="utf8") as f:
        for line in f:
            if not line.strip():
                continue
            r = json.loads(line)
            check_time(r, cutoff)
            if r.get("eligible", True):
                all_rows.append(r)
    if not all_rows:
        raise ValueError("五路可用候选为空")
    selected = [str(v["id"]) for v in info.get("picks", [])]
    pick_ids = [str(v) for v in stats.get("selected", selected)]
    if selected and selected != pick_ids:
        raise ValueError("推荐顺序与精选记录不匹配")
    index = {str(r["id"]): r for r in all_rows}
    if len(index) != len(all_rows) or any(x not in index for x in pick_ids):
        raise ValueError("精选记录与 evidence.jsonl 不一致")
    systems = {"five": [index[k] for k in pick_ids] + all_rows, "fusion": all_rows}
    for key in ("social", "owners", "peers", "semantic", "global"):
        route = [r for r in all_rows if key in r.get("ranks", {})]
        if route:
            systems[key] = sorted(route, key=lambda r: r["ranks"][key])
    for key in ("trending_daily", "trending_weekly", "new_7d", "new_30d"):
        values = [r for r in hot["rows"] if r.get("source") == key]
        if values:
            systems[key] = sorted(values, key=lambda r: int(r["rank"]))
    if "trending_daily" in systems and "trending_weekly" in systems:
        systems["trending"] = interleave(
            systems["trending_daily"], systems["trending_weekly"]
        )
    return dict(
        root=root,
        known=personal,
        seen=seen if not missing else None,
        systems=systems,
        provenance=dict(
            run=meta["id"],
            generated_at=stats.get("generated_at"),
            feedback_applied=stats.get("feedback", {}).get("active", 0),
            source_times=source_times,
            complete=stats.get("complete"),
            status=stats.get("source_status"),
            selected_count=len(pick_ids),
            first_accounts_missing=len(missing),
        ),
    )


def catalog(raw, cutoff):
    """Freeze an identity map using prediction-time inputs only."""
    known = raw.get("known")
    if not isinstance(known, list):
        raise ValueError("必须提交预测前本人已有仓库 known 列表，未知不可假定为空")
    seen = raw.get("seen")
    if seen is not None and not isinstance(seen, list):
        raise ValueError("seen 应为首层项目数组")
    systems = raw["systems"]
    if not systems or not isinstance(systems, dict):
        raise ValueError("systems 为空")
    for k, rows in systems.items():
        if not LABEL.fullmatch(k) or not isinstance(rows, list):
            raise ValueError("基线名称或候选序列不合法")
    aliases = {}

    def rows_of_all():
        return itertools.chain(known, seen or [], *systems.values())

    for row in rows_of_all():
        if not eligible(row):
            continue
        check_time(row, cutoff)
        rid, name = repository(row)
        for alias in [name] + (row.get("aliases", []) if isinstance(row, dict) else []):
            if rid:
                old = aliases.setdefault(alias.casefold(), rid)
                if rid != old:
                    raise ValueError("同名仓库在不同来源的 ID 冲突：" + alias)

    def identify(row):
        rid, name = repository(row)
        return rid or aliases.get(name.casefold()) or name.casefold()

    known_set = {identify(r) for r in known}
    visible = {identify(r) for r in seen} if seen is not None else None
    ordered = {}
    items = {}
    for label, rows in systems.items():
        unique = {}
        for r in rows:
            if not eligible(r):
                continue
            key = identify(r)
            rid, name = repository(r)
            if (
                key in known_set
                or name.split("/")[0].casefold() == raw["root"].casefold()
            ):
                continue
            unique[key] = None
            rec = items.setdefault(
                key,
                dict(
                    id=key,
                    name=name,
                    theme="",
                    description="",
                    novel=(key not in visible if visible is not None else None),
                ),
            )
            if isinstance(r, dict):
                if not rec["description"]:
                    rec["description"] = str(r.get("description") or "")[:1200]
                if not rec["theme"]:
                    rec["theme"] = str(r.get("theme") or "")[:100]
        if unique:
            ordered[label] = list(unique)
    if not ordered:
        raise ValueError("排除已知仓库、Fork 及归档后没有可比较项目")
    # The taxonomy is applied before any relevance label is available.
    # The optional adjacent classifier is the same one used by discovery.
    # Never import a same-named module from a user-supplied data directory.
    category = None
    if (Path(__file__).resolve().parent / "outside.py").is_file():
        import sys

        sibling = str(Path(__file__).resolve().parent)
        sys.path.insert(0, sibling)
        try:
            from outside import category
        finally:
            sys.path.pop(0)
    if category:
        for r in items.values():
            if not r["theme"] and r["description"]:
                r["theme"] = category(r)
    permitted = set(items) | known_set
    return dict(
        known=sorted(known_set),
        aliases={a: i for a, i in aliases.items() if i in permitted},
        items=items,
        systems=ordered,
        empty_systems=sorted(set(systems) - set(ordered)),
    )


def freeze(args):
    created = now()
    cutoff = created
    if (
        not 1 <= args.days <= 366
        or not 1 <= args.k <= 1000
        or not 0 < args.max_age_hours <= 720
    ):
        raise ValueError("检查 days、k、max-age-hours")
    if args.historical and not args.input:
        raise ValueError("当前发现结果不能倒填为历史预测，需提供历史冻结榜单")
    if args.input:
        raw = read(args.input)
        if args.historical:
            cutoff = utc(raw["captured_at"])
            if cutoff > created:
                raise ValueError("历史预测时间晚于登记时间")
        sync_time(raw["captured_at"], cutoff, args.max_age_hours)
        supplied = utc(raw["captured_at"])
        for rows in [
            raw.get("known", []),
            raw.get("seen", []),
            *raw["systems"].values(),
        ]:
            check_time(rows, supplied)
        raw["provenance"] = {
            "custom_captured_at": raw["captured_at"],
            "input_hash": digest(raw),
            "declaration": str(raw.get("declaration", ""))[:500],
        }
    else:
        if not args.base:
            raise ValueError("--discovery 需要 --base 对照账号和历史记录")
        raw = discovery(args.discovery, args.base, cutoff, args.max_age_hours)
    root = raw["root"]
    if not LOGIN.fullmatch(root):
        raise ValueError("无效账号")
    if args.user:
        same_user(args.user, root)
    baselines = {}
    for pair in args.baseline:
        label, sep, file = pair.partition("=")
        if not sep or not LABEL.fullmatch(label) or label in raw["systems"]:
            raise ValueError("--baseline 需使用独立的 NAME=FILE")
        external = read(file)
        if (
            external.get("sha256")
            and digest({k: v for k, v in external.items() if k != "sha256"})
            != external["sha256"]
        ):
            raise ValueError("外部榜单校验失败")
        if external.get("baseline") and external["baseline"] != raw["provenance"].get(
            "run"
        ):
            raise ValueError("精选榜单与当前报告批次不符")
        if external.get("baseline"):
            if external.get("generated_at") != raw["provenance"].get("generated_at"):
                raise ValueError("精选与原始推荐生成时间不符")
            allowed = {
                str(x["id"]): x["name"].casefold() for x in raw["systems"]["five"]
            }
            if any(
                allowed.get(str(item["id"])) != item["name"].casefold()
                for item in external["rows"]
            ):
                raise ValueError("精选含非本轮合格项目")
        if "root" in external:
            same_user(external["root"], root)
        moment = sync_time(external["captured_at"], cutoff, args.max_age_hours)
        check_time(external["rows"], utc(moment))
        baselines[label] = {
            "captured_at": moment,
            "hash": digest(external),
            "user_declared": bool(external.get("root")),
        }
        raw["systems"][label] = external["rows"]
    if args.only:
        selected = list(dict.fromkeys(item.strip() for item in args.only.split(",")))
        if set(selected) - raw["systems"].keys():
            raise ValueError("指定榜单不存在，可用榜单为 " + ", ".join(raw["systems"]))
        raw["systems"] = {name: raw["systems"][name] for name in selected}
        baselines = {k: v for k, v in baselines.items() if k in selected}
    prediction = catalog(raw, cutoff)
    payload = dict(
        format=VERSION,
        root=root,
        registered_at=stamp(created),
        cutoff=stamp(cutoff),
        end=stamp(cutoff + timedelta(days=args.days)),
        k=args.k,
        historical=args.historical,
        provenance=raw["provenance"],
        baselines=baselines,
        **prediction,
    )
    payload["sha256"] = digest(payload)
    save(args.out, payload, exclusive=True)
    return dict(
        snapshot=str(args.out),
        sha256=payload["sha256"],
        root=root,
        cutoff=payload["cutoff"],
        end=payload["end"],
        systems={k: len(v) for k, v in prediction["systems"].items()},
        empty=payload["empty_systems"],
    )


def load(path):
    snap = read(path)
    stored = snap.pop("sha256")
    if snap["format"] != VERSION or digest(snap) != stored:
        raise ValueError("快照版本不符或内容已被修改")
    snap["sha256"] = stored
    return snap


def top_pool(snap):
    return {rid for seq in snap["systems"].values() for rid in seq[: snap["k"]]}


def safe(value):
    text = " ".join(str(value).split())
    return "'" + text if text.startswith(("=", "-", "+", "@")) else text


def blind(path, out):
    snap = load(path)
    pool = sorted(top_pool(snap), key=lambda rid: digest([snap["sha256"], rid]))
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("x", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["snapshot", "id", "name", "url", "description", "grade", "at"])
        for rid in pool:
            item = snap["items"][rid]
            w.writerow(
                [
                    snap["sha256"],
                    rid,
                    item["name"],
                    "https://github.com/" + item["name"],
                    safe(item["description"]),
                    "",
                    "",
                ]
            )
    return dict(
        file=str(out),
        items=len(pool),
        rubric="隐藏来源与排名，非隐藏项目。填写 grade 0–3 和真实评分时间 at（带时区）。",
    )


def join_key(snap, r):
    rid, name = repository(r)
    alias = snap["aliases"].get(name.casefold())
    # An observed immutable ID takes precedence over display name. Without
    # historical IDs, names are strictly a fallback and cannot disambiguate reuse.
    if rid and (rid in snap["items"] or rid in snap["known"]):
        return rid, False
    if rid and alias and alias != rid:
        return rid, False
    if not alias and (
        name.casefold() in snap["items"] or name.casefold() in snap["known"]
    ):
        return name.casefold(), True
    return rid or alias or name.casefold(), not bool(rid)


def archive_files(path):
    if path.is_dir() and not (path / "star_sources.csv").exists():
        files = sorted(path.glob("stars-*.json"))
        if not files:
            raise ValueError("真值目录未找到 star_sources.csv 或已登记观察")
        return files
    return []


def labels(file, snap):
    path = Path(file)
    sources = archive_files(path)
    if sources:
        for source in sources:
            yield from labels(source, snap)
        return
    if path.is_dir():
        path = path / "star_sources.csv"
    if path.suffix.lower() == ".csv":
        yield from table(path)
    elif path.suffix.lower() == ".jsonl":
        with path.open(encoding="utf8") as f:
            for line in f:
                if line.strip():
                    yield json.loads(line)
    else:
        raw = read(path)
        if isinstance(raw, dict):
            if "root" in raw:
                same_user(raw["root"], snap["root"])
            if (
                raw.get("format") == "mewstellation-outcomes/1"
                or path.name.startswith("stars-")
                and "sha256" in raw
            ):
                checksum = raw.pop("sha256")
                if digest(raw) != checksum or raw.get("snapshot") != snap["sha256"]:
                    raise ValueError("真值记录被修改或与预测快照不符")
            raw = raw.get("rows", raw.get("stars", raw.get("feedback")))
        if not isinstance(raw, list):
            raise ValueError("标签 JSON 需要数组")
        yield from raw


def observation_end(file, root, declared):
    """A recycled star cache must never make an immature outcome window look final."""
    p = Path(file)
    archived = archive_files(p)
    if archived:
        return max(observation_end(f, root, declared) for f in archived)
    if p.is_dir():
        p = p / "star_sources.csv"
    if p.name == "star_sources.csv" and (p.parent / "scan.json").is_file():
        m = read(p.parent / "scan.json")
        same_user(m["root"], root)
        if m.get("root_stars_complete") is False:
            raise ValueError("本人收藏仅被部分读取，不能用作评测真值")
        if (p.parent / "coverage.csv").is_file():
            owner = [r for r in table(p.parent / "coverage.csv") if r["role"] == "root"]
            if len(owner) != 1 or owner[0]["status"] != "ok":
                raise ValueError("真值快照缺少已成功读取的本人账号")
            same_user(owner[0]["login"], root)
        # Completion of a multi-hour graph crawl is not the root Star read time.
        # A scan start is a conservative lower bound if an exact cache date is absent.
        when = m.get("stars_as_of") or m.get("root_stars_as_of") or m.get("start")
        if when:
            return min(utc(when), declared)
    if p.suffix.lower() == ".json":
        data = read(p)
        if isinstance(data, dict):
            when = (
                data.get("effective_through")
                or data.get("observed_at")
                or data.get("as_of")
            )
            if when:
                return min(utc(when), declared)
    return declared


def star_row(record, root):
    if record.get("role") and record["role"] != "root":
        return None
    for key in ("root", "actor"):
        if record.get(key):
            same_user(record[key], root)
    repo = record.get("repo")
    if isinstance(repo, dict):
        if (
            repo.get("private") is not False
            or repo.get("visibility", "public") != "public"
        ):
            return None
        record = dict(
            id=repo["id"], name=repo["full_name"], starred=record["starred_at"]
        )
    if (
        str(record.get("private", "")).lower() in ("true", "1")
        or record.get("visibility", "public") != "public"
    ):
        return None
    rid, name = repository(record)
    when = utc(
        record.get("starred_utc")
        or record.get("starred_at")
        or record.get("starred")
        or record.get("at")
    )
    return dict(id=rid, name=name, starred=stamp(when))


def observe(args):
    """Append an immutable, minimized outcome batch; never call the network."""
    snap = load(args.snapshot)
    if args.user:
        same_user(args.user, snap["root"])
    start, end = utc(snap["cutoff"]), utc(snap["end"])
    observed = utc(args.observed_at)
    if observed > now() or observed <= start:
        raise ValueError("真值采集时间应晚于预测时间且不晚于当前时间")
    through = observation_end(args.stars, snap["root"], observed)
    if through <= start:
        raise ValueError("Star 缓存不晚于预测时间，不能作为未来观察")
    rows = []
    for record in labels(args.stars, snap):
        item = star_row(record, snap["root"])
        if item is None:
            continue
        t = utc(item["starred"])
        if t > observed:
            raise ValueError("事件晚于声明的采集时刻")
        if start < t <= end:
            rows.append(item)
    out = args.out
    if out.exists() and any(out.iterdir()):
        if (out / "star_sources.csv").exists() or not list(out.glob("stars-*.json")):
            raise ValueError("请指定新的真值目录或已有的同批目录")
        for file in archive_files(out):
            if read(file).get("snapshot") != snap["sha256"]:
                raise ValueError("真值目录中存在其他预测批次")
    data = dict(
        format="mewstellation-outcomes/1",
        root=snap["root"],
        snapshot=snap["sha256"],
        observed_at=stamp(observed),
        effective_through=stamp(through),
        rows=rows,
    )
    data["sha256"] = digest(data)
    file = out / ("stars-" + observed.strftime("%Y%m%dT%H%M%S%fZ") + ".json")
    save(file, data, exclusive=True)
    return dict(
        archive=str(file),
        count=len(rows),
        effective_through=stamp(through),
        ready=through >= end,
        sha256=data["sha256"],
    )


def truth(snap, args):
    start, end = utc(snap["cutoff"]), utc(snap["end"])
    observed = utc(args.observed_at) if args.observed_at else now()
    if observed > now():
        raise ValueError("观察时刻不能晚于当前时间")
    if observed < start:
        raise ValueError("观察时刻早于预测")
    feedback = bool(args.feedback)
    if not feedback and not args.observed_at:
        raise ValueError("Star 评测必须声明实际采集时间 --observed-at")
    source = "feedback" if feedback else "stars"
    inputs = [args.feedback] if feedback else args.stars
    grades = {}
    counted = Counter()
    pool = top_pool(snap)
    existing = set(snap["known"])
    for file in inputs:
        for r in labels(file, snap):
            if not isinstance(r, dict):
                raise ValueError("标签记录不是 JSON 对象")
            if not feedback and r.get("role") and r["role"] != "root":
                counted["non_root"] += 1
                continue
            if r.get("root"):
                same_user(r["root"], snap["root"])
            if r.get("actor"):
                same_user(r["actor"], snap["root"])
            if r.get("snapshot") and r["snapshot"] != snap["sha256"]:
                raise ValueError("盲评文件与本轮快照不匹配")
            if not feedback:
                r = star_row(r, snap["root"])
                if r is None:
                    continue
            if feedback and r.get("grade") in ("", None):
                counted["unrated"] += 1
                continue
            if not feedback and (
                r.get("private") is True or r.get("visibility", "public") != "public"
            ):
                continue
            t = utc(
                r["at"]
                if feedback
                else r.get("starred_utc")
                or r.get("starred_at")
                or r.get("starred")
                or r.get("at")
            )
            if t > observed:
                raise ValueError("事件晚于声明的采集时刻")
            if t <= start or (not feedback and t > end):
                if feedback:
                    raise ValueError("盲评时间须晚于冻结时点")
                counted["outside_window"] += 1
                continue
            key, fallback = join_key(snap, r)
            counted["name_fallback"] += int(fallback)
            if feedback:
                if key not in pool:
                    raise ValueError("存在本轮盲池之外的打分")
                if repository(r)[1].casefold() != snap["items"][key]["name"].casefold():
                    raise ValueError("盲评分的项目名与冻结 ID 不匹配")
                if key in grades:
                    raise ValueError("同一项目被重复评分")
                if str(r["grade"]) not in {"0", "1", "2", "3"}:
                    raise ValueError("grade 只能是 0/1/2/3")
                grades[key] = int(r["grade"])
            else:
                if (
                    key in existing
                    or repository(r)[1].split("/")[0].casefold()
                    == snap["root"].casefold()
                ):
                    counted["already_known"] += 1
                    continue
                if key in grades:
                    counted["duplicate"] += 1
                grades[key] = 1
    missing = pool - set(grades) if feedback else set()
    watermark = (
        observed
        if feedback
        else max(observation_end(f, snap["root"], observed) for f in inputs)
    )
    ready = not missing if feedback else watermark >= end
    positives = sum(v > 0 for v in grades.values())
    if not ready:
        status = "待补齐盲评" if feedback else "等待观察窗口结束"
    elif not positives:
        status = "没有正例，召回与 NDCG 不可定义"
    else:
        status = "已获得有效标签"
    return grades, dict(
        source=source,
        rater=(args.rater or "unspecified") if feedback else "observed",
        observed_at=stamp(observed),
        effective_through=stamp(watermark),
        ready=ready,
        usable=ready and bool(positives),
        status=status,
        labeled=len(grades),
        positives=positives,
        missing=len(missing),
        blind_pool=len(pool),
        filtered=dict(counted),
        labels_sha256=digest(grades),
    )


def ratio(n, d):
    return round(n / d, 6) if d else None


def dcg(grades):
    return sum((2**g - 1) / math.log2(i + 2) for i, g in enumerate(grades))


def evaluate(snap, grades, info):
    k = snap["k"]
    positives = {key for key, v in grades.items() if v > 0}
    union = {rid for seq in snap["systems"].values() for rid in seq}
    ideal = dcg(sorted(grades.values(), reverse=True)[:k])
    metrics = {}
    for label, seq in snap["systems"].items():
        top = seq[:k]
        n = len(top)
        rs = [snap["items"][key] for key in top]
        themes = Counter(
            r["theme"]
            for r in rs
            if r["theme"] not in ("", "其他", "unknown", "Unknown")
        )
        total = sum(themes.values())
        different = total * (total - 1) - sum(m * (m - 1) for m in themes.values())
        novel = [r["novel"] for r in rs if r["novel"] is not None]
        hits = [rid for rid in top if rid in positives]
        valid = info["usable"]
        metrics[label] = dict(
            actual_k=n,
            candidates=len(seq),
            fill_at_k=ratio(n, k),
            candidate_share=ratio(len(seq), len(union)),
            novelty_at_k=ratio(sum(novel), len(novel)) if len(novel) == n else None,
            diversity_at_k=ratio(different, total * (total - 1)),
            theme_count=len(themes),
            theme_labeled=total,
            novelty_labeled=len(novel),
            hits=len(hits) if valid else None,
            hit_names=[snap["items"][rid]["name"] for rid in hits] if valid else [],
            recall_at_k=ratio(len(hits), len(positives)) if valid else None,
            ndcg_at_k=(
                ratio(dcg([grades.get(x, 0) for x in top]), ideal) if valid else None
            ),
            candidate_recall=(
                ratio(len(set(seq) & positives), len(positives))
                if valid and info["source"] == "stars"
                else None
            ),
        )
    return dict(
        root=snap["root"],
        snapshot=snap["sha256"],
        cutoff=snap["cutoff"],
        end=snap["end"],
        k=k,
        registered_at=snap["registered_at"],
        historical=snap["historical"],
        provenance=snap["provenance"],
        baselines=snap["baselines"],
        empty_systems=snap["empty_systems"],
        labels=info,
        candidate_union=len(union),
        metrics=metrics,
    )


def render(result):
    k = result["k"]

    def pct(v):
        return f"{v:.1%}" if v is not None else "—"

    def dec(v):
        return f"{v:.4f}" if v is not None else "—"

    info = result["labels"]
    rating = {
        "self": "本人自评",
        "human": "外部人工盲评",
        "model": "模型代理评审",
        "unspecified": "未声明评审者",
    }.get(info["rater"], "真实公开 Star")
    lines = [
        f"# Mewstellation · {result['root']} 推荐评测",
        "",
        f"评测依据为{rating}。{info['status']}。",
        "",
        f"冻结时点 {result['cutoff']}。登记时点 {result['registered_at']}。标签观察截止 {info['observed_at']}。",
        f"共同候选并集 {result['candidate_union']} 项。有效正例 {info['positives']} 项。",
    ]
    if info["effective_through"] != info["observed_at"]:
        lines.append(
            f"实际 Star 快照的保守覆盖截至 {info['effective_through']}，不能以整轮网络扫描完成时间延长窗口。"
        )
    if result["historical"]:
        lines.append(
            "这是声明式历史回放。脚本可核对显式时间，不能证明输入在当时已存在。不得将事后重建的关系图作为真实历史全链路效果。"
        )
    if result["provenance"].get("complete") is False:
        lines.append("本次采集存在未完成来源，仅比较已经冻结的部分榜单。")
    if info["source"] == "feedback":
        lines.append(
            f"各榜前 {k} 项去重后共 {info['blind_pool']} 项，缺少 {info['missing']} 项。打分大于零计为相关，NDCG 使用 2^grade − 1。人评与模型评审不代表真实未来收藏。"
        )
    else:
        lines.append(
            f"正例来自 ({result['cutoff']}, {result['end']}] 的本人公开 Star，排除本人拥有、冻结前已收藏和重复项。首次公开时间、曝光与取消收藏不可见。所有合格正例进入分母，包括候选以外的正例。"
        )
    lines += [
        "",
        f"| 排序 | 实际位数 / {k} | 候选数 | Recall@{k} | NDCG@{k} | 新颖性 | 跨主题多样性 | 已标主题 | 候选覆盖 | 候选正例召回 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for label, m in result["metrics"].items():
        lines.append(
            f"| {label} | {m['actual_k']} / {k} | {m['candidates']} | {pct(m['recall_at_k'])} | {dec(m['ndcg_at_k'])} | {pct(m['novelty_at_k'])} | {pct(m['diversity_at_k'])} | {m['theme_labeled']} / {m['actual_k']} | {pct(m['candidate_share'])} | {pct(m['candidate_recall'])} |"
        )
    if result["empty_systems"]:
        lines += ["", "无可用结果的榜单　" + "、".join(result["empty_systems"])]
    lines += [
        "",
        "## 口径",
        "",
        "- 所有榜单共用冻结时点、可推荐范围和目标 K。不足 K 的空位无收益，召回分母与理想 DCG 不缩小。未打满盲池或未来窗口尚未结束时不提供正式命中指标。",
        "- 新颖性是实际展示中未出现在冻结首层记录的比例。缺少首层基线时不计算。跨主题多样性是有明确标签的项目两两抽样时主题不同的比例。主题为启发式类别，少于两项可判定时不计算。",
        "- 候选覆盖是本榜去重候选数除以全部榜单候选并集大小。候选正例召回只在 Star 评测中计算，反映不限排序位次的召回上限。",
        "- 榜单长短和检索预算会影响覆盖率，比较时请一并核查来源状态与候选数。未附账号的外部标签和榜单按提供者声明归属。",
    ]
    if "run" in result["provenance"]:
        lines.append(
            "- five 先保留精选顺序再用合格融合候选补足。fusion 直接使用合格融合排序。trending 采用日榜、周榜按原始位次交替合并并去重。"
        )
    if info["filtered"].get("name_fallback"):
        lines.append(
            f"- {info['filtered']['name_fallback']} 条标签使用仓库全名回退匹配，改名或同名重建可能影响结果。"
        )
    lines.append("")
    return "\n".join(lines)


def score(args):
    snap = load(args.snapshot)
    if args.user:
        same_user(args.user, snap["root"])
    grades, info = truth(snap, args)
    result = evaluate(snap, grades, info)
    out = Path(args.out)
    save(out / "metrics.json", result)
    save(out / "evaluation.md", render(result))
    return result


def cli(argv=None):
    p = argparse.ArgumentParser(
        description="按预测时间登记榜单，冻结后用真实 Star 或独立反馈复核。"
    )
    modes = p.add_subparsers(dest="mode", required=True)
    s = modes.add_parser("freeze", help="登记当前候选，或导入带历史时间的冻结榜单")
    group = s.add_mutually_exclusive_group(required=True)
    group.add_argument("--discovery", type=Path, help="五路结果目录")
    group.add_argument("--input", type=Path, help="自定义冻结榜单与观察账号信息 JSON")
    s.add_argument("--base", type=Path, help="原始关系网目录")
    s.add_argument(
        "--historical",
        action="store_true",
        help="仅限自定义输入，按 captured_at 声明历史时点",
    )
    s.add_argument(
        "--baseline",
        action="append",
        default=[],
        help="外部 NAME=FILE，包含 captured_at 与 rows",
    )
    s.add_argument(
        "--max-age-hours",
        type=float,
        default=24,
        help="各数据源与预测最大时差，默认 24 小时",
    )
    s.add_argument("--only", help="冻结前限定榜单集合，例如 five,trending,agent")
    s.add_argument("--days", type=int, default=7)
    s.add_argument("--k", type=int, default=20)
    s.add_argument("--user")
    s.add_argument("--out", type=Path, required=True, help="不可覆盖的快照 JSON 文件")
    b = modes.add_parser("blind", help="按哈希顺序导出匿名榜单并集，不含路径与来源")
    b.add_argument("snapshot", type=Path)
    b.add_argument("--out", type=Path, required=True, help="不可覆盖的评分 CSV")
    obs = modes.add_parser("observe", help="逐次保存不可覆盖的真实 Star 标签，不联网")
    obs.add_argument("snapshot", type=Path)
    obs.add_argument("--user")
    obs.add_argument("--observed-at", required=True)
    obs.add_argument("--stars", required=True, type=Path)
    obs.add_argument("--out", type=Path, required=True, help="专属真值目录")
    v = modes.add_parser("score", help="在固定榜单上对照未来行为或盲评")
    v.add_argument("snapshot", type=Path)
    g = v.add_mutually_exclusive_group(required=True)
    g.add_argument(
        "--stars",
        action="append",
        type=Path,
        help="真实 Star CSV/JSON/JSONL，或原始关系网目录，可重复",
    )
    g.add_argument(
        "--feedback", type=Path, help="盲评 CSV/JSON/JSONL，须有 grade 和 at"
    )
    v.add_argument("--observed-at", help="实际采集时刻，必须带时区，Star 评测必填")
    v.add_argument("--user")
    v.add_argument("--rater", choices=["self", "human", "model"])
    v.add_argument("--out", type=Path, required=True, help="评测报告目录")
    a = p.parse_args(argv)
    try:
        if a.mode == "freeze":
            result = freeze(a)
        elif a.mode == "blind":
            result = blind(a.snapshot, a.out)
        elif a.mode == "observe":
            result = observe(a)
        else:
            result = score(a)
            print(render(result))
            return 0
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        OSError,
        OverflowError,
        csv.Error,
    ) as exc:
        p.error(str(exc))


if __name__ == "__main__":
    raise SystemExit(cli())
