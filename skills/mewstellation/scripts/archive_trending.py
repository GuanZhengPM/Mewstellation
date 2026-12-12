#!/usr/bin/env python3
"""Fetch commit-pinned, all-language historical GitHub Trending lists.

Uses gh api read-only against one public archive. No present-day board fallback.
Example:
  python archive_trending.py --observed-at 2026-01-01T00:00:00Z --days 30 --windows 3 --out history
  python backtest.py --base GRAPH --history history --observed-at 2026-01-01T00:00:00Z --days 30 --out replay

Each cutoff gets at most seven UTC calendar days, newest first, stopping at 35
unique projects. This public third-party archive may not reflect exact exposure.
Committer timestamps can be checked, but are not trusted publication timestamps.
"""
import argparse
import json
import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

REPO = "antonkomarev/github-trending-archive"
ENDPOINT = "repos/" + REPO
SHA = re.compile(r"[0-9a-f]{40}", re.I)
PROJECT = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,38}/[a-zA-Z0-9_.-]{1,100}")
MAX_DAYS = 7
MIN_UNIQUE = 35
UTC = timezone.utc


def parse(value):
    if not isinstance(value, str) or "T" not in value:
        raise ValueError("需要附时区的 ISO 时间")
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("需要注明 UTC 或时区偏移")
    return dt.astimezone(UTC)


def iso(dt):
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


class Unavailable(Exception):
    """Keep raw HTTP messages and authentication details out of local reports."""

    def __init__(self, reason, stop=False):
        self.reason = reason
        self.stop = stop
        super().__init__(reason)


def request(path, raw=False):
    cmd = ["gh", "api", "--hostname", "github.com", "--method", "GET", ENDPOINT + path]
    if raw:
        cmd.extend(["-H", "Accept: application/vnd.github.raw+json"])
    try:
        response = subprocess.run(cmd, capture_output=True, timeout=45)
    except subprocess.TimeoutExpired:
        raise Unavailable("timeout") from None
    except OSError:
        raise Unavailable("gh_unavailable", stop=True) from None
    if response.returncode:
        message = (response.stderr + response.stdout[:400]).lower()
        if b"rate limit" in message or b"http 429" in message:
            raise Unavailable("rate_limit", stop=True)
        if b"http 404" in message:
            raise Unavailable("missing")
        if b"http 401" in message or b"http 403" in message:
            raise Unavailable("access_denied", stop=True)
        raise Unavailable("request_failed")
    try:
        return json.loads(response.stdout)
    except (ValueError, UnicodeError):
        raise Unavailable("malformed_json") from None


def pin(cutoff):
    until = iso(cutoff.replace(microsecond=0))
    result = request("/commits?" + urlencode(dict(until=until, per_page=1)))
    if not isinstance(result, list) or not result:
        raise Unavailable("no_prior_commit")
    try:
        sha = result[0]["sha"]
        dt = parse(result[0]["commit"]["committer"]["date"])
        if not SHA.fullmatch(sha):
            raise ValueError()
    except (KeyError, TypeError, ValueError, OverflowError):
        raise Unavailable("invalid_commit") from None
    if dt > cutoff:
        raise Unavailable("future_commit")
    return sha, iso(dt)


def daily(day, sha):
    path = "archive/repository/" + day[:4] + "/" + day + "/(null).json"
    obj = request("/contents/" + path + "?ref=" + sha, True)
    if (
        not isinstance(obj, dict)
        or obj.get("date") != day
        or "language" not in obj
        or obj["language"] is not None
    ):
        raise Unavailable("wrong_date_or_language")
    items = obj.get("list")
    if not isinstance(items, list) or not items:
        raise Unavailable("empty_or_malformed_list")
    if any(
        not isinstance(n, str)
        or not PROJECT.fullmatch(n)
        or n.split("/")[1] in (".", "..")
        for n in items
    ):
        raise Unavailable("invalid_project_name")
    return dict(
        date=day,
        items=items,
        url="https://github.com/" + REPO + "/blob/" + sha + "/" + path,
    )


