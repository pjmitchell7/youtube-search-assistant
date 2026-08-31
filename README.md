# YouTube Search Assistant

[![CI](https://github.com/pjmitchell7/youtube-search-assistant/actions/workflows/ci.yml/badge.svg)](https://github.com/pjmitchell7/youtube-search-assistant/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-blue.svg)](https://www.python.org/downloads/)

A small, resource-aware toolkit for finding YouTube videos, caching their full available transcripts, and planning transcript-grounded research for AI agents or local workflows.

## Why this exists

YouTube research is more useful when an agent can do more than skim titles or produce a generic summary. This project handles the less glamorous parts of that workflow:

- find a half-remembered video from a channel name, topic, and date window;
- rank research candidates using relevance, freshness, depth, and modest popularity signals;
- cache complete manual or automatic captions with timestamps and description links;
- divide long transcripts into sentence-aware chunks with 30-second context halos;
- recommend a conservative worker budget based on current CPU and memory pressure; and
- return a compact evidence schema that a parent agent can use for synthesis.

The package is intentionally a planner and ingestion library, not a bundled multi-agent runtime. It returns candidate, partition, concurrency, and evidence plans; the calling agent is responsible for honoring those limits and running any workers.

## Architecture

![YouTube Search Assistant Architecture](docs/architecture.png)

The resource governor uses direct Win32 telemetry on Windows. On Linux and macOS it uses `psutil` when the `telemetry` extra is installed, with a conservative standard-library fallback. Its EMA, hysteresis, and dwell periods are there to keep recommendations from bouncing around when another desktop application briefly becomes busy.

The package's own YouTube requests are serial. A research plan recommends no more than two concurrent network operations for an external worker runner, but it does not claim to prevent every rate limit or enforce that ceiling outside this process.

## Install

```bash
git clone https://github.com/pjmitchell7/youtube-search-assistant.git
cd youtube-search-assistant
pip install -e .
```

Optional extras:

```bash
# Better cross-platform hardware telemetry
pip install -e ".[telemetry]"

# Local speech-to-text when a video has no usable captions
pip install -e ".[transcription]"
```

Local transcription also requires `ffmpeg`. It is never downloaded or started unless you explicitly select the download fallback.

## Quickstart

### Find a remembered video

Channel names are treated as fuzzy clues, so punctuation, spacing, and small voice-transcription mistakes do not need to be exact.

```bash
youtube-search-assistant find \
  --channel "Your Rage Gaming" \
  --query "Kai arguing with Rakai in Among Us" \
  --after 2026-08-01
```

When you supply a date window, undated and out-of-range videos are excluded from the returned candidates.

### Build a research plan

```bash
youtube-search-assistant research \
  --objective "recreating guitar tones in a DAW" \
  --after 2026-08-01 \
  --result-limit 5
```

An explicit date window is literal: candidates without a verified upload date are left out rather than silently treated as current.

### Cache a transcript

```bash
youtube-search-assistant ingest "https://www.youtube.com/watch?v=VIDEO_ID"
```

The default transcript order is manual captions, automatic captions, then already-cached audio. To permit a fresh audio download and local transcription:

```bash
youtube-search-assistant ingest "https://www.youtube.com/watch?v=VIDEO_ID" \
  --audio-fallback download \
  --whisper-model auto
```

### Register or process a playlist

A plain playlist URL creates or refreshes a manifest without ingesting the whole playlist:

```bash
youtube-search-assistant ingest "https://www.youtube.com/playlist?list=PLAYLIST_ID"
```

You can then process only the next unprocessed item, or an explicit bounded batch:

```bash
youtube-search-assistant ingest "PLAYLIST_URL" --playlist-mode next
youtube-search-assistant ingest "PLAYLIST_URL" --playlist-mode all --max-videos 5
```

### Inspect the current resource budget

```bash
youtube-search-assistant status
```

All successful commands write JSON to standard output. Runtime failures write machine-readable JSON to standard error and return a non-zero exit code.

## Python API

```python
from youtube_search_assistant import discover, find_videos, get_resource_governor

budget = get_resource_governor().update()
print(budget.state, budget.max_worker_concurrency)

plan = discover("guitar amp modeling techniques", result_limit=5)
for candidate in plan["candidates"]:
    print(candidate["research_score"], candidate["title"])

matches = find_videos("Fireship", "Rust in 100 seconds", result_limit=3)
print(matches["video_candidates"][0]["title"])
```

`ingest_video` accepts an explicit cache path and language order for applications that want to own their storage layout. The CLI supplies sensible local defaults.

## Development

The unit suite does not require network access:

```bash
pip install -e ".[dev]"
python -m ruff format --check .
python -m ruff check .
python -m mypy src
python -m pytest
python -m build
```

CI runs the same checks on Python 3.10, 3.11, and 3.12. Live YouTube behavior still depends on YouTube, `yt-dlp`, the selected video's caption availability, and the network environment, so it should be exercised separately before a release.

## Contributing

Pull requests are welcome. Keep dependencies purposeful, preserve machine-readable output, and add a focused test for behavior changes.

## License

MIT License. Copyright (c) 2026 Mitchell.
