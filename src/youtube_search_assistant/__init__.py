"""YouTube Search Assistant.

A lightweight, resource-aware YouTube discovery and transcript research engine
tailored for autonomous agentic workflows and local CLI pipelines.
"""

from __future__ import annotations

from youtube_search_assistant.find import find_videos
from youtube_search_assistant.governor import (
    ConcurrencyBudget,
    ResourceGovernor,
    SystemMetrics,
    SystemState,
    TelemetrySensor,
    get_resource_governor,
)
from youtube_search_assistant.ingest import (
    build_chapters,
    build_chunks,
    choose_caption,
    extract_description_links,
    format_timestamp,
    ingest_video,
)
from youtube_search_assistant.research import (
    discover,
    plan_video_partitions,
    query_variants,
    research_score,
)

__version__ = "1.1.0"

__all__ = [
    "__version__",
    "ConcurrencyBudget",
    "ResourceGovernor",
    "SystemMetrics",
    "SystemState",
    "TelemetrySensor",
    "get_resource_governor",
    "find_videos",
    "build_chapters",
    "build_chunks",
    "choose_caption",
    "extract_description_links",
    "format_timestamp",
    "ingest_video",
    "discover",
    "plan_video_partitions",
    "query_variants",
    "research_score",
]
