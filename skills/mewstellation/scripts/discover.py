#!/usr/bin/env python3
"""One command for all five routes. Keep the original two-hop CLI usable alone."""
import argparse
import hashlib
import os
import sqlite3
from datetime import datetime, timezone
import incremental
import json
import sys
import csv
from pathlib import Path
import graph_scan
import fusion
import outside
import peers
import semantic
import trending


def bounded(lo, hi):
    def parse(s):
        v = int(s)
        if lo <= v <= hi:
            return v
        raise argparse.ArgumentTypeError(f"expected {lo}..{hi}")

    return parse


class SourceCache:
    """Cache complete sources for identical daily inputs, never their rankings."""

    def __init__(self, state, meta, args):
        self.meta = meta
        self.args = args
        self.root = state.expanduser() / ".daily-v1" / meta["root"].lower() / "sources"
        self.hits = {}

    def fetch(self, key, func):
        a = self.args
        if not a.daily or not self.meta["complete"] or a.authorized_stargazers:
            return func()
        opts = {
            "peers": (
                "seed",
                "peer",
                "peer_days",
                "min_shared",
                "max_seeds",
                "max_peers",
                "max_requests",
                "peer_pages",
                "expand",
            ),
            "semantic": ("query", "max_queries", "per_query"),
            "hot_snapshot": (),
        }[key]
        parts = [
            "v1",
            key,
            self.meta["root"].casefold(),
            self.meta["daily"]["network_fingerprint"],
            {k: getattr(a, k) for k in opts},
        ]
        signature = hashlib.sha256(
            json.dumps(parts, sort_keys=True).encode()
        ).hexdigest()
        path = self.root / (key + ".json")
        if not a.force_refresh and path.is_file():
            try:
                entry = graph_scan.read(path)
                data = entry["data"]
                age = (
                    datetime.now(timezone.utc) - peers.dt(data["as_of"])
                ).total_seconds()
                if (
                    entry["signature"] == signature
                    and data.get("complete")
                    and 0 <= age < min(a.ttl, a.source_ttl)
                ):
                    original = data.get("run") or entry["run"]
                    self.hits[key] = {"from": original, "as_of": data["as_of"]}
                    if key != "hot_snapshot":
                        data.update(run=self.meta["id"], reused_from=original)
                    return data
            except (OSError, ValueError, TypeError, AttributeError, KeyError):
                pass
        data = func()
        if data.get("complete"):
            graph_scan.write(
                path, dict(signature=signature, run=self.meta["id"], data=data)
            )
        return data


