#!/usr/bin/env python3
"""Build an adaptive, compute-aware candidate set and execution plan for YouTube research."""

from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import date
from typing import Any

from youtube_search_assistant.find import date_score, enrich_entries, parse_date, search_entries, similarity, tokens
from youtube_search_assistant.governor import get_resource_governor
from youtube_search_assistant.ingest import CaptureLogger, format_timestamp

SCRIPT_VERSION = "2.0.0"
SENSATIONAL = {"shocking", "secret", "destroyed", "exposed", "insane", "must watch", "they lied"}


def query_variants(objective: str) -> list[str]:
    normalized = " ".join(objective.split())
    if not normalized:
        raise ValueError("Research objective cannot be empty.")
    variants = [normalized, f"{normalized} explained", f"{normalized} analysis evidence"]
    result: list[str] = []
    for item in variants:
        if item.casefold() not in {existing.casefold() for existing in result}:
            result.append(item)
    return result


def plan_video_partitions(duration_seconds: int, target_slice_seconds: int = 2400) -> list[dict[str, Any]]:
    """Calculates vertical time-slices for longform videos (>45m) with 30s context halos."""
    if duration_seconds <= 2700:  # <= 45 minutes: single worker
        return [
            {
                "partition_index": 1,
                "start_seconds": 0,
                "end_seconds": duration_seconds,
                "start_label": "00:00",
                "end_label": format_timestamp(duration_seconds),
                "strategy": "full_video",
            }
        ]

    slices: list[dict[str, Any]] = []
    current_start = 0
    idx = 1
    while current_start < duration_seconds:
        current_end = min(duration_seconds, current_start + target_slice_seconds)
        slices.append(
            {
                "partition_index": idx,
                "start_seconds": current_start,
                "end_seconds": current_end,
                "start_label": format_timestamp(current_start),
                "end_label": format_timestamp(current_end),
                "halo_pre_seconds": 30 if current_start > 0 else 0,
                "halo_post_seconds": 30 if current_end < duration_seconds else 0,
                "strategy": "vertical_slice",
            }
        )
        current_start = current_end
        idx += 1
    return slices


def research_score(
    candidate: dict[str, Any], objective: str, after: date | None, before: date | None
) -> dict[str, Any]:
    title = candidate.get("title", "")
    description = candidate.get("description", "")[:2000]
    relevance = max(similarity(objective, title), similarity(objective, f"{title} {description}"))
    objective_tokens = tokens(objective)
    content_tokens = tokens(f"{title} {description}")
    coverage = len(objective_tokens & content_tokens) / len(objective_tokens) if objective_tokens else 0.0
    relevance = min(1.0, 0.7 * relevance + 0.3 * coverage)
    freshness, inside_window = date_score(candidate.get("upload_date"), after, before)
    duration = int(candidate.get("duration_seconds") or 0)
    depth = 1.0 if 480 <= duration <= 10800 else 0.55 if duration > 0 else 0.25
    followers = math.log1p(int(candidate.get("channel_follower_count") or 0)) / math.log1p(5_000_000)
    views = math.log1p(int(candidate.get("view_count") or 0)) / math.log1p(10_000_000)
    prominence = min(1.0, 0.55 * followers + 0.45 * views)
    lower_title = title.casefold()
    sensational_hits = sum(1 for phrase in SENSATIONAL if phrase in lower_title)
    punctuation_penalty = min(1.0, max(0, title.count("!") - 1) / 4)
    hype_penalty = min(1.0, 0.35 * sensational_hits + 0.4 * punctuation_penalty)
    score = 100 * (0.58 * relevance + 0.17 * freshness + 0.15 * depth + 0.10 * prominence - 0.10 * hype_penalty)

    # Attach vertical partition plan if duration > 45 minutes
    partition_plan = plan_video_partitions(duration)

    return {
        **candidate,
        "research_score": round(score, 2),
        "signals": {
            "relevance": round(relevance, 4),
            "freshness": round(freshness, 4),
            "depth_proxy": round(depth, 4),
            "prominence_tiebreaker": round(prominence, 4),
            "hype_penalty": round(hype_penalty, 4),
            "inside_date_window": inside_window,
        },
        "partition_plan": partition_plan,
    }


def apply_window_filter(
    ranked: list[dict[str, Any]], after: date | None, before: date | None
) -> tuple[list[dict[str, Any]], int]:
    if not after and not before:
        return ranked, 0
    accepted = [item for item in ranked if item["signals"]["inside_date_window"] is True]
    return accepted, len(ranked) - len(accepted)


