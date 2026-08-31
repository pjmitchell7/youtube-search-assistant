from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from youtube_search_assistant.ingest import (
    build_chunks,
    choose_caption,
    extract_description_links,
    is_playlist_only_url,
    known_video_id,
    normalize_link,
    parse_json3,
    parse_vtt,
    remove_rolling_duplicates,
    summarize_manifest,
)


class CaptionSelectionTests(unittest.TestCase):
    def test_prefers_manual_for_same_language(self) -> None:
        info = {
            "subtitles": {"en": [{"ext": "json3", "url": "https://manual"}]},
            "automatic_captions": {"en": [{"ext": "json3", "url": "https://automatic"}]},
        }
        selected = choose_caption(info, ["en"])
        self.assertIsNotNone(selected)
        self.assertEqual(selected["source"], "manual")
        self.assertEqual(selected["url"], "https://manual")

    def test_requested_auto_language_beats_unrequested_manual_language(self) -> None:
        info = {
            "subtitles": {"fr": [{"ext": "vtt", "url": "https://manual-fr"}]},
            "automatic_captions": {"en": [{"ext": "json3", "url": "https://auto-en"}]},
        }
        selected = choose_caption(info, ["en"])
        self.assertIsNotNone(selected)
        self.assertEqual(selected["language"], "en")
        self.assertEqual(selected["source"], "automatic")


class TranscriptParsingTests(unittest.TestCase):
    def test_parses_json3_segments(self) -> None:
        payload = json.dumps(
            {
                "events": [
                    {"tStartMs": 1250, "dDurationMs": 2000, "segs": [{"utf8": "Hello "}, {"utf8": "world"}]},
                    {"tStartMs": 3500, "dDurationMs": 1000, "segs": [{"utf8": "Next point."}]},
                ]
            }
        )
        segments = parse_json3(payload)
        self.assertEqual(len(segments), 2)
        self.assertEqual(segments[0]["text"], "Hello world")
        self.assertEqual(segments[0]["start"], 1.25)
        self.assertEqual(segments[0]["end"], 3.25)

    def test_removes_vtt_rolling_duplication(self) -> None:
        payload = """WEBVTT

00:00:00.000 --> 00:00:02.000
this is a useful

00:00:01.000 --> 00:00:03.000
this is a useful test

00:00:02.000 --> 00:00:04.000
a useful test today
"""
        parsed = parse_vtt(payload)
        cleaned = remove_rolling_duplicates(parsed)
        combined = " ".join(segment["text"] for segment in cleaned)
        self.assertEqual(combined, "this is a useful test today")

    def test_chunks_cover_every_segment(self) -> None:
        segments = [
            {"start": 0.0, "end": 3.0, "duration": 3.0, "text": "one"},
            {"start": 500.0, "end": 503.0, "duration": 3.0, "text": "two"},
            {"start": 900.0, "end": 903.0, "duration": 3.0, "text": "three"},
        ]
        chunks = build_chunks(segments, target_seconds=420)
        self.assertEqual(" ".join(chunk["text"] for chunk in chunks), "one two three")
        self.assertEqual(sum(chunk["segment_count"] for chunk in chunks), len(segments))


class DescriptionLinkTests(unittest.TestCase):
    def test_extracts_deduplicates_and_classifies_links(self) -> None:
        description = """Project: https://github.com/example/project
Docs: https://docs.example.com/start
Again: https://github.com/example/project.
Follow: https://x.com/example
"""
        links = extract_description_links(description)
        self.assertEqual(len(links), 3)
        kinds = {link["url"]: link["kind"] for link in links}
        self.assertEqual(kinds["https://github.com/example/project"], "code")
        self.assertEqual(kinds["https://docs.example.com/start"], "documentation")
        self.assertEqual(kinds["https://x.com/example"], "social")

    def test_unwraps_youtube_redirect(self) -> None:
        wrapped = "https://www.youtube.com/redirect?q=https%3A%2F%2Fexample.com%2Fguide"
        self.assertEqual(normalize_link(wrapped), "https://example.com/guide")


class UrlRoutingTests(unittest.TestCase):
    def test_video_inside_playlist_is_still_a_video_by_default(self) -> None:
        url = "https://www.youtube.com/watch?v=abc123XYZ00&list=PL123"
        self.assertFalse(is_playlist_only_url(url))
        self.assertEqual(known_video_id(url), "abc123XYZ00")

    def test_pure_playlist_is_registered(self) -> None:
        url = "https://www.youtube.com/playlist?list=PL123"
        self.assertTrue(is_playlist_only_url(url))

    def test_manifest_summary_does_not_dump_entries(self) -> None:
        summary = summarize_manifest(
            {
                "id": "PL123",
                "title": "Study",
                "video_count": 2,
                "processed_count": 0,
                "remaining_count": 2,
                "unavailable_count": 0,
                "entries": [
                    {
                        "index": 1,
                        "id": "abc",
                        "title": "First",
                        "url": "https://www.youtube.com/watch?v=abc",
                        "duration_seconds": 100,
                        "processed": False,
                        "unavailable": False,
                    }
                ],
            }
        )
        self.assertNotIn("entries", summary)
        self.assertEqual(summary["next_unprocessed"]["id"], "abc")


if __name__ == "__main__":
    unittest.main()
