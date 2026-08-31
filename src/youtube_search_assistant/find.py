#!/usr/bin/env python3
"""Find a remembered YouTube video from fuzzy channel and topic clues."""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
import unicodedata
from datetime import date, datetime
from difflib import SequenceMatcher
from typing import Any

from youtube_search_assistant.ingest import CaptureLogger, normalized_date, ydl_options, yt_dlp

SCRIPT_VERSION = "1.2.0"
STOPWORDS = {
    "a",
    "an",
    "and",
    "are",
    "as",
    "at",
    "be",
    "but",
    "by",
    "for",
    "from",
    "had",
    "has",
    "have",
    "he",
    "her",
    "his",
    "how",
    "i",
    "in",
    "into",
    "is",
    "it",
    "its",
    "me",
    "my",
    "of",
    "on",
    "or",
    "our",
    "she",
    "that",
    "the",
    "their",
    "they",
    "this",
    "to",
    "video",
    "was",
    "we",
    "what",
    "when",
    "where",
    "which",
    "who",
    "why",
    "with",
    "you",
    "your",
}
CHANNEL_NOISE = {"official", "youtube", "channel"}


def normalize_text(value: str) -> str:
    value = unicodedata.normalize("NFKD", value or "")
    value = "".join(character for character in value if not unicodedata.combining(character))
    value = value.casefold().replace("&", " and ")
    value = re.sub(r"[^\w]+", " ", value, flags=re.UNICODE)
    return re.sub(r"\s+", " ", value).strip()


def tokens(value: str, *, channel: bool = False) -> set[str]:
    words = set(normalize_text(value).split())
    words -= STOPWORDS
    if channel:
        words -= CHANNEL_NOISE
    return words


def similarity(left: str, right: str, *, channel: bool = False) -> float:
    left_normalized = normalize_text(left)
    right_normalized = normalize_text(right)
    if not left_normalized or not right_normalized:
        return 0.0
    if channel:
        left_compact = left_normalized.replace(" ", "")
        right_compact = right_normalized.replace(" ", "")
        if left_compact == right_compact:
            return 1.0
    sequence = SequenceMatcher(None, left_normalized, right_normalized).ratio()
    if channel:
        sequence = max(sequence, SequenceMatcher(None, left_compact, right_compact).ratio())
    left_tokens = tokens(left, channel=channel)
    right_tokens = tokens(right, channel=channel)
    union = left_tokens | right_tokens
    jaccard = len(left_tokens & right_tokens) / len(union) if union else 0.0
    containment = 1.0 if left_normalized in right_normalized or right_normalized in left_normalized else 0.0
    if channel and (left_compact in right_compact or right_compact in left_compact):
        containment = 1.0
    return min(1.0, 0.5 * sequence + 0.35 * jaccard + 0.15 * containment)


def parse_date(value: str | None) -> date | None:
    if not value:
        return None
    return datetime.strptime(value, "%Y-%m-%d").date()


def date_score(upload_date: str | None, after: date | None, before: date | None) -> tuple[float, bool | None]:
    if not after and not before:
        return 0.75, None
    parsed = parse_date(upload_date)
    if not parsed:
        return 0.25, None
    inside = (not after or parsed >= after) and (not before or parsed <= before)
    if inside:
        return 1.0, True
    distance = 0
    if after and parsed < after:
        distance = (after - parsed).days
    elif before and parsed > before:
        distance = (parsed - before).days
    return max(0.0, 0.4 - min(distance, 30) / 75.0), False


def video_url(entry: dict[str, Any]) -> str | None:
    url = entry.get("webpage_url") or entry.get("url")
    if isinstance(url, str) and url.startswith(("http://", "https://")):
        return url
    video_id = entry.get("id") or url
    return f"https://www.youtube.com/watch?v={video_id}" if video_id else None


