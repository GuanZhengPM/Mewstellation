#!/usr/bin/env python3
"""Collect two public GitHub Trending boards and two repository-search controls.

No dependencies beyond Python 3.9+. Uses gh for public REST searches when
available and anonymous HTTPS otherwise. No login is required for Trending.
The returned rows preserve the rank on each source, including repetitions
between sources. Descriptions and project names are untrusted public input.
"""

import argparse
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


BASE = "https://github.com/"
API = "https://api.github.com/"
UTC = timezone.utc
MAX_BYTES = 12 * 1024 * 1024
NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,38}/[a-zA-Z0-9_.-]{1,100}")


def stamp(dt=None):
    return (
        (dt or datetime.now(UTC))
        .astimezone(UTC)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _get(url):
    req = Request(
        url,
        headers={
            "User-Agent": "Mewstellation/0.1.0-beta.1",
            "Accept-Language": "en-US,en;q=0.9",
            "Accept": (
                "application/vnd.github+json" if url.startswith(API) else "text/html"
            ),
        },
    )
    with urlopen(req, timeout=35) as response:
        if not response.geturl().startswith(API if url.startswith(API) else BASE):
            raise ValueError("Unexpected response origin")
        data = response.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("Response size exceeds safety limit")
    return data.decode("utf-8")


def _search(query):
    path = "search/repositories?" + urlencode(query)
    if not shutil.which("gh"):
        return json.loads(_get(API + path))
    # No private query, no token in arguments, no raw error output.
    result = subprocess.run(
        ["gh", "api", "--hostname", "github.com", path],
        capture_output=True,
        timeout=60,
    )
    if result.returncode:
        if b"rate limit" in result.stderr.lower():
            raise RuntimeError("GitHub REST search quota exhausted")
        if b"auth login" in result.stderr.lower() or b"401" in result.stderr:
            # All four sources can be accessed anonymously.
            return json.loads(_get(API + path))
        raise RuntimeError("GitHub public REST search unavailable")
    return json.loads(result.stdout)


def _row(name, rank):
    if not NAME.fullmatch(name) or name.split("/")[-1] in (".", ".."):
        raise ValueError("Invalid public repository name")
    owner = name.split("/", 1)[0]
    return dict(
        name=name,
        rank=rank,
        id=None,
        owner=owner,
        url=BASE + name,
        owner_url=BASE + owner,
        stars=None,
        delta=None,
        language="",
        description="",
        created=None,
        license=None,
        fork=None,
        archived=None,
    )


class _Trending(HTMLParser):
    """Read only article-level repository links and public display fields."""

    def __init__(self, period):
        super().__init__()
        self.period = period
        self.rows = []
        self.issues = []
        self.current = None
        self.count = 0

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        if tag == "article" and "Box-row" in attr.get("class", "").split():
            self.count += 1
            self.current = {"text": [], "description": [], "stars": [], "language": []}
            self.part = None
            self.heading = False
            return
        if self.current is None:
            return
        if tag in ("h2", "h3"):
            self.heading = True
        if tag == "a":
            link = attr.get("href") or ""
            if self.heading and link.startswith("/") and NAME.fullmatch(link[1:]):
                self.current["name"] = link[1:]
            if link == "/" + self.current.get("name", "") + "/stargazers":
                self.part = ("stars", "a")
            match = re.search(
                r'"repository_id"\s*:\s*"?(\d+)', attr.get("data-hydro-click") or ""
            )
            if match:
                self.current.setdefault("id", match[1])
        if tag == "p":
            self.part = ("description", "p")
        if attr.get("itemprop") == "programmingLanguage":
            self.part = ("language", tag)

    def handle_data(self, data):
        if self.current is None:
            return
        self.current["text"].append(data)
        if self.part:
            self.current[self.part[0]].append(data)

    def handle_endtag(self, tag):
        if self.current is None:
            return
        if tag in ("h2", "h3"):
            self.heading = False
        if self.part and self.part[1] == tag:
            self.part = None
        if tag != "article":
            return
        data, self.current = self.current, None
        if "name" not in data:
            self.issues.append("missing project at rank " + str(self.count))
            return
        row = _row(data["name"], self.count)
        row["id"] = data.get("id")
        row["description"] = " ".join("".join(data["description"]).split())
        row["language"] = "".join(data["language"]).strip()
        stars = "".join(data["stars"]).strip()
        if re.fullmatch(r"[0-9]+(?:,[0-9]{3})*", stars):
            row["stars"] = int(stars.replace(",", ""))
        text = " ".join(" ".join(data["text"]).split())
        suffix = "today" if self.period == "daily" else "this week"
        # Do not translate rounded labels (e.g. 1.2k) to fake exact counts.
        found = re.search(
            r"(?<![\w.,])([0-9]+(?:,[0-9]{3})*) stars? " + suffix + r"\b", text
        )
        if found:
            row["delta"] = int(found[1].replace(",", ""))
        self.rows.append(row)


def _trending(period, meta):
    parser = _Trending(period)
    parser.feed(_get(meta["url"]))
    parser.close()
    meta["articles"] = parser.count
    if not parser.rows:
        raise ValueError("Trending page contained no parseable repositories")
    if parser.issues:
        meta["error"] = "; ".join(parser.issues)
    if len({r["name"].casefold() for r in parser.rows}) != len(parser.rows):
        meta["error"] = "Repeated repositories on Trending"
    meta["exact_deltas"] = sum(r["delta"] is not None for r in parser.rows)
    return parser.rows


def _new(params, meta):
    result = _search(params)
    total = result["total_count"]
    meta["total_count"] = total
    meta["incomplete_results"] = result["incomplete_results"]
    rows = []
    limit = int(params["per_page"])
    for pos, item in enumerate(result["items"][:limit], 1):
        if (
            item.get("private") is not False
            or item.get("visibility") != "public"
            or item.get("fork") is not False
        ):
            continue
        created = stamp(
            datetime.fromisoformat(item["created_at"].replace("Z", "+00:00"))
        )
        if "since" in meta and not meta["since"] <= created <= meta["until"]:
            continue
        row = _row(item["full_name"], pos)
        license_id = (item.get("license") or {}).get("spdx_id")
        row.update(
            id=str(int(item["id"])),
            stars=int(item["stargazers_count"]),
            language=item.get("language") or "",
            description=item.get("description") or "",
            created=created,
            fork=False,
            archived=item.get("archived"),
            license=None if license_id in ("NOASSERTION", "", None) else license_id,
        )
        rows.append(row)
    if result["incomplete_results"]:
        meta["error"] = "REST search reported incomplete results"
    if len({r["id"] for r in rows}) != min(limit, total):
        meta["error"] = "Unexpected or incomplete public result count"
    if any(prev["stars"] < nxt["stars"] for prev, nxt in zip(rows, rows[1:])):
        meta["error"] = "Search results were not ordered by total stars"
    return rows


def search_public(query, limit=100):
    """Return up to 100 public non-forks by total stars; reject partial responses.

    Supply keywords or GitHub search qualifiers such as language:Python.
    Query text will be sent to GitHub and retained in the source URLs.
    """
    if not isinstance(query, str) or not query.strip() or len(query) > 220:
        raise ValueError("Expected 1–220 public query characters")
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Search limit must be between 1 and 100")
    if re.search(r"(?:^|\s)(?:-?(?:is|fork|visibility):|OR\b|NOT\b)", query, re.I):
        raise ValueError("Do not override public non-fork scope")
    params = dict(
        q="is:public fork:false " + query.strip(),
        sort="stars",
        order="desc",
        per_page=limit,
    )
    meta = {}
    try:
        rows = _new(params, meta)
    except (
        ValueError,
        KeyError,
        IndexError,
        TypeError,
        AttributeError,
        OSError,
        subprocess.SubprocessError,
        HTTPException,
    ):
        raise RuntimeError("GitHub public search unavailable") from None
    if meta.get("error"):
        raise RuntimeError(meta["error"])
    url = API + "search/repositories?" + urlencode(params)
    when = stamp()
    for row in rows:
        row.update(source="search", source_url=url, fetched_at=when)
    return rows


def collect():
    """Use a shared cutoff for both rolling creation windows. Errors are per source."""
    cutoff = datetime.now(UTC).replace(microsecond=0)
    report = dict(as_of=stamp(cutoff), sources={}, rows=[])
    for source in ("trending_daily", "trending_weekly", "new_7d", "new_30d"):
        meta = dict(ok=False, error="", count=0)
        report["sources"][source] = meta
        try:
            if source.startswith("trending_"):
                period = source.split("_")[1]
                meta.update(
                    url=BASE + "trending?since=" + period,
                    period=period,
                    metric="GitHub Trending display order",
                    delta_unit=period,
                )
                rows = _trending(period, meta)
            else:
                days = int(source[4:-1])
                since = stamp(cutoff - timedelta(days=days))
                until = stamp(cutoff)
                params = dict(
                    q=f"is:public fork:false created:{since}..{until}",
                    sort="stars",
                    order="desc",
                    per_page=100,
                )
                meta.update(
                    url=API + "search/repositories?" + urlencode(params),
                    since=since,
                    until=until,
                    metric="total stars, descending",
                    query=params["q"],
                    delta_unit=None,
                )
                rows = _new(params, meta)
            meta["count"] = len(rows)
            meta["ok"] = not meta["error"]
            meta["fetched_at"] = stamp()
            for row in rows:
                row.update(
                    source=source, source_url=meta["url"], fetched_at=meta["fetched_at"]
                )
                report["rows"].append(row)
        except HTTPError as exc:
            meta["error"] = "HTTP " + str(exc.code)
        except RuntimeError as exc:
            meta["error"] = str(exc)
        except (
            ValueError,
            KeyError,
            IndexError,
            TypeError,
            AttributeError,
            OSError,
            subprocess.SubprocessError,
            HTTPException,
        ) as exc:
            meta["error"] = (
                type(exc).__name__ + " while retrieving or parsing public data"
            )
        meta.setdefault("fetched_at", stamp())
    report["complete"] = all(m["ok"] for m in report["sources"].values())
    report["finished"] = stamp()
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    data = collect()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=args.out.parent, mode="w", encoding="utf8", delete=False
    ) as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write("\n")
    os.replace(stream.name, args.out)
    for source, m in data["sources"].items():
        print(source, m["count"], m["error"] or "OK")
    return 0 if data["complete"] else (3 if data["rows"] else 2)


if __name__ == "__main__":
    sys.exit(main())