def discover(
    objective: str,
    after: date | None = None,
    before: date | None = None,
    search_per_query: int = 12,
    result_limit: int = 12,
) -> dict[str, Any]:
    if not 3 <= search_per_query <= 30:
        raise ValueError("search_per_query must be between 3 and 30")
    if not 1 <= result_limit <= 30:
        raise ValueError("result_limit must be between 1 and 30")
    if after and before and after > before:
        raise ValueError("after cannot be later than before")

    logger = CaptureLogger()
    governor = get_resource_governor()
    budget = governor.update()

    queries = query_variants(objective)
    deduplicated: dict[str, dict[str, Any]] = {}
    for query in queries:
        for entry in search_entries(query, search_per_query, logger):
            key = str(entry.get("id") or entry.get("url"))
            if key and key not in deduplicated:
                deduplicated[key] = entry
    preliminary = [research_score(item, objective, after, before) for item in deduplicated.values()]
    preliminary.sort(key=lambda item: (item["research_score"], item["signals"]["relevance"]), reverse=True)
    if after or before:
        preliminary = [item for item in preliminary if item["signals"]["inside_date_window"] is not False]

    # Verify only the shortlist
    verified = enrich_entries(preliminary, result_limit, logger)
    ranked = [research_score(item, objective, after, before) for item in verified]
    ranked.sort(key=lambda item: (item["research_score"], item["signals"]["relevance"]), reverse=True)
    ranked, excluded_by_date = apply_window_filter(ranked, after, before)

    selected_candidates = ranked[:result_limit]

    # Compute execution workload summary
    total_duration_sec = sum(int(c.get("duration_seconds") or 0) for c in selected_candidates)
    total_partitions = sum(len(c.get("partition_plan", [])) for c in selected_candidates)

    return {
        "schema_version": "2.0",
        "script_version": SCRIPT_VERSION,
        "objective": objective,
        "after": after.isoformat() if after else None,
        "before": before.isoformat() if before else None,
        "queries": queries,
        "candidate_count": len(ranked),
        "excluded_outside_date_window": excluded_by_date,
        "concurrency_plan": {
            "recommended_workers": budget.max_worker_concurrency,
            "max_network_downloads": budget.max_network_downloads,
            "system_state": budget.state.value,
            "smoothed_load_pct": budget.smoothed_load_pct,
            "available_ram_gb": budget.available_ram_gb,
            "allow_local_whisper": budget.allow_local_whisper,
            "total_workload_duration": format_timestamp(total_duration_sec),
            "total_partitions_to_execute": total_partitions,
        },
        "evidence_contract": {
            "required_fields": [
                "video_id",
                "timestamp_start",
                "timestamp_end",
                "claim_or_technique",
                "verbatim_quote",
                "confidence_score",
            ],
            "max_tokens_per_worker_summary": 400,
            "forbid_raw_transcript_echo": True,
        },
        "candidates": selected_candidates,
        "next_stage": (
            "fan-out parallel subagents across candidate partition_plans using evidence_contract"
            if selected_candidates
            else "refine the search once; do not substitute out-of-window videos without disclosure"
        ),
        "warnings": logger.warnings,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Discover, rank, and plan adaptive multi-agent YouTube research.")
    parser.add_argument("--objective", required=True)
    parser.add_argument("--after", help="Inclusive earliest upload date, YYYY-MM-DD")
    parser.add_argument("--before", help="Inclusive latest upload date, YYYY-MM-DD")
    parser.add_argument("--search-per-query", type=int, default=12)
    parser.add_argument("--result-limit", type=int, default=12)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not 3 <= args.search_per_query <= 30:
        parser.error("--search-per-query must be between 3 and 30")
    if not 1 <= args.result_limit <= 30:
        parser.error("--result-limit must be between 1 and 30")
    try:
        after, before = parse_date(args.after), parse_date(args.before)
        if after and before and after > before:
            parser.error("--after cannot be later than --before")
        print(
            json.dumps(
                discover(args.objective, after, before, args.search_per_query, args.result_limit),
                ensure_ascii=True,
                indent=2,
            )
        )
        return 0
    except Exception as exc:
        print(
            json.dumps(
                {"status": "error", "error_type": type(exc).__name__, "message": str(exc)}, ensure_ascii=True, indent=2
            ),
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