def window(cutoff):
    sha, committed = pin(cutoff)
    result = dict(cutoff=iso(cutoff), sha=sha, committed_at=committed, archives=[])
    errors = []
    unique = set()
    halt = None
    for i in range(MAX_DAYS):
        date = cutoff.date() - timedelta(days=i)
        day = str(date)
        # A date later than the pinned commit cannot be a contemporaneous daily board.
        if date > parse(committed).date():
            errors.append(dict(date=day, reason="after_last_commit"))
            continue
        try:
            row = daily(day, sha)
        except Unavailable as exc:
            errors.append(dict(date=day, reason=exc.reason))
            if exc.stop:
                halt = exc.reason
                break
            continue
        result["archives"].append(row)
        unique.update(n.casefold() for n in row["items"])
        if len(unique) >= MIN_UNIQUE:
            break
    result["coverage"] = dict(
        status="failed" if not result["archives"] else "partial" if errors else "ok",
        unique=len(unique),
        days=len(result["archives"]),
        target_reached=len(unique) >= MIN_UNIQUE,
        errors=errors,
        halt=halt,
    )
    return result


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")


def collect(observed_at, days, windows, out):
    observed = parse(observed_at)
    if observed > datetime.now(UTC):
        raise ValueError("观察水位不能在未来")
    if (
        type(days) != int
        or type(windows) != int
        or not 1 <= days <= 366
        or not 1 <= windows <= 60
    ):
        raise ValueError("days 需为 1–366，windows 需为 1–60")
    cutoffs = [observed - timedelta(days=days * i) for i in range(windows, 0, -1)]
    if cutoffs[0].year < 2008:
        raise ValueError("不支持早于 GitHub 的观察窗口")
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise ValueError("需使用新的空目录。不会替换旧归档")
    audit = dict(
        source="https://github.com/" + REPO,
        observed_at=iso(observed),
        days=days,
        windows=windows,
        max_calendar_days=MAX_DAYS,
        target_unique=MIN_UNIQUE,
        policy="UTC 截止日向前最多 7 个日历日，达到 35 个不同项目即停。仅使用固定提交的无语言过滤榜。",
        results=[],
    )
    halt = None
    try:
        metadata = request("")
        if (
            not isinstance(metadata, dict)
            or str(metadata.get("full_name", "")).lower() != REPO
            or metadata.get("private") is not False
            or metadata.get("visibility") != "public"
        ):
            halt = "archive_not_public_or_wrong_repository"
    except Unavailable as exc:
        halt = exc.reason
    for cutoff in cutoffs:
        status = dict(cutoff=iso(cutoff))
        if halt:
            status.update(status="not_attempted", reason=halt)
        else:
            try:
                block = window(cutoff)
                status.update(
                    block["coverage"],
                    sha=block["sha"],
                    committed_at=block["committed_at"],
                )
                halt = block["coverage"]["halt"]
                if block["archives"]:
                    status["file"] = str(cutoff.date()) + ".json"
                    save(out / status["file"], block)
            except Unavailable as exc:
                status.update(status="failed", reason=exc.reason)
                if exc.stop:
                    halt = exc.reason
        audit["results"].append(status)
    audit["complete"] = all(r["status"] == "ok" for r in audit["results"])
    audit["usable_windows"] = sum("file" in r for r in audit["results"])
    # Keep operational diagnostics outside the glob read by backtest.py.
    save(out / "_audit" / "status.json", audit)
    return audit


def main(argv=None):
    p = argparse.ArgumentParser(
        description="读取公开历史 Trending 归档，按每个历史时点固定提交，不使用今日榜单替代缺失数据。"
    )
    p.add_argument(
        "--observed-at", required=True, help="真实观察水位，ISO 时间须含时区"
    )
    p.add_argument("--days", type=int, default=30, help="连续评测窗口天数")
    p.add_argument("--windows", type=int, default=3, help="窗口总数")
    p.add_argument("--out", required=True, type=Path, help="新建或空的归档目录")
    a = p.parse_args(argv)
    try:
        audit = collect(a.observed_at, a.days, a.windows, a.out)
    except (OSError, ValueError, OverflowError) as exc:
        p.error(str(exc))
    print(json.dumps(audit, ensure_ascii=False, indent=2))
    if not audit["complete"]:
        print(
            "存在缺失、失败或未采集的日期。请先检查 _audit/status.json，不要将不完整结果当作全窗口。"
        )
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
