#!/usr/bin/env python3
"""Fetch the public ResearchMap record in the JSONL export format.

The public ResearchMap API (https://api.researchmap.jp/<permalink>) returns the
same fields as the manual JSONL export from the ResearchMap web interface, only
wrapped differently.  This script re-wraps every record as

    {"insert": {"type": ..., "id": ..., "user_id": ...}, "merge": {...}}

so that scripts/merge_researchmap.py reads the result unchanged.

The API returns only items whose visibility is public.  Since the ResearchMap
merge never deletes records, items known only from an older export survive in
the YAML database even if they are absent here.

Usage:
    python3 scripts/fetch_researchmap.py                 # write sources/rm_researchers.jsonl
    python3 scripts/fetch_researchmap.py --compare       # only report differences
    python3 scripts/fetch_researchmap.py -o other.jsonl  # write elsewhere

Only the Python standard library is used.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urljoin

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT = ROOT / "sources" / "rm_researchers.jsonl"
DEFAULT_PERMALINK = "o-morikawa"
DEFAULT_API = "https://api.researchmap.jp"
PAGE_SIZE = 100
MAX_PAGES = 200

# Order of record types in the manual export; kept so that the fetched file
# differs from an earlier export only where the data differ.
TYPE_ORDER = [
    "research_experience",
    "research_interests",
    "research_areas",
    "education",
    "committee_memberships",
    "awards",
    "published_papers",
    "misc",
    "presentations",
    "teaching_experience",
    "association_memberships",
    "works",
    "research_projects",
    "social_contribution",
    "media_coverage",
    "academic_contribution",
    "others",
]


class FetchError(RuntimeError):
    pass


def get_json(url: str, timeout: float) -> dict:
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "o-morikawa.github.io research-database build",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.load(response)
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise FetchError(f"{url}: {exc}") from exc


def strip_bookkeeping(obj):
    """Drop the API's bookkeeping keys ("rm:...") at every level."""
    if isinstance(obj, dict):
        return {k: strip_bookkeeping(v) for k, v in obj.items() if not k.startswith("rm:")}
    if isinstance(obj, list):
        return [strip_bookkeeping(v) for v in obj]
    return obj


def merge_part(record: dict) -> dict:
    """Record body as in the export.

    Top-level JSON-LD keys (@id, @type, @reverse, @context, @graph) belong to the
    API envelope and are dropped; nested ones such as see_also[].@id are data.
    """
    body = {k: v for k, v in record.items() if not k.startswith("@")}
    return strip_bookkeeping(body)


def fetch_type(api: str, permalink: str, rtype: str, timeout: float, delay: float) -> list[dict]:
    url = f"{api}/{permalink}/{rtype}?limit={PAGE_SIZE}&start=1"
    items: list[dict] = []
    total = None
    seen: set[str] = set()
    for _ in range(MAX_PAGES):
        if url in seen:
            raise FetchError(f"{rtype}: pagination loops at {url}")
        seen.add(url)
        data = get_json(url, timeout)
        if total is None:
            total = data.get("total_items")
        items.extend(data.get("items") or [])
        nxt = ((data.get("_links") or {}).get("next") or {}).get("href")
        if not nxt:
            break
        url = urljoin(url, nxt)
        time.sleep(delay)
    else:
        raise FetchError(f"{rtype}: more than {MAX_PAGES} pages")
    if total is not None and len(items) != total:
        raise FetchError(f"{rtype}: got {len(items)} items, API reports {total}")
    return items


def fetch_all(api: str, permalink: str, timeout: float, delay: float) -> list[dict]:
    root = get_json(f"{api}/{permalink}", timeout)
    user_id = root.get("rm:user_id")
    if not user_id or root.get("@type") != "researchers":
        raise FetchError(f"{api}/{permalink}: not a researcher record")

    lines = [{"insert": {"type": "researchers", "id": user_id}, "merge": merge_part(root)}]

    graph_types = [g.get("@type") for g in root.get("@graph") or [] if g.get("@type")]
    if not graph_types:
        raise FetchError(f"{api}/{permalink}: no achievement types listed in @graph")
    rank = {t: i for i, t in enumerate(TYPE_ORDER)}
    types = sorted(dict.fromkeys(graph_types), key=lambda t: rank.get(t, len(rank)))

    for rtype in types:
        time.sleep(delay)
        for item in fetch_type(api, permalink, rtype, timeout, delay):
            if item.get("@type", rtype) != rtype:
                raise FetchError(f"{rtype}: item of type {item.get('@type')}")
            insert = {"type": rtype, "id": item.get("rm:id"), "user_id": item.get("rm:user_id", user_id)}
            if not insert["id"]:
                raise FetchError(f"{rtype}: item without rm:id")
            lines.append({"insert": insert, "merge": merge_part(item)})
    return lines


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def key(record: dict) -> tuple[str, str]:
    return record["insert"]["type"], str(record["insert"]["id"])


def report(old: list[dict], new: list[dict]) -> None:
    old_map = {key(r): r for r in old}
    new_map = {key(r): r for r in new}
    types = list(dict.fromkeys([k[0] for k in old_map] + [k[0] for k in new_map]))
    print(f"{'type':26s} {'old':>5s} {'new':>5s} {'added':>6s} {'gone':>5s} {'changed':>8s}")
    for rtype in types:
        o = {k for k in old_map if k[0] == rtype}
        n = {k for k in new_map if k[0] == rtype}
        changed = sum(old_map[k] != new_map[k] for k in o & n)
        print(f"{rtype:26s} {len(o):5d} {len(n):5d} {len(n - o):6d} {len(o - n):5d} {changed:8d}")
    gone = [k for k in old_map if k not in new_map]
    if gone:
        print("\nIn the existing file but not returned by the API (kept by the merge):")
        for rtype, rid in gone:
            print(f"  {rtype} {rid}")


def write_jsonl(path: Path, lines: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            for record in lines:
                # Compact separators, as in the manual export.
                handle.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("-o", "--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--permalink", default=DEFAULT_PERMALINK)
    parser.add_argument("--api", default=DEFAULT_API, help="API base URL (for testing)")
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--delay", type=float, default=0.2, help="seconds between requests")
    parser.add_argument("--compare", action="store_true", help="report differences, write nothing")
    parser.add_argument("--force", action="store_true", help="write even if far fewer records than before")
    args = parser.parse_args()

    try:
        new = fetch_all(args.api.rstrip("/"), args.permalink, args.timeout, args.delay)
    except FetchError as exc:
        print(f"fetch_researchmap: {exc}", file=sys.stderr)
        return 2

    old = read_jsonl(args.output)
    if args.compare:
        report(old, new)
        return 0

    if old and len(new) < len(old) // 2 and not args.force:
        print(
            f"fetch_researchmap: API returned {len(new)} records, the existing file has {len(old)}; "
            "not overwriting (use --force to override)",
            file=sys.stderr,
        )
        return 3

    write_jsonl(args.output, new)
    print(f"fetch_researchmap: wrote {len(new)} records to {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