def clean_entry(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": entry.get("id"),
        "title": entry.get("title") or "",
        "url": video_url(entry),
        "channel": entry.get("channel") or entry.get("uploader") or "",
        "channel_id": entry.get("channel_id") or entry.get("uploader_id"),
        "channel_url": entry.get("channel_url") or entry.get("uploader_url"),
        "handle": entry.get("channel_handle") or entry.get("uploader_id") or "",
        "upload_date": normalized_date(entry.get("upload_date")),
        "duration_seconds": entry.get("duration"),
        "view_count": entry.get("view_count") or 0,
        "channel_follower_count": entry.get("channel_follower_count") or 0,
        "description": entry.get("description") or "",
        "live_status": entry.get("live_status"),
    }


def channel_fit(candidate: dict[str, Any], spoken_channel: str) -> float:
    name_score = similarity(spoken_channel, candidate.get("channel", ""), channel=True)
    handle_score = similarity(spoken_channel, candidate.get("handle", ""), channel=True)
    return max(name_score, handle_score)


def topic_fit(candidate: dict[str, Any], remembered_idea: str) -> float:
    title = candidate.get("title", "")
    description = candidate.get("description", "")[:1500]
    title_score = similarity(remembered_idea, title)
    combined_score = similarity(remembered_idea, f"{title} {description}")
    query_tokens = tokens(remembered_idea)
    content_tokens = tokens(f"{title} {description}")
    coverage = len(query_tokens & content_tokens) / len(query_tokens) if query_tokens else 0.0
    return min(1.0, 0.5 * title_score + 0.3 * combined_score + 0.2 * coverage)


def popularity_score(candidate: dict[str, Any], maximum_views: int, maximum_followers: int) -> float:
    views = math.log1p(int(candidate.get("view_count") or 0))
    followers = math.log1p(int(candidate.get("channel_follower_count") or 0))
    view_base = math.log1p(maximum_views) or 1.0
    follower_base = math.log1p(maximum_followers) or 1.0
    return min(1.0, 0.55 * views / view_base + 0.45 * followers / follower_base)


def rank_candidates(
    candidates: list[dict[str, Any]],
    spoken_channel: str,
    remembered_idea: str,
    after: date | None,
    before: date | None,
) -> list[dict[str, Any]]:
    maximum_views = max((int(item.get("view_count") or 0) for item in candidates), default=0)
    maximum_followers = max((int(item.get("channel_follower_count") or 0) for item in candidates), default=0)
    ranked: list[dict[str, Any]] = []
    for candidate in candidates:
        channel_score = channel_fit(candidate, spoken_channel)
        semantic_score = topic_fit(candidate, remembered_idea)
        temporal_score, inside_window = date_score(candidate.get("upload_date"), after, before)
        popularity = popularity_score(candidate, maximum_views, maximum_followers)
        total = 100 * (0.44 * channel_score + 0.39 * semantic_score + 0.12 * temporal_score + 0.05 * popularity)
        reasons = []
        if channel_score >= 0.8:
            reasons.append("channel name or handle is a close match")
        elif channel_score >= 0.55:
            reasons.append("channel identity is plausible")
        if semantic_score >= 0.55:
            reasons.append("title and description fit the remembered idea")
        elif semantic_score >= 0.3:
            reasons.append("content partially fits the remembered idea")
        if inside_window is True:
            reasons.append("upload date is inside the requested range")
        elif inside_window is False:
            reasons.append("upload date is outside the literal range")
        if popularity >= 0.7:
            reasons.append("prominence supports it as a tie-breaker")
        ranked.append(
            {
                **candidate,
                "score": round(total, 2),
                "signals": {
                    "channel_identity": round(channel_score, 4),
                    "topic_fit": round(semantic_score, 4),
                    "date_fit": round(temporal_score, 4),
                    "popularity_tiebreaker": round(popularity, 4),
                    "inside_date_window": inside_window,
                },
                "reason": "; ".join(reasons) or "weak combined match",
            }
        )
    ranked.sort(
        key=lambda item: (
            item["score"],
            item["signals"]["channel_identity"],
            item["signals"]["topic_fit"],
            item.get("view_count") or 0,
        ),
        reverse=True,
    )
    return ranked


def apply_window_filter(
    ranked: list[dict[str, Any]], after: date | None, before: date | None
) -> tuple[list[dict[str, Any]], int]:
    if not after and not before:
        return ranked, 0
    accepted = [item for item in ranked if item["signals"]["inside_date_window"] is True]
    return accepted, len(ranked) - len(accepted)


