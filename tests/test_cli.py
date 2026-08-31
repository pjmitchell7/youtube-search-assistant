from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from youtube_search_assistant import cli


class CliTests(unittest.TestCase):
    def test_json_output_is_safe_for_legacy_windows_consoles(self) -> None:
        output = io.StringIO()
        with redirect_stdout(output):
            cli.print_json({"title": "Useful video ⭐"})
        self.assertIn(r"\u2b50", output.getvalue())
        self.assertEqual(json.loads(output.getvalue())["title"], "Useful video ⭐")

    @patch("youtube_search_assistant.cli.find_videos")
    def test_find_subcommand_dispatches_fuzzy_clues(self, find_videos) -> None:
        find_videos.return_value = {"video_candidates": [{"title": "Match"}]}
        output = io.StringIO()
        with redirect_stdout(output):
            exit_code = cli.main(["find", "--channel", "Fireship!", "--query", "JavaScript in 100 seconds"])
        self.assertEqual(exit_code, 0)
        self.assertEqual(json.loads(output.getvalue())["video_candidates"][0]["title"], "Match")
        find_videos.assert_called_once()
        self.assertEqual(find_videos.call_args.kwargs["result_limit"], 3)

    @patch("youtube_search_assistant.cli.process_playlist")
    def test_pure_playlist_defaults_to_manifest_mode(self, process_playlist) -> None:
        process_playlist.return_value = {"status": "manifest-ready"}
        output = io.StringIO()
        with redirect_stdout(output):
            exit_code = cli.main(["ingest", "https://www.youtube.com/playlist?list=PL123"])
        self.assertEqual(exit_code, 0)
        self.assertEqual(json.loads(output.getvalue())["status"], "manifest-ready")
        self.assertEqual(process_playlist.call_args.args[2], "manifest")

    @patch("youtube_search_assistant.cli.discover", side_effect=RuntimeError("network unavailable"))
    def test_runtime_failures_are_machine_readable(self, _discover) -> None:
        output = io.StringIO()
        with redirect_stderr(output):
            exit_code = cli.main(["research", "--objective", "test"])
        error = json.loads(output.getvalue())
        self.assertEqual(exit_code, 2)
        self.assertEqual(error["status"], "error")
        self.assertEqual(error["error_type"], "RuntimeError")


if __name__ == "__main__":
    unittest.main()
