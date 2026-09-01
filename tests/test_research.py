from __future__ import annotations

import unittest
from datetime import date
from inspect import signature
from unittest.mock import patch

from youtube_search_assistant.research import (
    apply_window_filter,
    discover,
    plan_video_partitions,
    query_variants,
    research_score,
)


class ResearchRankingTests(unittest.TestCase):
    def candidate(self, **updates):
        base = {
            "title": "Evidence-based options trading risk management",
            "description": "Detailed examples of position sizing, drawdown controls, and trade review.",
            "upload_date": "2026-08-28",
            "duration_seconds": 1800,
            "view_count": 25_000,
            "channel_follower_count": 20_000,
        }
        base.update(updates)
        return base

    def test_relevant_small_source_beats_popular_irrelevant_source(self):
        relevant = research_score(self.candidate(), "options trading risk management", None, None)
        popular = research_score(
            self.candidate(
                title="Celebrity gaming highlights",
                description="Funny entertainment clips.",
                view_count=20_000_000,
                channel_follower_count=10_000_000,
            ),
            "options trading risk management",
            None,
            None,
        )
        self.assertGreater(relevant["research_score"], popular["research_score"])

    def test_requested_freshness_window_matters(self):
        recent = research_score(
            self.candidate(), "options trading risk management", date(2026, 8, 24), date(2026, 8, 30)
        )
        stale = research_score(
            self.candidate(upload_date="2024-01-01"),
            "options trading risk management",
            date(2026, 8, 24),
            date(2026, 8, 30),
        )
        self.assertGreater(recent["research_score"], stale["research_score"])

    def test_hype_is_a_penalty_not_an_automatic_rejection(self):
        calm = research_score(self.candidate(), "options trading risk management", None, None)
        hyped = research_score(
            self.candidate(title="SHOCKING SECRET EXPOSED!!!! options trading risk management"),
            "options trading risk management",
            None,
            None,
        )
        self.assertGreater(calm["research_score"], hyped["research_score"])

    def test_query_variants_are_bounded_and_unique(self):
        variants = query_variants("  AI agents  ")
        self.assertEqual(len(variants), len(set(item.casefold() for item in variants)))
        self.assertLessEqual(len(variants), 3)

    def test_literal_date_window_excludes_verified_stale_results(self):
        recent = research_score(
            self.candidate(), "options trading risk management", date(2026, 8, 24), date(2026, 8, 30)
        )
        stale = research_score(
            self.candidate(upload_date="2025-01-01"),
            "options trading risk management",
            date(2026, 8, 24),
            date(2026, 8, 30),
        )
        accepted, excluded = apply_window_filter([recent, stale], date(2026, 8, 24), date(2026, 8, 30))
        self.assertEqual(accepted, [recent])
        self.assertEqual(excluded, 1)

    def test_literal_date_window_excludes_undated_results(self):
        undated = research_score(
            self.candidate(upload_date=None),
            "options trading risk management",
            date(2026, 8, 24),
            date(2026, 8, 30),
        )
        accepted, excluded = apply_window_filter([undated], date(2026, 8, 24), date(2026, 8, 30))
        self.assertEqual(accepted, [])
        self.assertEqual(excluded, 1)

    @patch("youtube_search_assistant.research.get_resource_governor")
    @patch("youtube_search_assistant.research.enrich_entries")
    @patch("youtube_search_assistant.research.search_entries")
    def test_date_window_shortlist_skips_known_stale_results(
        self, search_entries, enrich_entries, get_resource_governor
    ):
        stale = self.candidate(
            id="stale-top",
            title="Python tutorial",
            description="Python tutorial",
            upload_date="2020-01-01",
            view_count=10_000_000,
            channel_follower_count=5_000_000,
        )
        eligible = self.candidate(
            id="eligible-second",
            title="Practical coding lesson",
            description="Python basics for beginners",
            upload_date="2026-08-15",
            view_count=100,
            channel_follower_count=100,
        )
        search_entries.side_effect = [[stale, eligible], [], []]
        enrich_entries.side_effect = lambda items, limit, _logger: items[:limit]
        get_resource_governor.return_value.update.return_value.state.value = "NORMAL"

        result = discover(
            "Python tutorial",
            date(2026, 8, 1),
            date(2026, 8, 31),
            search_per_query=3,
            result_limit=1,
        )

        self.assertEqual([candidate["id"] for candidate in result["candidates"]], ["eligible-second"])

    def test_empty_objective_is_rejected(self):
        with self.assertRaises(ValueError):
            query_variants("   ")

    def test_discover_has_useful_library_defaults(self):
        parameters = signature(discover).parameters
        self.assertIsNone(parameters["after"].default)
        self.assertIsNone(parameters["before"].default)
        self.assertEqual(parameters["search_per_query"].default, 12)
        self.assertEqual(parameters["result_limit"].default, 12)

    def test_discover_rejects_invalid_library_arguments_before_network_work(self):
        with self.assertRaises(ValueError):
            discover("topic", search_per_query=2)
        with self.assertRaises(ValueError):
            discover("topic", result_limit=31)
        with self.assertRaises(ValueError):
            discover("topic", after=date(2026, 8, 31), before=date(2026, 8, 1))

    def test_vertical_partitioning_for_short_and_long_videos(self):
        short_slices = plan_video_partitions(1800)
        self.assertEqual(len(short_slices), 1)
        self.assertEqual(short_slices[0]["strategy"], "full_video")

        long_slices = plan_video_partitions(7500, target_slice_seconds=2400)
        self.assertGreaterEqual(len(long_slices), 3)
        self.assertEqual(long_slices[0]["start_seconds"], 0)
        self.assertEqual(long_slices[0]["halo_pre_seconds"], 0)
        self.assertEqual(long_slices[0]["halo_post_seconds"], 30)
        self.assertEqual(long_slices[1]["halo_pre_seconds"], 30)
        self.assertEqual(long_slices[-1]["end_seconds"], 7500)


if __name__ == "__main__":
    unittest.main()