def search_entries(search_query: str, limit: int, logger: CaptureLogger) -> list[dict[str, Any]]:
    options = ydl_options(logger, playlist=True)
    options["playlistend"] = limit
    with yt_dlp.YoutubeDL(options) as ydl:
        result = ydl.extract_info(f"ytsearch{limit}:{search_query}", download=False)
    return [clean_entry(entry) for entry in (result or {}).get("entries", []) if entry]


def enrich_entries(entries: list[dict[str, Any]], limit: int, logger: CaptureLogger) -> list[dict[str, Any]]:
    enriched: list[dict[str, Any]] = []
    options = ydl_options(logger)
    with yt_dlp.YoutubeDL(options) as ydl:
        for entry in entries[:limit]:
            if not entry.get("url"):
                continue
            try:
                metadata = ydl.extract_info(entry["url"], download=False)
                enriched.append(clean_entry(metadata))
            except Exception as exc:
                logger.warning(f"Could not verify {entry.get('title') or entry.get('id')}: {exc}")
                enriched.append(entry)
    return enriched


def channel_candidates(videos: list[dict[str, Any]], spoken_channel: str) -> list[dict[str, Any]]:
    grouped: dict[str, dict[str, Any]] = {}
    for video in videos:
        key = str(video.get("channel_id") or normalize_text(video.get("channel", "")))
        if not key:
            continue
        group = grouped.setdefault(
            key,
            {
                "channel": video.get("channel"),
                "channel_id": video.get("channel_id"),
                "channel_url": video.get("channel_url"),
                "handle": video.get("handle"),
                "result_count": 0,
                "max_view_count": 0,
                "follower_count": 0,
            },
        )
        group["result_count"] += 1
        group["max_view_count"] = max(group["max_view_count"], int(video.get("view_count") or 0))
        group["follower_count"] = max(group["follower_count"], int(video.get("channel_follower_count") or 0))
    for group in grouped.values():
        group["identity_score"] = round(
            max(
                similarity(spoken_channel, group.get("channel", ""), channel=True),
                similarity(spoken_channel, group.get("handle", ""), channel=True),
            ),
            4,
        )
    return sorted(
        grouped.values(),
        key=lambda item: (item["identity_score"], item["result_count"], item["follower_count"]),
        reverse=True,
    )[:5]


