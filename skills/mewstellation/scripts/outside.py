"""Independent candidate retrieval and reconciliation. Does not expand the graph."""

import argparse
import csv
from collections import Counter, defaultdict
import json
from pathlib import Path
import re
import sys
from analysis import _cell, _md

CHANNELS = {
    "trending_daily": "GitHub Trending 日榜",
    "trending_weekly": "GitHub Trending 周榜",
    "new_7d": "近 7 天新建 · 总 Star",
    "new_30d": "近 30 天新建 · 总 Star",
}
LABELS = {
    "self": "本人名下或已收藏",
    "direct": "首层已覆盖",
    "indirect": "仅二跳命中",
    "familiar": "未命中项目，已知所有者",
    "outside": "项目和所有者均未命中",
}
TOPICS = [
    (
        "艺术与制作",
        r"pixel.art|drawing|typograph|\bfont\b|illustrat|paint|blender|animation|svg|vector graphics|photograph|live2d|3d model|[vV]ideo (?:editor|render)|rendering framework|typeface|创作|绘图|字体|绘画|动效|插画|剪辑",
    ),
    (
        "音频与音乐",
        r"\basr\b|synthesizer|audio|music|sound|speech|voice|whisper|口语|声音|语音|音乐|音频",
    ),
    (
        "教育与科学",
        r"\bstem\b|\bmath|mathemat|astronomy|space telescope|\bphysics\b|geograph|geospatial|geocod|neuroscience|weather|circuit simulation|地理|化学|科学|物理|数学|课程|教育|学堂",
    ),
    (
        "效率与办公",
        r"spreadsheet|notes?\b|clipboard|office|word processor|whiteboard|pdf|markdown|schedule|todo list|日程|办公|笔记|文档",
    ),
    (
        "开发与 AI",
        r"coding agent|inference engine|language model|coding assistant|Claude Code|Codex|\bLLMs?\b|编程助手|大模型",
    ),
    (
        "桌面与设备",
        r"android|macos|\bwindows\b|linux|firmware|arduino|esp32|\btv\b|iphone|硬件|电视|手机|桌面|手表|智能家居",
    ),
    (
        "数据与基础设施",
        r"database|\bsql\b|data (?:lake|pipeline|warehouse)|cache engine|kubernetes|数据库",
    ),
    (
        "游戏与模拟",
        r"game engine|emulator|simulation|roguelike|virtual world|simulator|video game|underwater world|\bchess\b|游戏|模拟器",
    ),
    (
        "开发与 AI",
        r"\bai\b|\bllms?\b|agent|mcp|codex|claude|model|inference|lang(uage)? server|compiler|代码|开发|大模型|智能体|推理",
    ),
]
TOPICS = [(name, re.compile(pattern, re.I)) for name, pattern in TOPICS]


def tables(folder, name):
    with (folder / name).open(encoding="utf-8-sig", newline="") as f:
        yield from csv.DictReader(f)


def category(row):
    t = row["name"].split("/")[-1] + " " + (row.get("description") or "")
    return next((label for label, pattern in TOPICS if pattern.search(t)), "其他")


