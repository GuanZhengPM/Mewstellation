#!/usr/bin/env python3
"""Exploratory replay of surviving, dated Star events and frozen Trending archives.

Offline. Reconstructs only two social signals and a third-party historical board.
Current network membership and surviving public records introduce selection bias.
This is not a reconstruction of historical five-channel rankings or exposures.

  python backtest.py --base GRAPH --history ARCHIVE_DIR --observed-at ISO --out DIR
Each history/*.json supplies cutoff, committed_at, sha and archives, whose entries
are {date, items:[owner/name,...], url}. Use the unfiltered (null).json daily list.
"""
import argparse
import csv
import json
import math
import re
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

if __package__:
    from . import evaluate as ev
else:
    import evaluate as ev

DECLARATION = (
    "探索性事后重建。采用当前关注名单和采集时仍公开、未取消的 Star。"
    "缺少当时的关注快照、后续取消的收藏和曝光记录，存在幸存者与关注选择偏差。"
    "相似收藏者仅来自当前关注名单。历史 Trending 是第三方无语言过滤归档，按名称回退，"
    "不能排除改名或名称复用。无当时的项目描述、主题和多路完整快照，不能代表严格五路历史效果。"
)
SYSTEMS = ("following", "similar", "archive")
LABELS = {"following": "关注圈", "similar": "相似收藏者", "archive": "历史 Trending"}
FORMULA = "截至预测时点的共同历史 Star 数 ÷ √(该账号截至当时的累计独立收藏数 × 回看期内独立收藏数)"


def archive(raw):
    """The commit must already exist by the prediction instant, not merely carry an earlier date."""
    cutoff = ev.utc(raw["cutoff"])
    if ev.utc(raw["committed_at"]) > cutoff:
        raise ValueError("归档提交晚于预测，禁止使用")
    if not re.fullmatch(r"[a-fA-F0-9]{40}", raw["sha"]):
        raise ValueError("归档需要完整的提交 SHA")
    seen = set()
    rows = []
    dates = set()
    for source in sorted(raw["archives"], key=lambda x: x["date"], reverse=True):
        day = date.fromisoformat(source["date"])
        age = (cutoff.date() - day).days
        if age < 0 or day in dates:
            raise ValueError("归档日期超前或重复")
        if age >= 7:
            continue
        dates.add(day)
        url = source["url"]
        if (
            not url.startswith("https://github.com/")
            or "/" + raw["sha"] + "/" not in url
            or not url.endswith("/" + str(day) + "/(null).json")
            or source.get("language") is not None
        ):
            raise ValueError("归档需为无语言过滤且包含对应提交号与日期的 URL")
        if not isinstance(source["items"], list):
            raise ValueError("归档 items 须为数组")
        for rank, name in enumerate(source["items"], 1):
            if not isinstance(name, str) or not ev.NAME.fullmatch(name):
                raise ValueError("归档未提供合法仓库名")
            if name.casefold() in seen:
                continue
            seen.add(name.casefold())
            rows.append(
                dict(name=name, archive_date=str(day), source_rank=rank, url=url)
            )
    if not rows:
        raise ValueError("预测日前七个日历日无有效历史榜单")
    return rows


def load_graph(base, observed):
    info = ev.read(base / "scan.json")
    root = info["root"]
    if ev.utc(info.get("stars_as_of") or info["start"]) < observed:
        raise ValueError("指定观察截止时间超过了实际 Star 水位")
    people = {}
    status = {}
    for r in ev.table(base / "coverage.csv"):
        if r["role"] not in ("root", "followed"):
            continue
        if r["role"] == "root":
            ev.same_user(r["login"], root)
        status[r["login"].lower()] = r["status"]
        if r["role"] == "followed" and r["status"] == "ok" and r["kind"] == "User":
            people[r["login"].lower()] = r["login"]
    if status.get(root.lower()) != "ok":
        raise ValueError("缺少本人真实 Star 数据")
    if any(v != "ok" for v in status.values()):
        raise ValueError("首层存在未扫描或失败账号，请先补齐")
    own = []
    for r in ev.table(base / "ownership.csv"):
        if r["role"] != "root":
            continue
        ev.same_user(r["actor"], root)
        if r["created_utc"]:
            own.append((ev.utc(r["created_utc"]), r["repo_id"], r["repo"]))
    mine = []
    others = []
    for r in ev.table(base / "star_sources.csv"):
        if r["role"] not in ("root", "followed"):
            continue
        t = ev.utc(r["starred_utc"])
        if t > observed:
            continue
        actor = r["actor"].lower()
        owner = r["repo"].split("/")[0].lower()
        if r["role"] == "root":
            ev.same_user(r["actor"], root)
            mine.append((t, r["repo_id"], r["repo"]))
        elif actor in people and actor != owner and actor != root.lower():
            others.append((t, r["repo_id"], r["repo"], actor))
    return dict(root=root, own=own, mine=mine, others=others, people=people)


