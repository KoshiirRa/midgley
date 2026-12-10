#!/usr/bin/env python3
"""Lightweight ResearchShelf literature bridge for Midgley forecasting reviews."""

import argparse
import json
import os
import sys
import urllib.parse
import urllib.request
from pathlib import Path


def load_env() -> None:
    for candidate in [
        Path(__file__).resolve().parent.parent / ".env",
        Path("~/.config/researchshelf/keys.env").expanduser(),
    ]:
        if candidate.exists():
            for line in candidate.read_text(encoding="utf-8").splitlines():
                s = line.strip()
                if s and not s.startswith("#") and "=" in s:
                    k, v = s.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip().strip(chr(39) + chr(34)))


def request(path: str, method: str = "GET", payload=None) -> str:
    base = os.environ.get("RESEARCHSHELF_URL", "http://10.42.42.69:8340").rstrip("/")
    token = os.environ.get("RESEARCHSHELF_API_KEY") or os.environ.get("RESEARCHSHELF_API_KEY_MIDGLEY")
    if not token:
        sys.exit("Missing RESEARCHSHELF_API_KEY in .env or ~/.config/researchshelf/keys.env")
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        f"{base}{path}",
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.read().decode("utf-8")


def main() -> None:
    load_env()
    pid = os.environ.get("RESEARCHSHELF_PROJECT_ID", "1")
    lid = os.environ.get("RESEARCHSHELF_LIBRARY_ID", "1")

    parser = argparse.ArgumentParser(description="Midgley <-> ResearchShelf literature bridge")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("brief", help="Fetch Markdown project brief for model reviews")
    sub.add_parser("export-bib", help="Export BibTeX citations for MODEL_LEARNING.md")

    p_search = sub.add_parser("search", help="Full-text & metadata search in Midgley library")
    p_search.add_argument("query")

    p_sug = sub.add_parser("suggest", help="Submit a candidate paper to the Midgley project inbox")
    p_sug.add_argument("--title", required=True)
    p_sug.add_argument("--reason", required=True)
    p_sug.add_argument("--doi")
    p_sug.add_argument("--arxiv")
    p_sug.add_argument("--source", default="midgley-agent")

    args = parser.parse_args()
    if args.cmd == "brief":
        print(request(f"/api/projects/{pid}/brief"))
    elif args.cmd == "export-bib":
        print(request(f"/api/libraries/{lid}/export.bib"))
    elif args.cmd == "search":
        q = urllib.parse.quote(args.query)
        print(request(f"/api/libraries/{lid}/papers?q={q}"))
    elif args.cmd == "suggest":
        item = {"title": args.title, "reason": args.reason, "source": args.source}
        if args.doi:
            item["doi"] = args.doi
        if args.arxiv:
            item["arxiv_id"] = args.arxiv
        print(request(f"/api/projects/{pid}/suggestions", method="POST", payload=[item]))


if __name__ == "__main__":
    main()