def compare(folder, raw, out=None):
    out=out or folder
    out.mkdir(parents=True,exist_ok=True)
    meta = json.loads((folder / "scan.json").read_text())
    actors = {r["login"].casefold() for r in tables(folder, "coverage.csv")}
    known = {}
    ids = {}
    personal = set()
    direct = set()
    watch = defaultdict(set)
    theme_counts = Counter()
    for file in ("ownership.csv", "star_sources.csv"):
        for r in tables(folder, file):
            rid = r["repo_id"]
            if r["role"] == "root":
                personal.add(rid)
            if r["role"] in ("root", "followed"):
                direct.add(rid)
            if (
                file.startswith("star")
                and r["self_star"] == "False"
                and r["role"] != "root"
                and r["recent"] == "True"
            ):
                watch[rid].add(r["actor"].casefold())
    for r in tables(folder, "projects.csv"):
        rid = r["id"]
        actors.add(r["owner"].casefold())
        ids[r["name"].casefold()] = rid
        known[rid] = r
        if rid in personal:
            theme_counts[category(r)] += 1

    aliases = dict(ids)
    for row in raw["rows"]:
        if row.get("id"):
            aliases[row["name"].casefold()] = str(row["id"])
    result = {}
    for row in raw["rows"]:
        name = row["name"]
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", name) or name.split("/")[1] in (
            ".",
            "..",
        ):
            raise ValueError("invalid repository")
        key = name.casefold()
        rid = str(row.get("id") or aliases.get(key) or key)
        # Use immutable repo ID when available, case-insensitive name otherwise.
        match = known.get(rid, {})
        owner = name.split("/")[0].casefold()
        level = (
            "self"
            if rid in personal
            else (
                "direct"
                if rid in direct
                else (
                    "indirect"
                    if match
                    else "familiar" if owner in actors else "outside"
                )
            )
        )
        r = result.setdefault(
            rid,
            dict(
                name=name,
                id=rid,
                url="https://github.com/" + name,
                owner=name.split("/")[0],
                channel=level,
                also_seen=len(watch.get(rid, [])),
                appearances=[],
                metadata_known=bool(match),
            ),
        )
        for k in (
            "description",
            "language",
            "stars",
            "license",
            "created",
            "archived",
            "fork",
        ):
            val = row.get(k)
            if val is not None and val != "":
                r[k] = val
        r["appearances"].append(
            dict(
                source=row["source"],
                rank=row["rank"],
                delta=row.get("delta"),
                url=row["source_url"],
            )
        )
    by_source = defaultdict(Counter)
    for r in result.values():
        r["theme"] = category(r)
        r["personal_theme_hits"] = theme_counts[r["theme"]]
        r["priority"] = round(
            sum(1 / (10 + max(1, int(a["rank"]))) for a in r["appearances"]), 5
        )
        for a in r["appearances"]:
            by_source[a["source"]][r["channel"]] += 1
        context = known.get(r["id"], {})
        for key in ("license", "archived", "fork", "language"):
            if r.get(key) in (None, "") and context.get(key) not in (None, ""):
                r[key] = (
                    (context[key] == "True")
                    if key in ("archived", "fork")
                    else context[key]
                )
    ranked = sorted(
        result.values(), key=lambda r: (-r["priority"], r["name"].casefold())
    )
    totals = Counter(r["channel"] for r in ranked)

    def select(pool, n, spread=False):
        chosen = []
        publishers = set()
        topics = Counter()
        for r in pool:
            owner = r["owner"].casefold()
            if r.get("archived") or r.get("fork") or owner in publishers:
                continue
            if not r.get("description") or re.search(
                r"(?i)unofficial enhanced fork|\b(?:exploit|pentest|nsfw|uncensored|malware)\b|渗透测试|无审查|read.only mirror|^awesome[-_ ]",
                r["name"].split("/")[1] + " " + r["description"],
            ):
                continue
            if spread and topics[r["theme"]]:
                continue
            chosen.append(r)
            publishers.add(owner)
            topics[r["theme"]] += 1
            if len(chosen) == n:
                break
        return chosen

    new = [r for r in ranked if r["channel"] == "outside"]
    # Prefer less familiar topics in ties, but do not let uncategorized projects dominate.
    discoveries = select(
        sorted(
            new,
            key=lambda r: (
                r["theme"] == "其他",
                r["personal_theme_hits"] > 2,
                -r["priority"],
            ),
        ),
        8,
        True,
    )
    crossing = select([r for r in ranked if r["channel"] == "indirect"], 8)
    report = dict(
        as_of=raw["as_of"],
        complete=raw["complete"],
        network_complete=meta["complete"],
        sources=raw["sources"],
        counts={k: totals[k] for k in LABELS},
        by_source={k: dict(v) for k, v in by_source.items()},
        channel_totals={
            channel: dict(
                Counter(
                    r["channel"]
                    for r in ranked
                    if any(a["source"].startswith(prefix) for a in r["appearances"])
                )
            )
            for channel, prefix in (("trending", "trending_"), ("new", "new_"))
        },
        unique=len(ranked),
        personal_themes=dict(theme_counts),
        outside=discoveries,
        overlap=crossing,
        labels=LABELS,
    )
    (out / "outside.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    )
    with (out / "outside.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(
            [
                "项目",
                "链接",
                "所有者",
                "关系",
                "推测主题",
                "本人同主题项目数",
                "全站 Star",
                "圈内近期独立收藏者",
                "语言",
                "许可证",
                "创建时间",
                "官方日榜名次",
                "当日新增 Star",
                "官方周榜名次",
                "当周新增 Star",
                "7天新建名次",
                "30天新建名次",
                "简介",
            ]
        )
        for r in ranked:
            origins = {a["source"]: a for a in r["appearances"]}
            w.writerow(
                [
                    _cell(v)
                    for v in [
                        r["name"],
                        r["url"],
                        r["owner"],
                        LABELS[r["channel"]],
                        r["theme"],
                        r["personal_theme_hits"],
                        r.get("stars"),
                        r["also_seen"],
                        r.get("language"),
                        r.get("license"),
                        r.get("created"),
                        *[
                            origins.get(s, {}).get(k)
                            for s in ("trending_daily", "trending_weekly")
                            for k in ("rank", "delta")
                        ],
                        origins.get("new_7d", {}).get("rank"),
                        origins.get("new_30d", {}).get("rank"),
                        r.get("description"),
                    ]
                ]
            )
    lines = [
        "# GitHub 全站热门样本与关注圈对照",
        "",
        "采集于 "
        + raw["as_of"]
        + "。榜单不完整或网络未扫完时，「未命中」只针对已取得的数据。",
        "",
    ]
    if not meta["complete"] or not raw["complete"]:
        lines += ["**注意：当前覆盖不完整。**", ""]
    for channel, display in CHANNELS.items():
        s = raw["sources"].get(channel, {})
        cc = by_source[channel]
        lines.append(
            f"- [{display}]({s.get('url','https://github.com/trending')}) · "
            + (
                f"读取 {sum(cc.values())} 条，严格圈外 {cc['outside']} 条"
                if s.get("ok")
                else "读取失败，未参与计算"
            )
        )
    lines.extend(
        ["", f"合并后 {len(ranked)} 个项目。"]
        + [f"- {label} · {totals[key]}" for key, label in LABELS.items()]
    )
    for title, picks in [
        ("来自关注圈以外的方向", discoveries),
        ("二跳作者与全站交集", crossing),
    ]:
        lines += ["", "## " + title, ""]
        for r in picks:
            sources = "、".join(
                CHANNELS[a["source"]] + " #" + str(a["rank"]) for a in r["appearances"]
            )
            lines.append(f"- [{_md(r['name'])}]({r['url']}) · {r['theme']} · {sources}")
            if r.get("description"):
                lines.append("  - " + _md(r["description"][:160]))
        if not picks:
            lines.append("该口径下暂无候选。")
    lines += [
        "",
        "新建项目榜按创建时间限定范围，再按累计 Star 排名，不能当作同期净增速。仅在 Trending 原页给出时列出周期新增。以各榜 1/(10+排名) 相加作排序参考。圈外精选先看本人至多有两个项目的主题，每个主题、所有者最多一个。空描述和部分模板化项目只保留在明细。主题来自关键词近似分类。已知所有者包括关注账号、本人和本次关系网所有仓库的 owner。未命中不代表用户没看过。",
    ]
    (out / "outside.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return report


if __name__ == "__main__":
    p = argparse.ArgumentParser(
        description="将全站热门榜与已完成或中途导出的网络快照对照。"
    )
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--raw", type=Path, help="仅使用已有的热门快照；不访问网络")
    a = p.parse_args()
    if not (a.out / "scan.json").exists():
        p.error("请先生成关系网报告。")
    if a.raw:
        raw = json.loads(a.raw.read_text())
    else:
        from trending import collect

        raw = collect()
        (a.out / "hot_snapshot.json").write_text(
            json.dumps(raw, ensure_ascii=False) + "\n", encoding="utf-8"
        )
    summary = compare(a.out, raw)
    print(
        json.dumps(
            {
                k: summary[k]
                for k in ("unique", "complete", "network_complete", "counts")
            },
            ensure_ascii=False,
        )
    )
    sys.exit(0 if summary["complete"] else (3 if summary["unique"] else 2))