def reconstruct(graph, raw, lookback=30):
    cutoff = ev.utc(raw["cutoff"])
    start = cutoff - timedelta(days=lookback)
    mine = {rid: name for t, rid, name in graph["mine"] if t <= cutoff}
    known = {rid: name for t, rid, name in graph["own"] if t <= cutoff}
    known.update(mine)
    known_names = {name.casefold() for name in known.values()}
    people = graph["people"]
    previous = defaultdict(set)
    active = defaultdict(set)
    ballots = defaultdict(dict)
    seen = {}
    for t, rid, name, actor in graph["others"]:
        if t > cutoff:
            continue
        previous[actor].add(rid)
        seen[rid] = name
        if t <= start:
            continue
        active[actor].add(rid)
        if (
            rid in known
            or name.casefold() in known_names
            or name.split("/")[0].lower() == graph["root"].lower()
        ):
            continue
        ballots[rid][actor] = max(t, ballots[rid].get(actor, t))
    shared = {actor: len(mine.keys() & stars) for actor, stars in previous.items()}
    weight = {
        u: shared[u] / math.sqrt(len(previous[u]) * len(active[u])) for u in active
    }
    follow, similar = [], []
    for rid, votes in ballots.items():
        evidence = [
            dict(
                actor=people[u],
                at=ev.stamp(t),
                shared=shared[u],
                degree=len(previous[u]),
                activity=len(active[u]),
                weight=weight[u],
            )
            for u, t in sorted(votes.items())
        ]
        follow.append(
            dict(
                id=rid,
                name=seen[rid],
                support=len(votes),
                latest=ev.stamp(max(votes.values())),
                evidence=evidence,
            )
        )
        backed = [v for v in evidence if v["shared"]]
        if backed:
            similar.append(
                dict(
                    id=rid,
                    name=seen[rid],
                    support=len(backed),
                    weight=math.fsum(v["weight"] for v in backed),
                    latest=ev.stamp(max(ev.utc(v["at"]) for v in backed)),
                    evidence=backed,
                )
            )
    follow.sort(
        key=lambda x: (-x["support"], -ev.utc(x["latest"]).timestamp(), x["id"])
    )
    similar.sort(
        key=lambda x: (-x["weight"], -ev.utc(x["latest"]).timestamp(), x["id"])
    )

    def to_rows(mapping):
        return [dict(id=k, name=v) for k, v in sorted(mapping.items())]

    archived = archive(raw)
    return dict(
        root=graph["root"],
        captured_at=ev.stamp(cutoff),
        known=to_rows(known),
        seen=to_rows(seen),
        systems=dict(following=follow, similar=similar, archive=archived),
        declaration=DECLARATION,
        diagnostics=dict(
            lookback_start=ev.stamp(start),
            mine_stars=len(mine),
            known=len(known),
            current_following=len(people),
            active_following=len(active),
            similar_active=sum(weight[u] > 0 for u in active),
            archive_dates=sorted({x["archive_date"] for x in archived}),
            archive_sha=raw["sha"],
            archive_committed_at=raw["committed_at"],
        ),
    )


def run_fold(base, out, graph, raw, observed, days, k):
    inputs = reconstruct(graph, raw, days)
    path = out / inputs["captured_at"][:10]
    source = path / "reconstruction.json"
    snapshot = path / "frozen.json"
    ev.save(source, inputs, exclusive=True)
    ev.freeze(
        SimpleNamespace(
            input=source,
            historical=True,
            baseline=[],
            only=None,
            days=days,
            k=k,
            max_age_hours=24,
            user=graph["root"],
            out=snapshot,
        )
    )
    snap = ev.load(snapshot)
    # Only now consult the label window. Do not bring back the actor graph or
    # any current repository metadata to resolve historical archive names.
    end = ev.utc(snap["end"])
    cutoff = ev.utc(snap["cutoff"])
    events = [
        dict(actor=graph["root"], id=rid, name=name, starred_at=ev.stamp(t))
        for t, rid, name in graph["mine"]
        if cutoff < t <= end
    ]
    truth = path / "outcomes.json"
    ev.save(
        truth,
        dict(root=graph["root"], observed_at=ev.stamp(observed), rows=events),
        exclusive=True,
    )
    result = ev.score(
        SimpleNamespace(
            snapshot=snapshot,
            user=graph["root"],
            stars=[truth],
            feedback=None,
            observed_at=ev.stamp(observed),
            out=path,
        )
    )
    if not result["labels"]["ready"]:
        raise ValueError("观察期尚未结束")
    result["diagnostics"] = inputs["diagnostics"]
    grades, _ = ev.truth(
        snap,
        SimpleNamespace(stars=[truth], feedback=None, observed_at=ev.stamp(observed)),
    )
    records = []
    for label, sequence in snap["systems"].items():
        for i, rid in enumerate(sequence[:k], 1):
            records.append(
                dict(
                    method=label,
                    rank=i,
                    id=rid,
                    name=snap["items"][rid]["name"],
                    hit=bool(grades.get(rid)),
                )
            )
    ev.save(path / "top.json", records, exclusive=True)
    lines = [
        "# 事后重建 · 仅供探索",
        DECLARATION,
        "",
        f"当期本人历史 Star {inputs['diagnostics']['mine_stars']} 项，有正权重的活跃关注者 {inputs['diagnostics']['similar_active']} 人。",
        "",
        ev.render(result),
    ]
    ev.save(path / "evaluation.md", "\n".join(lines))
    return result


