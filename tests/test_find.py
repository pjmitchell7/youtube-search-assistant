from __future__ import annotations

import unittest
from datetime import date
from inspect import signature
from unittest.mock import patch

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
            "url": "https://www.youtube.com/watch?v=relevant",
            "title": "Lanterns episode 3 review and reaction",
            "description": "A review of the latest HBO episode.",
            "channel": "IGN",
            "handle": "@IGN",
            "upload_date": "2026-08-30",
            "view_count": 100_000,
            "channel_follower_count": 2_000_000,
        }
        base.update(updates)
        return base

    def test_channel_similarity_tolerates_spacing_and_punctuation(self):
        self.assertGreater(similarity("Screen Rant!", "ScreenRant", channel=True), 0.8)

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
            "IGN",
            "Lanterns episode review",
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
            "IGN",
            "Lanterns episode review",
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
        self.assertEqual(parameters["result_limit"].default, 3)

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

    @patch("youtube_search_assistant.find.enrich_entries")
    @patch("youtube_search_assistant.find.search_entries")
    @patch("youtube_search_assistant.find.yt_dlp", object())
    def test_high_confidence_match_uses_only_fast_pass(self, search_entries, enrich_entries):
        entries = [
            self.candidate(
                id=str(index),
                url=f"https://www.youtube.com/watch?v={index}",
                title="Lanterns episode review" if index == 0 else f"Unrelated video {index}",
                description="Lanterns episode review" if index == 0 else "Other subject",
                channel="IGN" if index == 0 else "Different Channel",
                handle="@IGN" if index == 0 else f"@different{index}",
            )
            for index in range(8)
        ]
        search_entries.side_effect = [entries, []]
        enrich_entries.side_effect = lambda items, limit, _logger: items[:limit]

        result = find_videos("IGN", "Lanterns episode review")

        self.assertEqual(enrich_entries.call_count, 1)
        self.assertEqual(enrich_entries.call_args.args[1], 4)
        self.assertFalse(result["match_assessment"]["expanded_beyond_fast_pass"])
        self.assertEqual(len(result["video_candidates"]), 1)

    @patch("youtube_search_assistant.find.enrich_entries")
    @patch("youtube_search_assistant.find.search_entries")
    @patch("youtube_search_assistant.find.yt_dlp", object())
    def test_ambiguous_match_expands_once(self, search_entries, enrich_entries):
        entries = [
            self.candidate(
                id=str(index),
                url=f"https://www.youtube.com/watch?v={index}",
                title=f"Possible Lanterns discussion {index}",
                description="A discussion of the latest episode",
                channel="Possible Channel",
                handle="@possible",
            )
            for index in range(8)
        ]
        search_entries.side_effect = [entries, []]
        enrich_entries.side_effect = lambda items, limit, _logger: items[:limit]

        result = find_videos("Unknown Channel", "Lanterns episode reaction")

        self.assertEqual(enrich_entries.call_count, 2)
        self.assertTrue(result["match_assessment"]["expanded_beyond_fast_pass"])
        self.assertLessEqual(len(result["video_candidates"]), 3)


if __name__ == "__main__":
    unittest.main()
