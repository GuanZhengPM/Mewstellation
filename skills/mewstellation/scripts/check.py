#!/usr/bin/env python3
"""Read just the target's public activity after a freeze. No scheduler or write API."""
import argparse
import tempfile
import sys
import csv
from pathlib import Path
from types import SimpleNamespace
import collector
import evaluate as ev


def check(snapshot, out, user=None):
    snap = ev.load(snapshot)
    root = snap["root"]
    if user:
        ev.same_user(user, root)
    started = ev.now()
    if started <= ev.utc(snap["cutoff"]):
        raise ValueError("尚未到达观测起点")
    # Capture a conservative watermark before the first page is requested.
    since = ev.utc(snap["cutoff"]).replace(microsecond=0)
    rows = list(collector.scan([root], since=ev.stamp(since)))
    if len(rows) != 1 or rows[0][0].casefold() != root.casefold():
        raise ValueError("未取得指定账号的完整响应")
    current = rows[0][1]
    if current.get("error") or current.get("kind") != "User" or "stars" not in current:
        raise ValueError("未获得该用户可核验的公开 Star 数据")
    when = ev.stamp(ev.now())
    store = out / "observations"
    with tempfile.TemporaryDirectory() as folder:
        file = Path(folder) / "current.json"
        ev.save(
            file,
            dict(
                root=root,
                as_of=ev.stamp(started),
                rows=[
                    {k: r[k] for k in ("id", "name", "starred")}
                    for r in current["stars"]
                ],
            ),
        )
        ev.observe(
            SimpleNamespace(
                snapshot=snapshot, user=root, stars=file, out=store, observed_at=when
            )
        )
    return ev.score(
        SimpleNamespace(
            snapshot=snapshot,
            user=root,
            stars=[store],
            feedback=None,
            observed_at=when,
            out=out,
        )
    )


def cli():
    p = argparse.ArgumentParser(
        description="只读查询预测后的本人公开 Star，追加记录并更新评测"
    )
    p.add_argument("snapshot", type=Path)
    p.add_argument("--out", type=Path, required=True, help="为同一快照重复传入同一目录")
    p.add_argument("--user", help="可选，用于核对账号")
    a = p.parse_args()
    try:
        print(ev.render(check(a.snapshot, a.out, a.user)))
    except (ValueError, TypeError, KeyError, OSError, RuntimeError, csv.Error) as exc:
        p.error(str(exc)[:250])
    return 0


if __name__ == "__main__":
    sys.exit(cli())