def summarize(folds):
    output = {}
    valid = [r for r in folds if r["labels"]["usable"]]
    for method in SYSTEMS:
        matches = [r for r in valid if method in r["metrics"]]
        metrics = [r["metrics"][method] for r in matches]
        n = len(metrics)
        hits = sum(m["hits"] for m in metrics)
        positives = sum(r["labels"]["positives"] for r in matches)
        output[method] = dict(
            valid_folds=n,
            total_hits=hits,
            total_positives=positives,
            micro_recall=ev.ratio(hits, positives),
            macro_recall=ev.ratio(sum(m["recall_at_k"] for m in metrics), n),
            macro_ndcg=ev.ratio(sum(m["ndcg_at_k"] for m in metrics), n),
        )
    return output


def report(result):
    k = result["k"]

    def fmt(n):
        return "—" if n is None else f"{n:.2%}"

    lines = [
        "# 历史三路探索性回放",
        "",
        DECLARATION,
        "",
        f"目标账号 {result['root']}。观察水位 {result['observed_at']}。每期回看和前瞻各 {result['days']} 天，窗口左开右闭。",
        "关注圈按独立收藏人数、最近收藏时间排序。相似收藏者只计共同收藏数大于零的账号，每条 Star 的票重为"
        + FORMULA
        + "。第三方历史日榜取预测日及之前最多七天，按日期倒序、日内原始名次去重。三路均排除本人名下及当时已收藏仓库。",
        "",
        f"| 截止 UTC | 方法 | 候选 | 实际 K | 未来正例 | 命中 | Recall@{k} | NDCG@{k} | 候选召回上限 |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for fold in result["folds"]:
        for label, m in fold["metrics"].items():
            lines.append(
                f"| {fold['cutoff'][:10]} | {LABELS[label]} | {m['candidates']} | {m['actual_k']} | {fold['labels']['positives']} | {m['hits'] if m['hits'] is not None else '—'} | {fmt(m['recall_at_k'])} | {fmt(m['ndcg_at_k'])} | {fmt(m['candidate_recall'])} |"
            )
    lines += ["", "## 分期汇总", ""]
    for key, m in result["aggregate"].items():
        lines.append(
            f"- {LABELS[key]}。有效期数 {m['valid_folds']}，命中 {m['total_hits']} / {m['total_positives']}。微平均召回 {fmt(m['micro_recall'])}，宏平均召回 {fmt(m['macro_recall'])}，宏平均 NDCG {fmt(m['macro_ndcg'])}。"
        )
    lines += [
        "",
        "各日期子目录保留重建输入、带哈希快照、真值、前 K 名、完整评分。未生成模型、语义、二跳作者或普通 Agent 的历史分数。新颖性只相对重建的关注者历史 Star，主题标签缺失不可评。",
    ]
    return "\n".join(lines) + "\n"


def run(base, history, out, observed_at, days=30, k=20):
    observed = ev.utc(observed_at)
    if observed > ev.now():
        raise ValueError("观察时刻在未来")
    if not 1 <= days <= 366 or not 1 <= k <= 1000:
        raise ValueError("窗口或 K 越界")
    graph = load_graph(base, observed)
    files = sorted(history.glob("*.json"))
    windows = sorted(
        [ev.read(path) for path in files], key=lambda x: ev.utc(x["cutoff"])
    )
    if not windows:
        raise ValueError("没有归档")
    dates = [ev.utc(x["cutoff"]) for x in windows]
    if dates[-1] + timedelta(days=days) > observed:
        raise ValueError("最后一期观察窗口不足")
    if any(t1 + timedelta(days=days) != t2 for t1, t2 in zip(dates, dates[1:])):
        raise ValueError("各期截止日期应连续且间隔等于 days")
    for x in windows:
        archive(x)
    if out.exists() and any(out.iterdir()):
        raise ValueError("请使用新的输出目录，保留既往冻结快照")
    folds = [run_fold(base, out, graph, x, observed, days, k) for x in windows]
    result = dict(
        root=graph["root"],
        observed_at=ev.stamp(observed),
        days=days,
        k=k,
        declaration=DECLARATION,
        weight=FORMULA,
        folds=folds,
        aggregate=summarize(folds),
    )
    ev.save(out / "results.json", result, exclusive=True)
    ev.save(out / "summary.md", report(result), exclusive=True)
    return result


def main():
    parser = argparse.ArgumentParser(
        description="仅用带日期收藏与历史 Trending 做三路探索性回放，不联网。"
    )
    for flag in ("base", "history", "out"):
        parser.add_argument("--" + flag, required=True, type=Path)
    parser.add_argument("--observed-at", required=True)
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--k", type=int, default=20)
    a = parser.parse_args()
    try:
        print(report(run(a.base, a.history, a.out, a.observed_at, a.days, a.k)))
    except (ValueError, KeyError, OSError, TypeError, AttributeError, csv.Error) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
