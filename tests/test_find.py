from __future__ import annotations

import unittest
from datetime import date
from inspect import signature

from youtube_search_assistant.find import (
    apply_window_filter,
    find_videos,
    rank_candidates,
    similarity,
)


class FinderTests(unittest.TestCase):
    def candidate(self, **updates):
        base = {
            "id": "relevant",
            "title": "Kai argues with Rakai in Among Us",
            "description": "The disagreement starts after accusations of watching chat.",
            "channel": "YourRAGE",
            "handle": "@YourRAGE",
            "upload_date": "2026-08-28",
            "view_count": 100_000,
            "channel_follower_count": 2_000_000,
        }
        base.update(updates)
        return base

    def test_channel_similarity_tolerates_spacing_and_punctuation(self):
        self.assertGreater(similarity("Your Rage Gaming!", "YourRAGE Gaming", channel=True), 0.8)

    def test_relevance_beats_popularity(self):
        relevant = self.candidate()
        popular_but_wrong = self.candidate(
            id="wrong",
            title="A completely unrelated celebrity interview",
            description="Entertainment news.",
            channel="Another Creator",
            handle="@anothercreator",
            view_count=50_000_000,
            channel_follower_count=20_000_000,
        )
        ranked = rank_candidates(
            [popular_but_wrong, relevant],
            "Your Rage",
            "Kai Rakai Among Us conflict",
            None,
            None,
        )
        self.assertEqual(ranked[0]["id"], "relevant")

    def test_literal_window_excludes_stale_and_undated_candidates(self):
        ranked = rank_candidates(
            [
                self.candidate(id="current"),
                self.candidate(id="stale", upload_date="2025-01-01"),
                self.candidate(id="undated", upload_date=None),
            ],
            "Your Rage",
            "Kai Rakai Among Us conflict",
            date(2026, 8, 1),
            date(2026, 8, 31),
        )
        accepted, excluded = apply_window_filter(ranked, date(2026, 8, 1), date(2026, 8, 31))
        self.assertEqual([item["id"] for item in accepted], ["current"])
        self.assertEqual(excluded, 2)

    def test_library_defaults_are_bounded(self):
        parameters = signature(find_videos).parameters
        self.assertIsNone(parameters["after"].default)
        self.assertEqual(parameters["search_limit"].default, 24)
        self.assertEqual(parameters["enrich_limit"].default, 8)
        self.assertEqual(parameters["result_limit"].default, 5)

    def test_invalid_clues_and_limits_fail_before_network_work(self):
        with self.assertRaises(ValueError):
            find_videos(" ", "topic")
        with self.assertRaises(ValueError):
            find_videos("channel", " ")
        with self.assertRaises(ValueError):
            find_videos("channel", "topic", search_limit=0)
        with self.assertRaises(ValueError):
            find_videos("channel", "topic", result_limit=11)
        with self.assertRaises(ValueError):
            find_videos("channel", "topic", date(2026, 9, 1), date(2026, 8, 1))


if __name__ == "__main__":
    unittest.main()
