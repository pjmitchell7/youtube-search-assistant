"""Command-line interface for YouTube Search Assistant."""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from datetime import date
from pathlib import Path
from typing import Any

from youtube_search_assistant.find import find_videos, parse_date
from youtube_search_assistant.governor import get_resource_governor
from youtube_search_assistant.ingest import (
    default_cache_root,
    ingest_video,
    is_playlist_only_url,
    process_playlist,
)
from youtube_search_assistant.research import discover


def print_json(value: Any, *, error: bool = False) -> None:
    """Print portable JSON, including in legacy Windows consoles."""
    import sys

    print(json.dumps(value, ensure_ascii=True, indent=2), file=sys.stderr if error else sys.stdout)


def add_date_window(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--after", help="Inclusive earliest upload date (YYYY-MM-DD)")
    parser.add_argument("--before", help="Inclusive latest upload date (YYYY-MM-DD)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="youtube-search-assistant",
        description="Resource-aware YouTube discovery and transcript research for agents and developers.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    research_parser = subparsers.add_parser("research", help="Discover and plan research across YouTube videos")
    research_parser.add_argument("--objective", required=True, help="Research topic or technical question")
    add_date_window(research_parser)
    research_parser.add_argument("--search-per-query", type=int, default=12, help="Search candidates per query")
    research_parser.add_argument("--result-limit", type=int, default=12, help="Verified candidate limit")

    find_parser = subparsers.add_parser("find", help="Find a remembered video from fuzzy clues")
    find_parser.add_argument("--channel", required=True, help="Spoken or approximate channel name")
    find_parser.add_argument("--query", required=True, help="Remembered topic or idea")
    add_date_window(find_parser)
    find_parser.add_argument("--search-limit", type=int, default=24, help="Initial YouTube result count")
    find_parser.add_argument("--enrich-limit", type=int, default=8, help="Maximum candidates to verify")
    find_parser.add_argument("--result-limit", type=int, default=3, help="Maximum candidates when a match is ambiguous")

    ingest_parser = subparsers.add_parser("ingest", help="Cache video transcripts or register a playlist")
    ingest_parser.add_argument("url", help="YouTube video or playlist URL")
    ingest_parser.add_argument("--cache-dir", help="Custom cache directory")
    ingest_parser.add_argument("--languages", default="en,en-US,en-GB", help="Caption languages in priority order")
    ingest_parser.add_argument(
        "--playlist-mode",
        choices=("auto", "manifest", "next", "all"),
        default="auto",
        help="Playlist behavior; auto registers a pure playlist without ingesting every video",
    )
    ingest_parser.add_argument("--max-videos", type=int, default=10, help="Limit for --playlist-mode all")
    ingest_parser.add_argument("--force", action="store_true", help="Force refresh and ignore cache")
    ingest_parser.add_argument(
        "--metadata-only",
        action="store_true",
        help="Fetch metadata without downloading a transcript",
    )
    ingest_parser.add_argument(
        "--audio-fallback",
        choices=("never", "cached", "download"),
        default="cached",
        help="Speech-to-text fallback when captions are absent",
    )
    ingest_parser.add_argument("--whisper-model", default="auto", help="Local faster-whisper model")
    ingest_parser.add_argument(
        "--max-transcription-minutes",
        type=int,
        default=180,
        help="Safety limit for local speech-to-text",
    )

    subparsers.add_parser("status", help="Inspect local hardware telemetry and governor budget")
    return parser


def validate_date_window(args: argparse.Namespace, parser: argparse.ArgumentParser) -> tuple[date | None, date | None]:
    after, before = parse_date(args.after), parse_date(args.before)
    if after and before and after > before:
        parser.error("--after cannot be later than --before")
    return after, before


def run_command(args: argparse.Namespace, parser: argparse.ArgumentParser) -> dict[str, Any]:
    if args.command == "status":
        budget = get_resource_governor().update()
        return {
            "system_state": budget.state.value,
            "max_worker_concurrency": budget.max_worker_concurrency,
            "max_network_downloads": budget.max_network_downloads,
            "smoothed_load_pct": budget.smoothed_load_pct,
            "available_ram_gb": budget.available_ram_gb,
            "allow_local_whisper": budget.allow_local_whisper,
            "chunk_target_seconds": budget.chunk_target_seconds,
        }

    if args.command == "research":
        if not 3 <= args.search_per_query <= 30:
            parser.error("--search-per-query must be between 3 and 30")
        if not 1 <= args.result_limit <= 30:
            parser.error("--result-limit must be between 1 and 30")
        after, before = validate_date_window(args, parser)
        return discover(args.objective, after, before, args.search_per_query, args.result_limit)

    if args.command == "find":
        if not 1 <= args.search_limit <= 100:
            parser.error("--search-limit must be between 1 and 100")
        if not 1 <= args.enrich_limit <= 30:
            parser.error("--enrich-limit must be between 1 and 30")
        if not 1 <= args.result_limit <= 10:
            parser.error("--result-limit must be between 1 and 10")
        after, before = validate_date_window(args, parser)
        return find_videos(
            args.channel,
            args.query,
            after,
            before,
            search_limit=args.search_limit,
            enrich_limit=args.enrich_limit,
            result_limit=args.result_limit,
        )

    if args.command == "ingest":
        if not 1 <= args.max_videos <= 100:
            parser.error("--max-videos must be between 1 and 100")
        if args.max_transcription_minutes < 1:
            parser.error("--max-transcription-minutes must be positive")
        languages = [item.strip() for item in args.languages.split(",") if item.strip()]
        if not languages:
            parser.error("--languages must contain at least one language")
        cache_dir = Path(args.cache_dir).expanduser().resolve() if args.cache_dir else default_cache_root()
        mode = "manifest" if args.playlist_mode == "auto" and is_playlist_only_url(args.url) else args.playlist_mode
        if mode == "auto":
            mode = "video"
        if mode == "video":
            return ingest_video(
                args.url,
                cache_dir,
                languages,
                force=args.force,
                metadata_only=args.metadata_only,
                audio_fallback=args.audio_fallback,
                whisper_model=args.whisper_model,
                max_transcription_minutes=args.max_transcription_minutes,
            )
        return process_playlist(
            args.url,
            cache_dir,
            mode,
            languages,
            max_videos=args.max_videos,
            force=args.force,
            metadata_only=args.metadata_only,
            audio_fallback=args.audio_fallback,
            whisper_model=args.whisper_model,
            max_transcription_minutes=args.max_transcription_minutes,
        )

    raise RuntimeError(f"Unsupported command: {args.command}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        print_json(run_command(args, parser))
        return 0
    except Exception as exc:  # Keep failures useful to both people and agents.
        print_json(
            {"status": "error", "error_type": type(exc).__name__, "message": str(exc)},
            error=True,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
