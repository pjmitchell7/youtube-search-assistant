"""Command-line interface for YouTube Search Assistant."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from youtube_search_assistant.find import parse_date
from youtube_search_assistant.governor import get_resource_governor
from youtube_search_assistant.ingest import default_cache_root, ingest_video
from youtube_search_assistant.research import discover


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="youtube-search-assistant",
        description="Resource-aware YouTube discovery and transcript research engine for agents & developers.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # Subcommand: research
    research_parser = subparsers.add_parser("research", help="Discover and plan research across YouTube videos")
    research_parser.add_argument("--objective", required=True, help="Research topic or technical question")
    research_parser.add_argument("--after", help="Inclusive earliest upload date (YYYY-MM-DD)")
    research_parser.add_argument("--before", help="Inclusive latest upload date (YYYY-MM-DD)")
    research_parser.add_argument("--search-per-query", type=int, default=12, help="Search candidates per query variant")
    research_parser.add_argument("--result-limit", type=int, default=12, help="Shortlist candidate limit")

    # Subcommand: ingest
    ingest_parser = subparsers.add_parser("ingest", help="Ingest and parse full captions for a specific video")
    ingest_parser.add_argument("url", help="YouTube video or playlist URL")
    ingest_parser.add_argument("--cache-dir", help="Custom cache directory")
    ingest_parser.add_argument("--force", action="store_true", help="Force re-download and ignore cache")
    ingest_parser.add_argument("--metadata-only", action="store_true", help="Fetch metadata without downloading transcript")

    # Subcommand: status
    subparsers.add_parser("status", help="Inspect local OS hardware telemetry and governor budget")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "status":
        gov = get_resource_governor()
        budget = gov.update()
        print(
            json.dumps(
                {
                    "system_state": budget.state.value,
                    "max_worker_concurrency": budget.max_worker_concurrency,
                    "max_network_downloads": budget.max_network_downloads,
                    "smoothed_load_pct": budget.smoothed_load_pct,
                    "available_ram_gb": budget.available_ram_gb,
                    "allow_local_whisper": budget.allow_local_whisper,
                    "chunk_target_seconds": budget.chunk_target_seconds,
                },
                indent=2,
            )
        )
        return 0

    if args.command == "research":
        after, before = parse_date(args.after), parse_date(args.before)
        if after and before and after > before:
            parser.error("--after cannot be later than --before")
        result = discover(
            objective=args.objective,
            after=after,
            before=before,
            search_per_query=args.search_per_query,
            result_limit=args.result_limit,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "ingest":
        cache_dir = Path(args.cache_dir).expanduser().resolve() if args.cache_dir else default_cache_root()
        result = ingest_video(
            url=args.url,
            cache_root=cache_dir,
            preferred_languages=["en"],
            force=args.force,
            metadata_only=args.metadata_only,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
