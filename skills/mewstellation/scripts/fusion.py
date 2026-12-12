"""Evidence-preserving, deterministic rank fusion for five discovery channels."""

from collections import defaultdict, Counter
from pathlib import Path
import csv
import json
import re
from analysis import _cell, _md
import feedback
from outside import category, CHANNELS, tables

ROUTES = {
    "social": "关注圈",
    "owners": "仓库作者",
    "peers": "共同收藏",
    "semantic": "内容相似",
    "global": "全站发现",
}
NAME = re.compile(r"^[a-z0-9][a-z0-9-]*/[a-z0-9_.-]+$", re.I)
NOISE = re.compile(
    r"fb[-_ ](?:hack|clon)|unofficial enhanced fork|\b(?:nsfw|exploit|pentest|malware|ransomware|uncensored)\b|渗透测试|无审查|read.only mirror",
    re.I,
)


def truth(value):
    return value is True or str(value).lower() == "true"


def graph(base):
    """Freeze baseline membership before inspecting any new candidates."""
    meta = json.loads((base / "scan.json").read_text(encoding="utf8"))
    people = set()
    for r in tables(base, "coverage.csv"):
        people.add(r["login"].casefold())
        if r["role"] == "root" and r["status"] != "ok":
            raise ValueError("本人数据缺失，不能可靠排除本人已有项目。")
    known = {}
    aliases = {}
    private = set()
    for r in tables(base, "projects.csv"):
        rid = r["id"]
        aliases[r["name"].casefold()] = rid
        known[rid] = r
        people.add(r["owner"].casefold())
        if truth(r["mine_owned"]) or truth(r["mine_starred"]):
            private.add(rid)
    direct = set(private)
    evidence = defaultdict(lambda: defaultdict(list))
    for file, field, kind in [
        ("ownership.csv", "created_utc", "created"),
        ("star_sources.csv", "starred_utc", "starred"),
    ]:
        for r in tables(base, file):
            if r["role"] != "followed":
                continue
            rid = r["repo_id"]
            direct.add(rid)
            if not truth(r["recent"]) or truth(r.get("self_star")):
                continue
            evidence[rid]["social"].append(
                dict(actor=r["actor"], action=kind, at=r[field])
            )
    for r in tables(base, "owner_events.csv"):
        if any(truth(r[k]) for k in ("also_first", "self_star", "seed_self_star")):
            continue
        evidence[r["id"]]["owners"].append(
            dict(
                actor=r["owner"],
                action=r["action"],
                at=r["utc"],
                via=r["via"],
                seed=r["seed"],
                seed_at=r["seed_starred_utc"],
            )
        )
    return meta, known, aliases, people, private, direct, evidence


def source_description(k, e):
    if k == "global":
        return (
            CHANNELS[e["source"]]
            + " #"
            + str(e["rank"])
            + (
                "，新增 " + str(e["delta"]) + " Star"
                if e.get("delta") is not None
                else ""
            )
        )
    if k == "semantic":
        return (
            "检索「"
            + e["query"]
            + "」"
            + ("，关联 " + ", ".join(e["anchors"][:2]) if e.get("anchors") else "")
        )
    stamp = e["at"][:10]
    if k == "peers":
        return f"{e['actor']} 与本人共同收藏 {len(e['shared'])} 个项目（如 {', '.join(e['shared'][:2])}），{stamp} 收藏"
    prefix = (e["via"] + " ★ " + e["seed"] + " → ") if k == "owners" else ""
    return (
        prefix
        + e["actor"]
        + " "
        + stamp
        + (" 新建" if e["action"] == "created" else " 收藏")
    )