def assess_match(ranked: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarize whether the leading candidate is decisive enough to stop."""
    top_score = ranked[0]["score"] if ranked else 0.0
    runner_up_score = ranked[1]["score"] if len(ranked) > 1 else 0.0
    margin = round(top_score - runner_up_score, 2)
    if ranked and top_score >= 70 and margin >= 8 and ranked[0]["signals"]["channel_identity"] >= 0.75:
        confidence = "high"
    elif ranked and top_score >= 55:
        confidence = "medium"
    else:
        confidence = "low"
    return {
        "confidence": confidence,
        "top_score_margin": margin,
        "ambiguous": confidence != "high" or margin < 8,
    }


def find_videos(
    spoken_channel: str,
    remembered_idea: str,
    after: date | None = None,
    before: date | None = None,
    *,
    search_limit: int = 24,
    enrich_limit: int = 8,
    result_limit: int = 3,
) -> dict[str, Any]:
    spoken_channel = " ".join(spoken_channel.split())
    remembered_idea = " ".join(remembered_idea.split())
    if not spoken_channel:
        raise ValueError("spoken_channel cannot be empty")
    if not remembered_idea:
        raise ValueError("remembered_idea cannot be empty")
    if not 1 <= search_limit <= 100:
        raise ValueError("search_limit must be between 1 and 100")
    if not 1 <= enrich_limit <= 30:
        raise ValueError("enrich_limit must be between 1 and 30")
    if not 1 <= result_limit <= 10:
        raise ValueError("result_limit must be between 1 and 10")
    if after and before and after > before:
        raise ValueError("after cannot be later than before")
    if yt_dlp is None:
        raise RuntimeError("yt-dlp is required for YouTube discovery.")
    logger = CaptureLogger()
    raw = search_entries(f"{remembered_idea} {spoken_channel}", search_limit, logger)
    raw.extend(search_entries(spoken_channel, max(10, search_limit // 3), logger))
    deduplicated: dict[str, dict[str, Any]] = {}
    for entry in raw:
        key = str(entry.get("id") or entry.get("url"))
        if key and key not in deduplicated:
            deduplicated[key] = entry
    preliminary = rank_candidates(list(deduplicated.values()), spoken_channel, remembered_idea, after, before)
    fast_pass_limit = min(4, enrich_limit)
    verified = enrich_entries(preliminary, fast_pass_limit, logger)
    ranked = rank_candidates(verified, spoken_channel, remembered_idea, after, before)
    ranked, excluded_by_date = apply_window_filter(ranked, after, before)
    assessment = assess_match(ranked)
    expanded = False
    if assessment["confidence"] != "high" and enrich_limit > fast_pass_limit and len(preliminary) > fast_pass_limit:
        remaining_limit = min(enrich_limit, len(preliminary)) - fast_pass_limit
        verified.extend(
            enrich_entries(
                preliminary[fast_pass_limit:enrich_limit],
                remaining_limit,
                logger,
            )
        )
        ranked = rank_candidates(verified, spoken_channel, remembered_idea, after, before)
        ranked, excluded_by_date = apply_window_filter(ranked, after, before)
        assessment = assess_match(ranked)
        expanded = True

    likely_channels = channel_candidates(verified, spoken_channel)
    candidate_limit = 1 if assessment["confidence"] == "high" else result_limit
    return {
        "schema_version": "1.0",
        "script_version": SCRIPT_VERSION,
        "query": {
            "spoken_channel": spoken_channel,
            "remembered_idea": remembered_idea,
            "after": after.isoformat() if after else None,
            "before": before.isoformat() if before else None,
        },
        "needs_confirmation": True,
        "excluded_outside_date_window": excluded_by_date,
        "match_assessment": {
            **assessment,
            "expanded_beyond_fast_pass": expanded,
            "verified_candidate_count": len(verified),
        },
        "channel_candidates": likely_channels,
        "video_candidates": ranked[:candidate_limit],
        "warnings": logger.warnings,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Find a remembered YouTube video from fuzzy spoken clues.")
    parser.add_argument("--channel", required=True, help="Spoken or approximate channel name")
    parser.add_argument("--query", required=True, help="Paraphrased memory of the video's topic or content")
    parser.add_argument("--after", help="Inclusive earliest upload date, YYYY-MM-DD")
    parser.add_argument("--before", help="Inclusive latest upload date, YYYY-MM-DD")
    parser.add_argument("--search-limit", type=int, default=24, help="Initial YouTube search result count")
    parser.add_argument("--enrich-limit", type=int, default=8, help="Candidates to verify with full metadata")
    parser.add_argument(
        "--result-limit",
        type=int,
        default=3,
        help="Maximum candidates to return when the match is ambiguous",
    )
    parser.add_argument("--version", action="version", version=SCRIPT_VERSION)
    return parser


def main(argv: list[str] | None = None) -> int:
    # Windows PowerShell may expose a legacy console encoding. JSON escaping keeps
    # emoji and uncommon title characters portable without losing information.
    parser = build_parser()
    args = parser.parse_args(argv)
    if not 1 <= args.search_limit <= 100:
        parser.error("--search-limit must be between 1 and 100")
    if not 1 <= args.enrich_limit <= 30:
        parser.error("--enrich-limit must be between 1 and 30")
    if not 1 <= args.result_limit <= 10:
        parser.error("--result-limit must be between 1 and 10")
    try:
        after = parse_date(args.after)
        before = parse_date(args.before)
        if after and before and after > before:
            parser.error("--after cannot be later than --before")
        result = find_videos(
            args.channel,
            args.query,
            after,
            before,
            search_limit=args.search_limit,
            enrich_limit=args.enrich_limit,
            result_limit=args.result_limit,
        )
        print(json.dumps(result, ensure_ascii=True, indent=2))
        return 0
    except Exception as exc:
        print(
            json.dumps(
                {"status": "error", "error_type": type(exc).__name__, "message": str(exc)},
                ensure_ascii=True,
                indent=2,
            ),
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