def main(argv=None):
    p = argparse.ArgumentParser(
        description="GitHub 关注、作者、共同收藏、内容检索与全站发现"
    )
    p.add_argument(
        "user",
        nargs="?",
        help="GitHub 用户名或个人主页。不带 --base 时可自动读取 gh 账号",
    )
    p.add_argument("--base", type=Path, help="复用已有关系网报告目录，跳过两跳重扫")
    p.add_argument("--out", required=True, type=Path)
    p.add_argument(
        "--quiet",
        action="store_true",
        help="关闭增量扫描与推荐阶段的进度提示，保留错误和 JSON",
    )
    window = p.add_mutually_exclusive_group()
    window.add_argument("--days", type=bounded(1, 3650))
    window.add_argument("--since")
    window.add_argument("--since-last", action="store_true")
    p.add_argument("--fresh", action="store_true")
    p.add_argument("--limit", type=int)
    p.add_argument("--state", type=Path)
    p.add_argument(
        "--daily", action="store_true", help="增量采集，默认完整翻页，无总时长限制"
    )
    p.add_argument("--baseline", type=Path, help="指定只读完整扫描的账号或批次目录")
    p.add_argument(
        "--ttl", type=bounded(0, 31536000), help="关系网缓存有效秒数，默认 86400"
    )
    p.add_argument(
        "--source-ttl",
        type=bounded(0, 31536000),
        help="同一关系网下其他三路的有效秒数，默认 21600",
    )
    p.add_argument(
        "--budget",
        type=bounded(0, 1000000),
        help="仅快速预览时设置关系网请求数，0 仅离线出关系表",
    )
    p.add_argument("--force-refresh", action="store_true", help="强制刷新所有层")
    p.add_argument("--graph-only", action="store_true", help="仅生成关系网报告")
    p.add_argument(
        "--feedback-state", type=Path, help="独立的本地反馈状态目录，默认同 --state"
    )
    fb = p.add_mutually_exclusive_group()
    fb.add_argument("--no-feedback", action="store_true", help="禁用个性化重排")
    fb.add_argument("--feedback-as-of", help="仅使用此时间前的反馈，带时区")
    p.add_argument("--workers", type=bounded(1, 3))
    p.add_argument("--batch-size", type=bounded(1, 40))
    p.add_argument("--peer-days", type=bounded(1, 365), default=30)
    p.add_argument("--min-shared", type=bounded(2, 100), default=3)
    p.add_argument("--max-peers", type=bounded(1, 100), default=40)
    p.add_argument(
        "--authorized-stargazers",
        action="store_true",
        help="只在明确指定时检查有权访问的反向收藏名单",
    )
    p.add_argument("--max-seeds", type=bounded(1, 50), default=16)
    p.add_argument(
        "--seed", action="append", help="仅在指定的本人收藏中比较重合，重复传入"
    )
    p.add_argument("--peer", action="append", help="补充可比较的公开开发者，重复传入")
    p.add_argument(
        "--expand",
        type=bounded(0, 50),
        default=50,
        help="额外验证多少二跳候选的更早 Star",
    )
    p.add_argument("--max-requests", type=bounded(1, 200), default=150)
    p.add_argument("--peer-pages", type=bounded(1, 20), default=20)
    p.add_argument(
        "--query", action="append", help="补充与目标相关的公开搜索短语，可重复"
    )
    p.add_argument("--max-queries", type=bounded(1, 30), default=12)
    p.add_argument("--per-query", type=bounded(1, 100), default=30)
    p.add_argument("--top", type=bounded(1, 100), default=6)
    p.add_argument("--hot-raw", type=Path, help="已保存的四榜原始数据")
    p.add_argument("--peers-raw", type=Path)
    p.add_argument("--semantic-raw", type=Path)
    p.add_argument(
        "--replay", type=Path, help="离线使用该目录的三个来源文件，需同时指定 --base"
    )
    a = p.parse_args(argv)
    if a.daily and (a.base or a.since_last or a.fresh or a.limit is not None):
        p.error("--daily 与 --base、--since-last、--fresh、--limit 互斥")
    if not a.daily and (
        a.ttl is not None
        or a.source_ttl is not None
        or a.budget is not None
        or a.force_refresh
        or a.baseline
        or a.graph_only
    ):
        p.error("增量选项需要 --daily")
    if a.daily and a.budget == 0:
        a.graph_only = True
        if not a.user:
            p.error("离线读取需要显式指定 USER")
    if (
        a.daily
        and a.graph_only
        and any(
            [a.replay, a.hot_raw, a.semantic_raw, a.peers_raw, a.query, a.peer, a.seed]
        )
    ):
        p.error("仅生成关系网时不能指定五路补充数据")
    if a.ttl is None:
        a.ttl = 86400
    if a.source_ttl is None:
        a.source_ttl = 21600
    if a.feedback_as_of and peers.dt(a.feedback_as_of) > datetime.now(timezone.utc):
        p.error("反馈时点不能在未来")
    state = (
        a.state
        or Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
        / "mewstellation"
    )
    if a.replay:
        if not a.base or a.hot_raw or a.peers_raw or a.semantic_raw:
            p.error("回放需要 --base，且不与单独 --*-raw 同用")
        a.hot_raw = a.replay / "hot_snapshot.json"
        a.peers_raw = a.replay / "peers.json"
        a.semantic_raw = a.replay / "semantic.json"
    if a.base and any(
        (
            a.days,
            a.since,
            a.since_last,
            a.state,
            a.fresh,
            a.workers,
            a.batch_size,
            a.limit is not None,
        )
    ):
        p.error("使用已有报告时沿用其范围；更新关系网请去掉 --base")
    if a.query and len(a.query) > a.max_queries:
        p.error("额外检索词过多，请提高 --max-queries 或删减")
    if a.semantic_raw and a.query:
        p.error("离线检索结果不能附加新的搜索词")
    if a.peers_raw and (a.peer or a.seed):
        p.error("回放共同收藏时不能换种子或添加开发者")
    out = a.out.expanduser()
    out.mkdir(mode=0o700, parents=True, exist_ok=True)

    def progress(message):
        if not a.quiet:
            print("[Mewstellation] " + message, file=sys.stderr, flush=True)

    if a.daily:
        progress(
            "Starting daily discovery"
            if not a.graph_only
            else "Starting daily graph scan"
        )
        root = graph_scan.login(a.user) if a.user else graph_scan.identify()
        daily = incremental.run(
            root,
            state,
            out,
            days=a.days or 7,
            ttl=a.ttl,
            budget=a.budget,
            workers=a.workers or 3,
            force=a.force_refresh,
            baseline=a.baseline,
            batch_size=a.batch_size or 20,
            since=a.since,
            progress=None if a.quiet else progress,
        )
        if a.graph_only:
            print(json.dumps(daily["daily"], ensure_ascii=False))
            return 0 if daily["complete"] else 3
    elif not a.base:
        flags = ([a.user] if a.user else []) + ["--out", str(out)]
        for k in ("days", "since", "state", "workers", "batch_size", "limit"):
            if getattr(a, k) is not None:
                flags += ["--" + k.replace("_", "-"), str(getattr(a, k))]
        if a.since_last:
            flags.append("--since-last")
        if a.fresh:
            flags.append("--fresh")
        code = graph_scan.main(flags)
        if code not in (0, 3):
            return code
    base = a.base.expanduser() if a.base else out
    meta = graph_scan.read(base / "scan.json")
    if a.user and graph_scan.login(a.user).casefold() != meta["root"].casefold():
        p.error("账号与关系网不符")
    if not any(
        r["role"] == "root" and r["status"] == "ok"
        for r in outside.tables(base, "coverage.csv")
    ):
        p.error("关系网缺少本人数据，无法排除本人已有项目")
    if (
        not a.replay
        and meta.get("stop")
        and ("rate limit" in meta["stop"].lower() or "reserve" in meta["stop"].lower())
    ):
        p.error("关系网触发额度保护；请等配额恢复后再运行，或使用本地回放")

    cache = SourceCache(state, meta, a)

    def saved(key, data, path):
        graph_scan.write(out / (key + ".json"), data)
        source = "replay" if path else "cache" if key in cache.hits else "live"
        status = "complete" if data["complete"] else "partial"
        progress(f"{key} saved · {source} · {len(data['rows'])} rows · {status}")

    def channel(key, path, func):
        if path:
            data = graph_scan.read(path)
            if (
                data["root"].casefold() != meta["root"].casefold()
                or data["run"] != meta["id"]
            ):
                raise ValueError(key + " 样本与当前关系网批次不匹配")
        else:

            def request():
                progress("Collecting " + key)
                fresh = func()
                fresh.update(root=meta["root"], run=meta["id"], as_of=graph_scan.now())
                return fresh

            data = cache.fetch(key, request)
        saved(key, data, path)
        return data

    near = channel(
        "peers",
        a.peers_raw,
        lambda: peers.collect(
            base,
            seeds=a.seed,
            max_seeds=a.max_seeds,
            max_peers=a.max_peers,
            min_shared=a.min_shared,
            days=a.peer_days,
            peer_pool=a.peer,
            expand=a.expand,
            authorized_stargazers=a.authorized_stargazers,
            max_requests=a.max_requests,
            peer_pages=a.peer_pages,
        ),
    )
    text = channel(
        "semantic",
        a.semantic_raw,
        lambda: semantic.collect(
            base, queries=a.query, max_queries=a.max_queries, per_query=a.per_query
        ),
    )

    def collect_hot():
        progress("Collecting global charts")
        return trending.collect()

    hot = (
        graph_scan.read(a.hot_raw)
        if a.hot_raw
        else cache.fetch("hot_snapshot", collect_hot)
    )
    saved("hot_snapshot", hot, a.hot_raw)
    progress("Merging evidence and ranking candidates")
    outside.compare(base, hot, out=out)
    stats, ranked, selected = fusion.merge(
        base,
        near,
        text,
        hot,
        a.top,
        feedback_state=a.feedback_state or state,
        feedback_as_of=a.feedback_as_of,
        personalize=not a.no_feedback,
    )
    if meta.get("daily"):
        stats["daily"] = meta["daily"]
    stats.update(
        generated_at=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        cache_hits=cache.hits,
        source_times={
            "oldest_account": meta.get("daily", {}).get("oldest_checked")
            or meta.get("stars_as_of")
            or meta["start"],
            "network": meta.get("finished") or meta["start"],
            "peers": near["as_of"],
            "semantic": text["as_of"],
            "global": hot["as_of"],
        },
        source_status={
            "network": meta["complete"],
            "peers": near["complete"],
            "semantic": text["complete"],
            "global": hot["complete"],
        },
    )
    fusion.output(out, stats, ranked, selected, near, text, hot)
    progress(
        f"Discovery saved · {len(ranked)} candidates · {len(selected)} picks · discovery.md"
    )
    partial = [key for key, ok in stats["source_status"].items() if not ok]
    if partial:
        progress(
            "Incomplete sources · "
            + ", ".join(partial)
            + ". See discovery.md for coverage. Retry when available."
        )
    print(json.dumps(stats, ensure_ascii=False))
    return 0 if stats["complete"] else 3


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        RuntimeError,
        csv.Error,
        sqlite3.Error,
    ) as exc:
        print("discovery: " + str(exc)[:240], file=sys.stderr)
        sys.exit(2)