def merge(
    base,
    peers,
    semantic,
    hot,
    limit=6,
    *,
    feedback_state=None,
    feedback_as_of=None,
    personalize=True,
):
    meta, known, aliases, actors, mine, direct, edges = graph(base)
    root = meta["root"].casefold()
    active = {}
    external_names = defaultdict(set)
    for dataset in (peers, semantic, hot):
        for r in dataset["rows"]:
            if r.get("id"):
                external_names[r["name"].casefold()].add(str(r["id"]))

    def add(r, route, events, score=0):
        name = r["name"]
        owner = name.split("/")[0].casefold()
        if not NAME.fullmatch(name) or name.split("/")[1] in (".", ".."):
            return
        if (
            truth(r.get("private"))
            or str(r.get("visibility", "public")).lower() != "public"
        ):
            return
        ids = external_names.get(name.casefold(), set())
        rid = str(
            r.get("id")
            or (
                next(iter(ids))
                if len(ids) == 1
                else aliases.get(name.casefold(), name.casefold())
            )
        )
        old = known.get(rid, {})
        if (
            rid in mine
            or owner == root
            or any(truth(t.get(k)) for k in ("fork", "archived") for t in (old, r))
        ):
            return
        rec = active.setdefault(
            rid,
            dict(
                id=rid,
                name=name,
                owner=name.split("/")[0],
                url="https://github.com/" + name,
                owner_url="https://github.com/" + name.split("/")[0],
                aliases=[],
                description="",
                language="",
                stars=0,
                license="",
                created="",
                evidence={},
                scores={},
                ranks={},
                in_graph=bool(old),
                in_first=rid in direct,
                outside=not old and owner not in actors and bool(meta["complete"]),
            ),
        )
        if name != rec["name"] and name not in rec["aliases"]:
            rec["aliases"].append(name)
        if not r.get("id"):
            rec["name_fallback"] = True
        for key in ("description", "language", "license", "created"):
            rec[key] = (
                rec[key]
                or r.get(key)
                or old.get(key if key != "created" else "created_utc")
                or ""
            )
        rec["stars"] = max(rec["stars"], int(r.get("stars") or old.get("stars") or 0))
        rec["scores"][route] = max(score, rec["scores"].get(route, 0))
        pool = rec["evidence"].setdefault(route, {})
        for e in events:
            if route in ("social", "owners", "peers"):
                key = (e["actor"].lower(), e.get("action", "starred"))
            elif route == "semantic":
                key = e["query"].lower()
            else:
                key = e["source"]
            if key not in pool or e.get("at", "") > pool[key].get("at", ""):
                pool[key] = e

    for rid, ev in edges.items():
        for source, items in ev.items():
            add(known[rid], source, items)
    for key, ds in [("peers", peers), ("semantic", semantic)]:
        for row in ds["rows"]:
            ev = row["evidence"]
            if key == "peers":
                ev = [
                    e
                    for e in ev
                    if e["actor"].casefold()
                    not in (root, row["name"].split("/")[0].casefold())
                    and len(set(a.casefold() for a in e["shared"]))
                    >= peers["coverage"]["min_shared"]
                ]
            else:
                verified = []
                for item in ev:
                    anchors = [
                        a
                        for a in item.get("anchor_details", [])
                        if a.get("similarity", 0) > 0
                    ]
                    if (
                        not anchors
                        and not item.get("matched_terms")
                        and not item.get("matched_concepts")
                    ):
                        continue
                    verified.append(
                        dict(
                            item,
                            anchor_details=anchors,
                            anchors=[a["name"] for a in anchors],
                        )
                    )
                ev = verified
            if ev:
                add(
                    row,
                    key,
                    ev,
                    (
                        max(i["score"] for i in ev)
                        if key == "semantic"
                        else float(row["score"])
                    ),
                )
    for row in hot["rows"]:
        add(
            row,
            "global",
            [
                {
                    k: row.get(k)
                    for k in ("source", "rank", "source_url", "delta", "fetched_at")
                }
            ],
        )
    # Existing graph evidence is never amplified by duplicate seeds.
    for p in active.values():
        ev = p["evidence"]
        for k, pairs in ev.items():
            values = list(pairs.values())
            if k == "global":
                values.sort(key=lambda e: (e["rank"], e["source"]))
            if k == "semantic":
                values.sort(key=lambda e: (-e["score"], e["query"]))
            if k in ("owners", "social"):
                values.sort(
                    key=lambda e: (e["action"] == "created", e["at"]), reverse=True
                )
            if k == "peers":
                values.sort(key=lambda e: (-e.get("weight", 0), e["actor"]))
            ev[k] = values
        p["routes"] = [k for k in ROUTES if k in ev]
        p["theme"] = category(p)
        p["unique_starrers"] = len(
            {
                e["actor"].casefold()
                for k in ("social", "owners", "peers")
                for e in ev.get(k, [])
                if e.get("action", "starred") == "starred"
            }
        )
        p["older_routes"] = bool(ev.keys() & {"social", "owners", "global"})
        p["new_to_baseline"] = not p["in_graph"] and "global" not in ev
        for k in ("social", "owners"):
            if k in ev:
                p["scores"][k] = len(
                    {e["actor"].casefold() for e in ev[k]}
                ) + 0.5 * any(e["action"] == "created" for e in ev[k])
        if "global" in ev:
            p["scores"]["global"] = sum(1 / (10 + x["rank"]) for x in ev["global"])
        p["eligible"] = not (
            NOISE.search(p["name"] + " " + p["description"])
            or re.match(
                r"(?i)^(awesome[-_.]|\.github$|test\d*$|hello-world$)",
                p["name"].split("/")[1],
            )
        )
    counts = {}
    singles = {}
    for k in ROUTES:
        route = [p for p in active.values() if k in p["routes"]]
        counts[k] = len(route)
        singles[k] = sum(len(p["routes"]) == 1 for p in route)
        route.sort(
            key=lambda p: (
                not p["eligible"],
                -p["scores"][k],
                not bool(p["license"]),
                -min(p["stars"], 5000),
                p["name"],
            )
        )
        for i, p in enumerate(route, 1):
            p["ranks"][k] = i
    for p in active.values():
        # One account gets one vote even if observed through multiple routes.
        ev = p["evidence"]
        seen = set()
        parts = []
        for route, rank in sorted(p["ranks"].items(), key=lambda item: item[1]):
            scale = 1
            if route in ("social", "owners", "peers"):
                signals = {e["actor"].casefold() for e in ev[route]}
                scale = len(signals - seen) / len(signals)
                seen.update(signals)
            parts.append(scale / (30 + rank))
        p["score"] = round(sum(parts), 8)
    ordered = sorted(
        active.values(), key=lambda p: (not p["eligible"], -p["score"], p["name"])
    )
    audit = {"enabled": bool(personalize)}
    if personalize:
        ordered, details = feedback.rerank(
            ordered, meta["root"], state=feedback_state, as_of=feedback_as_of
        )
        audit.update(details)
    selected = []
    publishers = set()
    themes = Counter()

    def pick(route, predicate):
        for p in ordered:
            if (
                not p["eligible"]
                or p["owner"].lower() in publishers
                or (route and route not in p["routes"])
                or not predicate(p)
            ):
                continue
            p["slot"] = route or "mixed"
            selected.append(p)
            publishers.add(p["owner"].lower())
            themes[p["theme"]] += 1
            return True
        return False

    # Reserve two exploratory slots in a six-item digest and avoid duplicate topics.
    for route in (
        ["global", "peers", "semantic", "owners", "social", "global"]
        if limit >= 6
        else ["global", "peers", "semantic", "owners", "social"]
    ):
        if len(selected) >= limit:
            break
        if route == "global":
            if not pick(
                route,
                lambda p: p["outside"]
                and p["theme"] != "其他"
                and not themes[p["theme"]],
            ):
                pick(route, lambda p: p["outside"] and not themes[p["theme"]])
        elif route in ("peers", "semantic"):
            if route == "peers":
                if not pick(
                    route,
                    lambda p: p["new_to_baseline"]
                    and themes[p["theme"]] < 2
                    and len(p["evidence"]["peers"]) >= 2,
                ):
                    if not pick(
                        route,
                        lambda p: p["new_to_baseline"]
                        and themes[p["theme"]] < 2
                        and p["stars"] >= 5
                        and p["license"],
                    ):
                        pick(
                            route,
                            lambda p: themes[p["theme"]] < 2
                            and len(p["evidence"]["peers"]) >= 2,
                        )
            else:
                if not pick(
                    route,
                    lambda p: p["new_to_baseline"]
                    and themes[p["theme"]] < 2
                    and p["evidence"]["semantic"][0].get("matched_concepts")
                    and p["license"],
                ):
                    pick(route, lambda p: themes[p["theme"]] < 2 and not p["in_first"])
        else:
            if not pick(
                route, lambda p: "global" in p["routes"] and themes[p["theme"]] < 2
            ):
                pick(route, lambda p: themes[p["theme"]] < 2)
    while len(selected) < limit and pick(
        None, lambda p: themes[p["theme"]] < max(2, (limit + 2) // 3)
    ):
        pass
    while len(selected) < limit and pick(None, lambda p: True):
        pass
    complete = meta["complete"] and all(d["complete"] for d in [peers, semantic, hot])
    stats = dict(
        root=meta["root"],
        baseline=meta["id"],
        feedback=audit,
        since=meta["since"],
        network_complete=meta["complete"],
        complete=bool(complete),
        counts=counts,
        single_route=singles,
        unique=len(active),
        overlap=sum(len(p["routes"]) > 1 for p in ordered),
        peers_only_new=sum(
            p["new_to_baseline"] and "peers" in p["routes"] for p in ordered
        ),
        semantic_only_new=sum(
            p["new_to_baseline"] and "semantic" in p["routes"] for p in ordered
        ),
        novel_union=sum(p["new_to_baseline"] for p in ordered),
        novel_intersection=sum(
            p["new_to_baseline"] and {"peers", "semantic"} <= set(p["routes"])
            for p in ordered
        ),
        selected=[p["id"] for p in selected],
    )
    return stats, ordered, selected


def output(out, stats, ranked, selected, peers, semantic, hot):
    out = Path(out)
    report = {"stats": stats, "picks": selected, "top_by_route": {}}
    for k in ROUTES:
        rr = sorted(
            (p for p in ranked if k in p["routes"] and p["eligible"]),
            key=lambda p: p["ranks"][k],
        )
        report["top_by_route"][k] = [p["name"] for p in rr[:12]]
    (out / "discovery.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8"
    )
    with (out / "evidence.jsonl").open("w", encoding="utf8") as ev, (
        out / "discovery.csv"
    ).open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(
            [
                "ID",
                "项目",
                "仓库",
                "所有者主页",
                "来源",
                "推荐位",
                "本人及关注圈外",
                "关系网未见",
                "严格圈外",
                "新增候选",
                "独立收藏者",
                "语言",
                "作者声明许可",
                "全站Star快照",
                "推测主题",
                "依据",
                "项目简介",
                "进入自动精选池",
                "反馈调整比例",
                "反馈隐藏",
            ]
        )
        for p in ranked:
            ev.write(json.dumps(p, ensure_ascii=False) + "\n")
            basis = " / ".join(
                source_description(k, p["evidence"][k][0]) for k in p["routes"]
            )
            w.writerow(
                [
                    _cell(v)
                    for v in [
                        p["id"],
                        p["name"],
                        p["url"],
                        p["owner_url"],
                        "、".join(ROUTES[k] for k in p["routes"]),
                        ROUTES.get(p.get("slot"), "综合" if p.get("slot") else ""),
                        not p["in_first"],
                        not p["in_graph"],
                        p["outside"],
                        p["new_to_baseline"],
                        p["unique_starrers"],
                        p["language"],
                        p["license"] or "待核",
                        p["stars"],
                        p["theme"],
                        basis,
                        p["description"],
                        p["eligible"],
                        p.get("feedback", {}).get("adjustment", 0),
                        p.get("feedback", {}).get("excluded", False),
                    ]
                ]
            )
    c = peers["coverage"]
    s = semantic["coverage"]
    lines = [
        "# " + _md(stats["root"]) + " · GitHub 五路发现",
        "",
        (
            "按仓库 ID 合并得到 "
            + str(stats["unique"])
            + " 个候选。共同收藏与内容检索初筛补充了 "
            + str(stats["novel_union"])
            + " 个原关系网和热榜均未出现的项目。"
            if stats["network_complete"] and hot["complete"]
            else "部分数据未采集完成，新增仅代表当前样本。"
        ),
        "按给定预算与样本运行。共同收藏不代表全站覆盖。主题与排序为启发式判断，需点击原始项目核实。",
        f"关注圈和作者起点 {stats['since']}。内容检索及共同兴趣分析单独计时，无直接关联、也没有词项或概念证据的检索结果只保留在原始数据。",
        "",
        "| 来源 | 候选 | 仅该路径 |",
        "|---|---:|---:|",
    ]
    lines += [
        f"| {label} | {stats['counts'][k]} | {stats['single_route'][k]} |"
        for k, label in ROUTES.items()
    ]
    fb = stats.get("feedback", {})
    if fb.get("active"):
        lines += [
            "",
            f"本地反馈覆盖 {fb['active']} 个项目。本轮调整 {fb['adjusted']} 个候选的得分，另隐藏 {fb['excluded']} 个项目。",
        ]
    daily = stats.get("daily")
    if daily:
        lines += [
            "",
            f"关系网覆盖 {daily['accounts']} 个账号，复用 {daily['status'].get('reused',0)} 个，本轮完整刷新 {daily['status'].get('refreshed',0)} 个，待补查 {daily['refresh_pending']} 个。最早核对时间 {daily['oldest_checked']}。",
        ]
    if not stats["complete"]:
        lines += [
            "",
            "**本次有未读到的数据。下列结果为已成功取得的样本，缺失不等于没有活动。**",
        ]
    lines += [
        "",
        f"共同收藏门槛 {c.get('min_shared')} 个。符合条件 {c.get('eligible_peers',0)} 人，选取 {c.get('selected_peers',0)} 人，受限种子 {c.get('restricted_seeds',0)} 个。仅比较公开可核实的记录。",
        f"补充的公开账号样本 {c.get('expanded',0)} 个。符合条件且未直接关注 {c.get('outside_matches',0)} 人。查询错误 {c.get('errors',0)} 个，达到分页上限 {c.get('truncated',0)} 个。统计区间 {c.get('since','')} 至 {c.get('until','')}。",
        f"内容检索成功 {s.get('successful',0)} / {s.get('planned',0)} 条。使用双语概念、词项和检索证据，不把分数当作概率。",
        "",
        "## 建议先读",
        "",
    ]
    for p in selected:
        lines += [
            "### ["
            + _md(p["name"])
            + "]("
            + p["url"]
            + ") · "
            + " / ".join(ROUTES[k] for k in p["routes"]),
            "",
            "[所有者]("
            + p["owner_url"]
            + ") · "
            + _md(p["license"] or "许可待核")
            + " · ★ "
            + str(p["stars"]),
            "",
            _md(p["description"][:260] or "请阅读仓库介绍。"),
            "",
        ]
        for k in p["routes"]:
            e = p["evidence"][k][0]
            lines.append("- " + ROUTES[k] + "　" + _md(source_description(k, e)))
            if k == "peers":
                lines.append(
                    "  - 这条线索来自 " + str(len(p["evidence"][k])) + " 位共同收藏者。"
                )
            if k == "semantic":
                terms = e.get("matched_concepts", []) + e.get("matched_terms", [])
                if terms:
                    lines.append("  - 匹配概念与词项　" + _md("、".join(terms[:6])))
        lines.append("")
    lines += [
        "完整逐仓证据见 evidence.jsonl。近期活动按 UTC 记录，路径显示发现来源，不推断因果。"
    ]
    (out / "discovery.md").write_text("\n".join(lines) + "\n", encoding="utf8")
