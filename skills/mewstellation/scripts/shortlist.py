#!/usr/bin/env python3
"""Bind agent-verified recommendations to evidence IDs without changing the base ranking."""
import argparse
import json
from pathlib import Path
import evaluate as ev
from analysis import _md
from fusion import ROUTES, source_description


def curate(report, choices, out):
    info = ev.read(report / "discovery.json")["stats"]
    raw = ev.read(choices)
    if isinstance(raw, list):
        raw = {"rows": raw}
    if raw.get("root"):
        ev.same_user(raw["root"], info["root"])
    if raw.get("baseline") and raw["baseline"] != info["baseline"]:
        raise ValueError("精选输入与推荐批次不一致")
    rows = raw["rows"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= 100:
        raise ValueError("请选择 1 到 100 个项目")
    requested = {str(r["id"]): r for r in rows}
    if len(requested) != len(rows):
        raise ValueError("同一项目不能重复推荐")
    items = {}
    with (report / "evidence.jsonl").open(encoding="utf8") as stream:
        for line in stream:
            r = json.loads(line)
            rid = str(r["id"])
            if rid not in requested:
                continue
            choice = requested[rid]
            reason = str(choice.get("reason") or "").strip()
            if not r.get("eligible") or not reason or not r.get("routes"):
                raise ValueError("候选被排除、缺少推荐理由或无证据 " + r["name"])
            if r["name"].casefold() != choice.get("name", r["name"]).casefold():
                raise ValueError("仓库 ID 和名称冲突 " + r["name"])
            if rid in items:
                raise ValueError("重复的证据 ID")
            items[rid] = dict(r, reason=reason)
    if requested.keys() != items.keys():
        raise ValueError("存在不在当前报告内的仓库")
    now = ev.now()
    if info.get("generated_at") and ev.utc(info["generated_at"]) > now:
        raise ValueError("报告来自未来")
    ordered = [items[x] for x in requested]
    # Only publish the original public fields, never arbitrary supplied metadata.
    result = dict(
        root=info["root"],
        captured_at=ev.stamp(now),
        baseline=info["baseline"],
        generated_at=info.get("generated_at"),
        rows=[
            {
                k: r.get(k)
                for k in (
                    "id",
                    "name",
                    "description",
                    "created",
                    "theme",
                    "language",
                    "reason",
                    "routes",
                    "outside",
                )
            }
            for r in ordered
        ],
    )
    result["sha256"] = ev.digest(result)
    source = out.with_suffix(".md")
    if out.suffix.lower() != ".json" or source.exists() or out.exists():
        raise ValueError("请为本次精选选择一个新的 JSON 文件名")
    lines = [
        "# " + _md(info["root"]) + " · 开源项目精选",
        "",
        f"选自 {info['unique']:,} 个候选。图谱与榜单按各自观察时间采集，精选日期为 {result['captured_at'][:10]}（UTC）。",
        "",
    ]
    if not info["complete"]:
        lines += ["部分来源未返回完整数据，下列依据限于已观察记录。", ""]
    for pos, item in enumerate(ordered, 1):
        owner = item["owner"]
        lines += [
            f"## {pos}. [{_md(item['name'])}]({item['url']})",
            "",
            _md(item["reason"]),
            "",
            f"[{_md(owner)}]({item['owner_url']})　·　{_md(item.get('license') or '许可待核')}　·　★ {item['stars']:,}",
            "",
        ]
        for channel in item["routes"]:
            lines += [
                "- "
                + ROUTES[channel]
                + "　"
                + _md(source_description(channel, item["evidence"][channel][0]))
            ]
        lines.append("")
    ev.save(out, result, exclusive=True)
    ev.save(source, "\n".join(lines), exclusive=True)
    return result


def cli():
    p = argparse.ArgumentParser(
        description="核验精选项目，保留原始排序，导出可复核推荐和评测榜单"
    )
    p.add_argument("--report", type=Path, required=True)
    p.add_argument(
        "--choices",
        type=Path,
        required=True,
        help="按顺序给出 JSON 数组，每项 id、name、reason",
    )
    p.add_argument("--out", type=Path, required=True)
    a = p.parse_args()
    try:
        result = curate(a.report, a.choices, a.out)
        print(
            json.dumps(
                dict(out=str(a.out), count=len(result["rows"]), sha256=result["sha256"])
            )
        )
    except (ValueError, TypeError, AttributeError, OSError, KeyError) as exc:
        p.error(str(exc)[:250])


if __name__ == "__main__":
    cli()
