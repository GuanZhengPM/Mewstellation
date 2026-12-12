"""Offline analysis of the public two-hop GitHub graph. No network or auth."""

import csv
import json
import heapq
import re
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


def _time(value):
    if not value:
        return ""
    try:
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if not t.tzinfo:
            t = t.replace(tzinfo=timezone.utc)
        return (
            t.astimezone(timezone.utc)
            .isoformat(timespec="microseconds")
            .replace("+00:00", "Z")
            .replace(".000000Z", "Z")
        )
    except (ValueError, TypeError, OverflowError):
        return ""


def _key(t):
    # Pad a whole second to compare correctly with fractional seconds.
    return (t[:-1] + ".000000Z") if len(t) == 20 else t


def _url(name):
    return "https://github.com/" + name


def _md(s):
    s = re.sub(r"[\x00-\x1f\x7f]+", " ", str(s)).strip()
    return re.sub(r"([\\`*_<>\[\]()#!|])", r"\\\1", s)


def _cell(value):
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


@contextmanager
def _csv(out, name, columns):
    with (out / name).open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(columns.split())
        yield lambda *row: w.writerow([_cell(x) for x in row])


def _top(counter):
    return dict(sorted(counter.items(), key=lambda x: (-x[1], x[0]))[:8])


def analyze(root, following, data, since, previous, out):
    """Build normalized evidence tables. previous is reserved for caller-side diffs."""
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    since = _time(since)
    if not since:
        raise ValueError("since must be an ISO date or timestamp")
    cutoff = _key(since)

    def fresh(t):
        return _key(t) >= cutoff

    following = [u[0] if isinstance(u, (tuple, list)) else u for u in following]
    names = {k.lower(): k for k in data}
    names.update({u.lower(): u for u in following})
    me = root.lower()
    names[me] = root
    follow = set(u.lower() for u in following) - {me}
    first = follow | {me}
    accounts = {u.lower(): v for u, v in data.items()}

    def ok(u):
        return u in accounts and "error" not in accounts[u]

    def kind(u):
        return accounts.get(u, {}).get("kind", "Unknown")

    # Each unique actor-repo edge is stored once. An owner path can be reused
    # for thousands of projects without materializing a Cartesian product.
    # A reused Star snapshot may not carry repository creation time or SPDX.
    # Index authoritative owner records first, independently of traversal order.
    metadata = {}
    for actor, info in accounts.items():
        if ok(actor):
            for r in info.get("repos", []):
                metadata[str(r["id"])] = r
    projects = {}
    owns = defaultdict(set)
    starred = defaultdict(dict)
    actor_counts = defaultdict(Counter)
    seeds = defaultdict(list)
    groups = defaultdict(set)
    languages = defaultdict(Counter)
    for actor in sorted(accounts, key=lambda u: (u not in first, u)):
        if not ok(actor):
            continue
        info = accounts[actor]
        for source in ("repos", "stars"):
            seen = set()
            for r in info.get(source, []):
                if source == "repos" and r.get("fork"):
                    continue
                if actor not in first and not fresh(
                    _time(r.get("created" if source == "repos" else "starred"))
                ):
                    continue
                rid = str(r["id"])
                if rid in seen:
                    continue
                seen.add(rid)
                meta = metadata.get(rid, r)
                name = meta.get("name") or r["name"]
                if not re.fullmatch(r"[\w.-]+/[\w.-]+", name):
                    raise ValueError("Invalid owner/repository name")
                owner = name.split("/")[0]
                key = owner.lower()
                names.setdefault(key, owner)
                if rid not in projects:
                    spdx = meta.get("license") or r.get("license") or ""
                    projects[rid] = dict(
                        id=rid,
                        name=name,
                        url=_url(name),
                        owner=owner,
                        language=meta.get("language") or r.get("language") or "",
                        stars=int(meta.get("stars", r.get("stars")) or 0),
                        created=_time(meta.get("created") or r.get("created")),
                        fork=bool(meta.get("fork", r.get("fork"))),
                        archived=bool(meta.get("archived", r.get("archived"))),
                        license=spdx,
                        license_known=spdx.upper()
                        not in ("", "NOASSERTION", "NONE", "OTHER"),
                        description=meta.get("description")
                        or r.get("description")
                        or "",
                    )
                p = projects[rid]
                if not p["created"] and r.get("created"):
                    p["created"] = _time(r["created"])
                if not p["license_known"] and (r.get("license") or "").upper() not in (
                    "",
                    "NOASSERTION",
                    "NONE",
                    "OTHER",
                ):
                    p["license"] = r["license"]
                    p["license_known"] = True
                counter = actor_counts[actor]
                if source == "repos":
                    owns[rid].add(actor)
                    counter["repos"] += 1
                    counter["unknown_created"] += int(not p["created"])
                    if fresh(p["created"]):
                        counter["new_repos"] += 1
                    if actor in first:
                        group = "self" if actor == me else "following"
                        groups[group].add(rid)
                        languages[group][p["language"] or "未标注"] += 1
                else:
                    t = _time(r.get("starred"))
                    starred[rid][actor] = t
                    counter["stars"] += 1
                    counter["unknown_starred"] += int(not t)
                    counter["new_stars"] += int(fresh(t))
                    if actor in first:
                        group = "self" if actor == me else "following"
                        groups[group + "_stars"].add(rid)
                        languages[group + "_stars"][p["language"] or "未标注"] += 1
                        # Even a fork is valid evidence for reaching its owner.
                        seeds[key].append((actor, rid, t, key != actor))
    owners = set(seeds)
    eligible = set()
    best = {}
    alt = {}
    with _csv(
        out,
        "owner_paths.csv",
        "owner owner_kind owner_url via via_url via_relation seed_id seed_repo seed_url starred_utc seed_fork self_star valid_path",
    ) as emit:
        for owner in sorted(owners):
            paths = seeds[owner]
            for via, rid, t, valid in paths:
                p = projects[rid]
                emit(
                    names[owner],
                    kind(owner),
                    _url(names[owner]),
                    names[via],
                    _url(names[via]),
                    "root" if via == me else "followed",
                    rid,
                    p["name"],
                    p["url"],
                    t,
                    p["fork"],
                    not valid,
                    valid,
                )
            valid = [z for z in paths if z[3]]
            if valid:
                eligible.add(owner)

                def priority(z):
                    return (_key(z[2]), z[0] == me, z[1])

                best[owner] = max(valid, key=priority)
                alt[owner] = max(
                    (z for z in valid if z[1] != best[owner][1]),
                    key=priority,
                    default=best[owner],
                )
    secondary = eligible - first
    coverage = {}

    def scope(u):
        return "root" if u == me else "followed" if u in follow else "owner"

    with _csv(
        out,
        "coverage.csv",
        "login kind profile role is_seed_owner scope status original_repos observed_stars recent_original_repos recent_stars seed_paths error",
    ) as emit:
        for u in sorted(first | owners | set(accounts)):
            c = actor_counts[u]
            status = "ok" if ok(u) else "error" if u in accounts else "not_scanned"
            detail = str(accounts.get(u, {}).get("error", ""))
            detail = re.sub(
                r"(?i)(gh[pousr]_[\w-]+|github_pat_[\w-]+|bearer\s+\S+)",
                "[redacted]",
                detail,
            )
            emit(
                names[u],
                kind(u),
                _url(names[u]),
                scope(u),
                u in owners,
                "full" if u in first else "since",
                status,
                *(
                    [
                        c["repos"],
                        c["stars"],
                        "" if c["unknown_created"] else c["new_repos"],
                        "" if c["unknown_starred"] else c["new_stars"],
                    ]
                    if ok(u)
                    else [""] * 4
                ),
                len(seeds.get(u, [])),
                detail[:300],
            )
    for key, actors in [("root", {me}), ("following", follow), ("owners", owners)]:
        coverage[key] = dict(
            total=len(actors),
            ok=sum(ok(a) for a in actors),
            errors=sum(a in accounts and not ok(a) for a in actors),
            not_scanned=sum(a not in accounts for a in actors),
            organizations=sum(kind(a) == "Organization" for a in actors),
            users=sum(kind(a) == "User" for a in actors),
        )
    coverage.update(
        unique_projects=len(projects),
        star_edges=sum(map(len, starred.values())),
        owner_paths=sum(map(len, seeds.values())),
        owners_also_first=len(owners & first),
    )
    profile = {
        k: dict(projects=len(groups[k]), languages=_top(languages[k]))
        for k in ("self", "self_stars", "following", "following_stars")
    }
    for k, item in profile.items():

        def relevance(rid):
            p = projects[rid]
            times = starred.get(rid, {})
            if k == "self_stars":
                primary = _key(times.get(me, ""))
            elif k == "following_stars":
                primary = sum(
                    actor in follow and actor != p["owner"].lower() for actor in times
                )
            else:
                primary = p["stars"]
            return (not p["archived"], not p["fork"], primary, p["stars"], p["name"])

        selected = heapq.nlargest(6, groups[k], key=relevance)
        item["examples"] = [
            {**projects[rid], "owner_kind": kind(projects[rid]["owner"].lower())}
            for rid in selected
        ]
    labels = {
        "follow_created": "关注账号新建",
        "owner_created": "Star 来源仓库的所有者新建",
        "owner_starred": "这些所有者新收藏",
        "network": "关注圈的其他收藏",
    }
    buckets = {k: [] for k in labels}

    def path(actor, action, p, t, indirect=False):
        u = names[actor]
        parts = [root]
        evidence = dict(
            actor=u, kind=kind(actor), actor_url=_url(u), action=action, at=t
        )
        if indirect:
            via, sid, sdt, _ = best[actor] if p["id"] != best[actor][1] else alt[actor]
            seed = projects[sid]
            if via != me:
                parts.append("关注 " + names[via])
            parts.extend(["Star " + seed["name"], "所有者 " + u])
            evidence.update(
                seed_id=sid,
                seed=seed["name"],
                seed_url=seed["url"],
                seed_starred=sdt,
                via=names[via],
                via_url=_url(names[via]),
            )
        else:
            parts.append("关注 " + u)
        parts.append(("新建 " if action == "created" else "Star ") + p["name"])
        evidence["path"] = " → ".join(parts)
        return evidence

    with _csv(
        out,
        "projects.csv",
        "id name url owner owner_kind language stars created_utc fork archived license license_known mine_owned mine_starred followed_owned followed_star_count followed_recent independent_owner_recent primary_section description",
    ) as project, _csv(
        out,
        "ownership.csv",
        "actor kind actor_url repo_id repo url created_utc recent role seed_owner archived",
    ) as owned, _csv(
        out,
        "star_sources.csv",
        "actor kind actor_url repo_id repo url starred_utc recent role seed_owner self_star",
    ) as star:
        for rid, p in projects.items():
            owner = p["owner"].lower()
            direct = owns.get(rid, set())
            edges = starred.get(rid, {})
            for u in sorted(direct):
                owned(
                    names[u],
                    kind(u),
                    _url(names[u]),
                    rid,
                    p["name"],
                    p["url"],
                    p["created"],
                    fresh(p["created"]) if p["created"] else "",
                    scope(u),
                    u in owners,
                    p["archived"],
                )
            for u, t in edges.items():
                star(
                    names[u],
                    kind(u),
                    _url(names[u]),
                    rid,
                    p["name"],
                    p["url"],
                    t,
                    fresh(t) if t else "",
                    scope(u),
                    u in owners,
                    u == owner,
                )
            f = [u for u in edges if u in follow and u != owner]
            newer = [u for u in f if fresh(edges[u])]
            indirect = [
                u for u in edges if u in secondary and u != owner and fresh(edges[u])
            ]
            mine = me in edges
            created = owner in direct and fresh(p["created"])
            section = ""
            if owner != me and me not in direct and not (p["fork"] or p["archived"]):
                if created and owner in follow:
                    section = "follow_created"
                elif created and owner in eligible:
                    section = "owner_created"
                elif indirect:
                    section = "owner_starred"
                elif f:
                    section = "network"
            project(
                rid,
                p["name"],
                p["url"],
                p["owner"],
                kind(owner),
                p["language"],
                p["stars"],
                p["created"],
                p["fork"],
                p["archived"],
                p["license"],
                p["license_known"],
                owner == me or me in direct,
                mine if ok(me) else "",
                bool(direct & follow),
                len(f),
                len(newer) if all(edges[u] for u in f) else "",
                len(indirect),
                section,
                p["description"],
            )
            if not section:
                continue
            supporting = indirect if section == "owner_starred" else f
            latest = max((edges[u] for u in supporting), key=_key, default="")
            when = p["created"] if section.endswith("_created") else latest
            score = (
                not mine,
                len(newer) + len(indirect),
                len(f),
                _key(when),
                p["stars"],
                rid,
            )
            buckets[section].append(
                (score, rid, when, len(f), len(newer), len(indirect))
            )

    def diversify(bucket, limit=20):
        # A prolific publisher should not occupy every slot in a short digest.
        distinct, deferred = [], []
        per_owner = Counter()
        for item in bucket:
            repo = projects[item[1]]
            owner = repo["owner"].casefold()
            if per_owner[owner] >= 1:
                deferred.append(item)
            elif len(distinct) < limit:
                distinct.append(item)
                per_owner[owner] += 1
            if len(distinct) == limit:
                break
        return distinct + deferred[: limit - len(distinct)]

    sections = {}
    lines = [
        f"# [{_md(root)}]({_url(root)}) 的开源观察",
        "",
        f"观察起点为 {since}，按 UTC 计，含起点。仓库新建时间采用 GitHub created_at，无法推断转为公开的日期。",
        "",
        "## 数据覆盖",
        "",
    ]
    for k, title in [
        ("root", "本人"),
        ("following", "关注账号"),
        ("owners", "Star 来源仓库所有者"),
    ]:
        c = coverage[k]
        lines.append(
            f"- {title}成功 {c['ok']} / {c['total']}，已识别个人 {c['users']}，组织 {c['organizations']}，失败 {c['errors']}，未扫描 {c['not_scanned']}。"
        )
    lines.extend(
        [
            "",
            f"按仓库 ID 去重后共 {len(projects)} 个项目，{coverage['star_edges']} 条收藏。{len(owners&first)} 个所有者也在首层，复用其首层数据，不重复计数。",
            "首层保留公开自有非 Fork 仓库和现存公开 Star。其他所有者只观察起点以来的事件。Fork 可作为追溯入口。缺失或失败不能当作零活动。组织与个人分列，仓库所有者不等于实际作者。",
            "",
            "## 公开足迹",
            "",
        ]
    )
    for k, title in [
        ("self", "本人非 Fork 仓库"),
        ("self_stars", "本人收藏"),
        ("following", "关注账号非 Fork 仓库"),
        ("following_stars", "关注圈收藏"),
    ]:
        item = profile[k]
        langs = "、".join(
            f"{_md(t)} {n}" for t, n in list(item["languages"].items())[:5]
        )
        lines.append(
            f"- {title}观测到 {item['projects']} 个。"
            + ("按仓库或收藏记录计，常见语言为 " + langs + "。" if langs else "")
        )
        if item["examples"]:
            links = [f"[{_md(r['name'])}]({r['url']})" for r in item["examples"][:3]]
            lines.append("  - 样例　" + " · ".join(links))
    lines += [
        "",
        "## 精选仓库",
        "",
        "先按本人未收藏、独立收藏者、时间与 Star 数初筛，再交错展示不同所有者。新建项目中批量 Awesome 清单降权，明细仍完整保留。排除本人的仓库、纯自荐、已归档与 Fork 项目。同一仓库只进入下列第一个适用分组。未识别许可证的项目需另行核对使用权限。",
    ]
    for k, title in labels.items():
        bucket = sorted(buckets[k], reverse=True)
        if k.endswith("_created"):
            # Down-rank bulk lists, preserving every row in the raw CSV.
            bucket.sort(
                key=lambda x: (
                    x[0][0],
                    x[3] + x[5],
                    not projects[x[1]]["name"]
                    .split("/")[1]
                    .casefold()
                    .startswith("awesome-"),
                    bool(projects[x[1]]["language"]),
                    projects[x[1]]["stars"],
                    _key(x[2]),
                ),
                reverse=True,
            )
        chosen = []
        lines += ["", f"### {title} · {len(bucket)} 个候选", ""]
        for score, rid, when, nf, nr, ni in diversify(bucket):
            p = projects[rid]
            owner = p["owner"].lower()
            edges = starred.get(rid, {})
            evidence = []
            if k.endswith("_created"):
                evidence.append(
                    path(owner, "created", p, p["created"], k == "owner_created")
                )
            actors = [
                u
                for u in edges
                if u != owner and (u in follow or (u in secondary and fresh(edges[u])))
            ]
            actors.sort(
                key=lambda u: (
                    k == "owner_starred" and u not in first,
                    _key(edges[u]),
                    u,
                ),
                reverse=True,
            )
            for actor in actors[:3]:
                evidence.append(
                    path(actor, "starred", p, edges[actor], actor not in first)
                )
            item = dict(
                p,
                owner_kind=kind(owner),
                mine_starred=(me in edges if ok(me) else None),
                event_at=when,
                followed_count=nf,
                followed_recent=nr,
                owner_recent=ni,
                evidence=evidence,
            )
            chosen.append(item)
            if len(chosen) <= 5:
                license_text = p["license"] if p["license_known"] else "许可证未识别"
                seen = (
                    "本人已收藏"
                    if me in edges
                    else "本人未收藏" if ok(me) else "本人收藏未知"
                )
                lines += [
                    f"- [{_md(p['name'])}]({p['url']}) · {_md(p['language'] or '语言未知')} · ★ {p['stars']:,} · {_md(license_text)} · {seen}",
                    "  - "
                    + _md(evidence[0]["path"])
                    + " · "
                    + (when[:10] or "日期未知")
                    + f" · 关注圈 {nf} 人，新增二跳收藏者 {ni} 人。",
                ]
                if p["description"]:
                    lines.append("  - 项目自述　" + _md(p["description"][:140]))
        if not chosen:
            lines.append("当前覆盖内未发现符合条件的项目。")
        sections[k] = chosen
    lines += [
        "",
        "## 如何核查",
        "",
        "通过 projects.csv 的 id 关联 ownership.csv 与 star_sources.csv。将二跳事件的 actor 连接到 owner_paths.csv 的 owner 即可查看全部来源。coverage.csv 列出每个账号的范围与异常。项目描述为未经核实的外部文本。",
    ]
    counts = {k: len(v) for k, v in buckets.items()}
    result = dict(
        root=root,
        since=since,
        coverage=coverage,
        profiles=profile,
        candidate_counts=counts,
        sections=sections,
    )
    (out / "recommendations.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (out / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return dict(
        root=root,
        since=since,
        coverage=coverage,
        candidate_counts=counts,
        recommendations_count=sum(map(len, sections.values())),
        files=[
            "summary.md",
            "recommendations.json",
            "projects.csv",
            "ownership.csv",
            "star_sources.csv",
            "owner_paths.csv",
            "coverage.csv",
        ],
    )
