#!/usr/bin/env python3
"""Cache YouTube metadata, full available captions, links, and playlist state.

The script performs deterministic source acquisition only. An agent reads the
complete cached transcript and does the actual understanding and synthesis.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import shutil
import sys
import tempfile
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

try:
    import yt_dlp as yt_dlp
except ImportError:  # pragma: no cover - exercised by environment diagnostics
    yt_dlp = None


SCHEMA_VERSION = "1.0"
SCRIPT_VERSION = "1.0.0"
YOUTUBE_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtu.be",
}
URL_RE = re.compile(r"(?:https?://|www\.)[^\s<>\"']+", re.IGNORECASE)
VTT_TIMING_RE = re.compile(
    r"(?P<start>(?:\d{1,2}:)?\d{1,2}:\d{2}[.,]\d{3})\s+-->\s+"
    r"(?P<end>(?:\d{1,2}:)?\d{1,2}:\d{2}[.,]\d{3})"
)


class CaptureLogger:
    """Collect yt-dlp warnings without printing progress noise."""

    def __init__(self) -> None:
        self.warnings: list[str] = []

    def debug(self, message: str) -> None:
        if message.startswith("[debug]"):
            return

    def warning(self, message: str) -> None:
        cleaned = str(message).strip()
        if cleaned and cleaned not in self.warnings:
            self.warnings.append(cleaned)

    def error(self, message: str) -> None:
        cleaned = str(message).strip()
        if cleaned and cleaned not in self.warnings:
            self.warnings.append(cleaned)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def default_cache_root() -> Path:
    configured = os.environ.get("FRIDAY_YOUTUBE_CACHE")
    if configured:
        return Path(configured).expanduser().resolve()

    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return (Path(local_app_data) / "Friday" / "YouTube").resolve()

    xdg_data = os.environ.get("XDG_DATA_HOME")
    if xdg_data:
        return (Path(xdg_data) / "friday" / "youtube").expanduser().resolve()

    return (Path.home() / ".local" / "share" / "friday" / "youtube").resolve()


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(text, encoding="utf-8", newline="\n")
    temporary.replace(path)


def atomic_write_json(path: Path, payload: Any) -> None:
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def read_json(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def clean_space(value: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(value or "")).strip()


def format_timestamp(seconds: float | int | None) -> str:
    total = max(0, int(float(seconds or 0)))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def timestamp_url(video_id: str, seconds: float | int | None) -> str:
    return f"https://www.youtube.com/watch?v={video_id}&t={max(0, int(float(seconds or 0)))}s"


def parse_vtt_timestamp(value: str) -> float:
    parts = value.replace(",", ".").split(":")
    if len(parts) == 3:
        hours, minutes, seconds = parts
    elif len(parts) == 2:
        hours, minutes, seconds = "0", parts[0], parts[1]
    else:
        raise ValueError(f"Unsupported VTT timestamp: {value}")
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def strip_caption_markup(value: str) -> str:
    value = re.sub(r"<\d{1,2}:\d{2}(?::\d{2})?[.,]\d{3}>", "", value)
    value = re.sub(r"<[^>]+>", "", value)
    return clean_space(value.replace("\u200b", ""))


def parse_json3(payload: bytes | str) -> list[dict[str, Any]]:
    if isinstance(payload, bytes):
        payload = payload.decode("utf-8-sig", errors="replace")
    document = json.loads(payload)
    segments: list[dict[str, Any]] = []
    for event in document.get("events", []):
        pieces = event.get("segs") or []
        text = strip_caption_markup("".join(piece.get("utf8", "") for piece in pieces))
        if not text:
            continue
        start = float(event.get("tStartMs", 0)) / 1000.0
        duration = max(0.0, float(event.get("dDurationMs", 0)) / 1000.0)
        segments.append(
            {
                "start": round(start, 3),
                "end": round(start + duration, 3),
                "duration": round(duration, 3),
                "text": text,
            }
        )
    return segments


def parse_vtt(payload: bytes | str) -> list[dict[str, Any]]:
    if isinstance(payload, bytes):
        payload = payload.decode("utf-8-sig", errors="replace")
    lines = payload.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    segments: list[dict[str, Any]] = []
    index = 0
    while index < len(lines):
        match = VTT_TIMING_RE.search(lines[index])
        if not match:
            index += 1
            continue
        start = parse_vtt_timestamp(match.group("start"))
        end = parse_vtt_timestamp(match.group("end"))
        index += 1
        body: list[str] = []
        while index < len(lines) and lines[index].strip():
            body.append(lines[index])
            index += 1
        text = strip_caption_markup(" ".join(body))
        if text:
            segments.append(
                {
                    "start": round(start, 3),
                    "end": round(max(start, end), 3),
                    "duration": round(max(0.0, end - start), 3),
                    "text": text,
                }
            )
    return segments


def normalized_words(value: str) -> list[str]:
    return [re.sub(r"[^\w'-]", "", word).lower() for word in value.split() if word]


def remove_rolling_duplicates(segments: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Remove common rolling-window duplication from auto-caption VTT files."""

    cleaned: list[dict[str, Any]] = []
    history: list[str] = []
    last_end = 0.0
    for original in sorted(segments, key=lambda item: (item["start"], item["end"])):
        segment = dict(original)
        words = segment["text"].split()
        norms = normalized_words(segment["text"])
        norms = [word for word in norms if word]
        if not norms:
            continue

        overlap = 0
        if float(segment["start"]) <= last_end + 2.0 and history:
            maximum = min(len(history), len(norms), 40)
            for size in range(maximum, 0, -1):
                if history[-size:] == norms[:size]:
                    overlap = size
                    break

        if overlap == len(norms):
            last_end = max(last_end, float(segment["end"]))
            continue
        if overlap >= 3:
            words = words[overlap:]
            norms = norms[overlap:]
            segment["text"] = clean_space(" ".join(words))
        elif cleaned and clean_space(segment["text"]).lower() == clean_space(cleaned[-1]["text"]).lower():
            cleaned[-1]["end"] = max(float(cleaned[-1]["end"]), float(segment["end"]))
            cleaned[-1]["duration"] = round(cleaned[-1]["end"] - cleaned[-1]["start"], 3)
            last_end = max(last_end, float(segment["end"]))
            continue

        if segment["text"]:
            cleaned.append(segment)
            history.extend(norms)
            history = history[-80:]
            last_end = max(last_end, float(segment["end"]))
    return cleaned


def merge_readable_segments(segments: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    for original in sorted(segments, key=lambda item: (item["start"], item["end"])):
        segment = dict(original)
        segment["text"] = clean_space(segment.get("text", ""))
        if not segment["text"]:
            continue
        if not merged:
            merged.append(segment)
            continue

        previous = merged[-1]
        gap = float(segment["start"]) - float(previous["end"])
        previous_text = previous["text"]
        may_merge = (
            gap <= 1.25
            and len(previous_text) + len(segment["text"]) <= 420
            and not re.search(r"[.!?][\"')\]]?$", previous_text)
        )
        if may_merge:
            previous["text"] = clean_space(f"{previous_text} {segment['text']}")
            previous["end"] = max(float(previous["end"]), float(segment["end"]))
            previous["duration"] = round(float(previous["end"]) - float(previous["start"]), 3)
        else:
            merged.append(segment)
    return merged


def language_score(language: str, preferred: list[str]) -> int:
    language_lower = language.lower()
    language_base = language_lower.split("-")[0]
    for index, preference in enumerate(preferred):
        preference_lower = preference.lower()
        if language_lower == preference_lower:
            return 500 - index
        if language_base == preference_lower.split("-")[0]:
            return 400 - index
    if language_base == "en":
        return 250
    return 100


def choose_caption(info: dict[str, Any], preferred_languages: list[str]) -> dict[str, Any] | None:
    candidates: list[tuple[int, int, dict[str, Any]]] = []
    format_priority = {"json3": 30, "vtt": 20}
    sources = (
        ("manual", info.get("subtitles") or {}, 20),
        ("automatic", info.get("automatic_captions") or {}, 0),
    )
    for source, language_map, source_bonus in sources:
        for language, formats in language_map.items():
            if language == "live_chat" or not isinstance(formats, list):
                continue
            for caption_format in formats:
                extension = str(caption_format.get("ext", "")).lower()
                url = caption_format.get("url")
                if extension not in format_priority or not url:
                    continue
                candidate = {
                    "source": source,
                    "language": language,
                    "extension": extension,
                    "url": url,
                    "name": caption_format.get("name"),
                }
                candidates.append(
                    (
                        language_score(language, preferred_languages) + source_bonus,
                        format_priority[extension],
                        candidate,
                    )
                )
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return candidates[0][2]


def available_caption_languages(info: dict[str, Any]) -> dict[str, list[str]]:
    return {
        "manual": sorted((info.get("subtitles") or {}).keys()),
        "automatic": sorted(language for language in (info.get("automatic_captions") or {}) if language != "live_chat"),
    }


def normalize_link(value: str) -> str:
    value = html.unescape(value).strip().rstrip('.,;:!?)]}"')
    if value.lower().startswith("www."):
        value = f"https://{value}"
    parsed = urlparse(value)
    host = parsed.netloc.lower().split(":")[0]
    if host in {"youtube.com", "www.youtube.com"} and parsed.path == "/redirect":
        query = parse_qs(parsed.query)
        targets = query.get("q") or query.get("url") or []
        target = targets[0] if targets else None
        if target:
            return unquote(target)
    return value


def link_kind(url: str) -> str:
    host = urlparse(url).netloc.lower().split(":")[0]
    if host == "github.com" or host.endswith(".github.com"):
        return "code"
    if host in {"arxiv.org", "doi.org", "pubmed.ncbi.nlm.nih.gov", "semanticscholar.org"}:
        return "research"
    if any(token in host for token in ("docs.", "readthedocs", "gitbook", "developer.")):
        return "documentation"
    if host in YOUTUBE_HOSTS:
        return "youtube"
    if host in {
        "x.com",
        "twitter.com",
        "instagram.com",
        "facebook.com",
        "linkedin.com",
        "tiktok.com",
        "discord.gg",
    }:
        return "social"
    if any(token in host for token in ("amazon.", "gumroad.com", "patreon.com", "buymeacoffee.com")):
        return "commercial"
    if any(token in host for token in ("linktr.ee", "beacons.ai", "bio.site")):
        return "link-hub"
    return "other"


def extract_description_links(description: str) -> list[dict[str, str]]:
    results: list[dict[str, str]] = []
    seen: set[str] = set()
    for line in (description or "").splitlines():
        context = clean_space(line)
        for match in URL_RE.finditer(line):
            url = normalize_link(match.group(0))
            if not url.startswith(("http://", "https://")):
                continue
            key = url.lower()
            if key in seen:
                continue
            seen.add(key)
            parsed = urlparse(url)
            results.append(
                {
                    "url": url,
                    "host": parsed.netloc.lower().split(":")[0],
                    "kind": link_kind(url),
                    "context": context[:500],
                }
            )
    return results


def normalized_date(value: Any) -> str | None:
    text = str(value or "")
    if re.fullmatch(r"\d{8}", text):
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    return text or None


def selected_metadata(info: dict[str, Any], description_links: list[dict[str, str]]) -> dict[str, Any]:
    chapters = []
    for chapter in info.get("chapters") or []:
        chapters.append(
            {
                "title": chapter.get("title") or "Untitled chapter",
                "start": round(float(chapter.get("start_time") or 0), 3),
                "end": round(float(chapter.get("end_time") or 0), 3),
            }
        )
    return {
        "id": info.get("id"),
        "title": info.get("title"),
        "webpage_url": info.get("webpage_url") or info.get("original_url"),
        "original_url": info.get("original_url"),
        "channel": info.get("channel") or info.get("uploader"),
        "channel_id": info.get("channel_id") or info.get("uploader_id"),
        "channel_url": info.get("channel_url") or info.get("uploader_url"),
        "upload_date": normalized_date(info.get("upload_date")),
        "release_date": normalized_date(info.get("release_date")),
        "duration_seconds": info.get("duration"),
        "duration": format_timestamp(info.get("duration")),
        "view_count": info.get("view_count"),
        "like_count": info.get("like_count"),
        "comment_count": info.get("comment_count"),
        "availability": info.get("availability"),
        "live_status": info.get("live_status"),
        "age_limit": info.get("age_limit"),
        "language": info.get("language"),
        "categories": info.get("categories") or [],
        "tags": info.get("tags") or [],
        "thumbnail": info.get("thumbnail"),
        "chapters": chapters,
        "description": info.get("description") or "",
        "description_links": description_links,
    }


def transcript_digest(segments: list[dict[str, Any]]) -> str:
    normalized = [
        {
            "start": segment["start"],
            "end": segment["end"],
            "text": segment["text"],
        }
        for segment in segments
    ]
    encoded = json.dumps(normalized, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def build_chunks(
    segments: list[dict[str, Any]],
    target_seconds: int = 420,
    max_characters: int = 12000,
    halo_seconds: int = 30,
) -> list[dict[str, Any]]:
    chunks: list[dict[str, Any]] = []
    current: list[dict[str, Any]] = []
    current_characters = 0
    chunk_start = 0.0

    def flush() -> None:
        nonlocal current, current_characters, chunk_start
        if not current:
            return
        c_start = float(current[0]["start"])
        c_end = float(current[-1]["end"])

        # Extract pre and post halos for narrative continuity
        pre_halo_segments = [
            s for s in segments if float(s["end"]) <= c_start and float(s["end"]) >= c_start - halo_seconds
        ]
        post_halo_segments = [
            s for s in segments if float(s["start"]) >= c_end and float(s["start"]) <= c_end + halo_seconds
        ]

        halo_pre = " ".join(s["text"] for s in pre_halo_segments)
        halo_post = " ".join(s["text"] for s in post_halo_segments)
        core_text = " ".join(segment["text"] for segment in current)

        chunks.append(
            {
                "index": len(chunks) + 1,
                "start": current[0]["start"],
                "end": current[-1]["end"],
                "start_label": format_timestamp(current[0]["start"]),
                "end_label": format_timestamp(current[-1]["end"]),
                "segment_count": len(current),
                "text": core_text,
                "halo_pre": halo_pre,
                "halo_post": halo_post,
            }
        )
        current = []
        current_characters = 0
        chunk_start = 0.0

    for segment in segments:
        if not current:
            chunk_start = float(segment["start"])
        projected = current_characters + len(segment["text"]) + 1
        elapsed = float(segment["end"]) - chunk_start

        # Check for sentence boundary snap if elapsed threshold is reached
        if current and (elapsed > target_seconds or projected > max_characters):
            text_ends_sentence = bool(re.search(r"[.!?][\"')\]]?$", current[-1]["text"]))
            # If not ending a sentence, allow up to 45s overrun to find a boundary
            if text_ends_sentence or elapsed > (target_seconds + 45) or projected > (max_characters + 1000):
                flush()
                chunk_start = float(segment["start"])
        current.append(segment)
        current_characters += len(segment["text"]) + 1
    flush()
    return chunks


def build_chapters(
    chapters: list[dict[str, Any]], segments: list[dict[str, Any]], duration: float | int | None
) -> list[dict[str, Any]]:
    if not chapters:
        return []
    result: list[dict[str, Any]] = []
    video_end = float(duration or (segments[-1]["end"] if segments else 0))
    for index, chapter in enumerate(chapters):
        start = float(chapter.get("start") or 0)
        explicit_end = float(chapter.get("end") or 0)
        next_start = float(chapters[index + 1].get("start") or 0) if index + 1 < len(chapters) else 0
        end = explicit_end or next_start or video_end
        chapter_segments = [
            segment for segment in segments if float(segment["start"]) >= start and float(segment["start"]) < end
        ]
        result.append(
            {
                "index": index + 1,
                "title": chapter.get("title") or f"Chapter {index + 1}",
                "start": start,
                "end": end,
                "start_label": format_timestamp(start),
                "end_label": format_timestamp(end),
                "segment_count": len(chapter_segments),
                "text": " ".join(segment["text"] for segment in chapter_segments),
            }
        )
    return result


def render_transcript_markdown(
    metadata: dict[str, Any], caption: dict[str, Any], segments: list[dict[str, Any]]
) -> str:
    lines = [
        f"# {metadata.get('title') or metadata.get('id')}",
        "",
        f"- Source: {metadata.get('webpage_url')}",
        f"- Channel: {metadata.get('channel') or 'Unknown'}",
        f"- Duration: {metadata.get('duration')}",
        f"- Transcript: {caption.get('source')} captions, {caption.get('language')}, {caption.get('extension')}",
        "",
        "## Full transcript",
        "",
    ]
    video_id = str(metadata.get("id") or "")
    for segment in segments:
        label = format_timestamp(segment["start"])
        lines.append(f"[{label}]({timestamp_url(video_id, segment['start'])}) {segment['text']}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def known_video_id(url: str) -> str | None:
    parsed = urlparse(url)
    host = parsed.netloc.lower().split(":")[0]
    if host == "youtu.be":
        candidate = parsed.path.strip("/").split("/")[0]
        return candidate or None
    if host in YOUTUBE_HOSTS:
        query_values = parse_qs(parsed.query).get("v") or []
        query_id = query_values[0] if query_values else None
        if query_id:
            return query_id
        match = re.search(r"/(?:shorts|live|embed)/([A-Za-z0-9_-]{6,})", parsed.path)
        if match:
            return match.group(1)
    return None


def is_playlist_only_url(url: str) -> bool:
    parsed = urlparse(url)
    query = parse_qs(parsed.query)
    return bool(query.get("list")) and not bool(query.get("v")) and parsed.netloc.lower() != "youtu.be"


def ydl_options(logger: CaptureLogger, *, playlist: bool = False) -> dict[str, Any]:
    options: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "logger": logger,
        "socket_timeout": 30,
        "retries": 3,
        "fragment_retries": 3,
    }
    node_path = shutil.which("node")
    if node_path:
        options["js_runtimes"] = {"node": {"path": node_path}}
    if playlist:
        options.update({"extract_flat": "in_playlist", "lazy_playlist": False, "noplaylist": False})
    else:
        options["noplaylist"] = True
    return options


def whisper_model_candidates(preferred_languages: list[str]) -> list[str]:
    prefers_english = any(language.lower().split("-")[0] == "en" for language in preferred_languages)
    if prefers_english:
        return ["large-v3", "medium.en", "small.en", "base.en", "tiny.en"]
    return ["large-v3", "medium", "small", "base", "tiny"]


def local_whisper_snapshot(model_name: str) -> str | None:
    try:
        from huggingface_hub.constants import HF_HUB_CACHE
    except ImportError:
        return None
    repository_dir = Path(HF_HUB_CACHE) / f"models--Systran--faster-whisper-{model_name}"
    snapshots_dir = repository_dir / "snapshots"
    if not snapshots_dir.is_dir():
        return None

    preferred_snapshot = None
    reference = repository_dir / "refs" / "main"
    if reference.is_file():
        commit = reference.read_text(encoding="utf-8").strip()
        candidate = snapshots_dir / commit
        if candidate.is_dir():
            preferred_snapshot = candidate

    candidates = [preferred_snapshot] if preferred_snapshot else []
    candidates.extend(
        path
        for path in sorted(snapshots_dir.iterdir(), key=lambda item: item.stat().st_mtime, reverse=True)
        if path.is_dir() and path != preferred_snapshot
    )
    required_files = {"config.json", "model.bin", "tokenizer.json"}
    for snapshot in candidates:
        if snapshot and all((snapshot / name).is_file() for name in required_files):
            return str(snapshot.resolve())
    return None


def resolve_whisper_model(mode: str, requested_model: str, preferred_languages: list[str]) -> tuple[str, str]:
    try:
        from huggingface_hub import snapshot_download
    except ImportError as exc:
        raise RuntimeError("huggingface-hub is required for the local Whisper fallback.") from exc

    candidates = [requested_model] if requested_model != "auto" else whisper_model_candidates(preferred_languages)

    for model_name in candidates:
        local_snapshot = local_whisper_snapshot(model_name)
        if local_snapshot:
            return model_name, local_snapshot
        repository = f"Systran/faster-whisper-{model_name}"
        try:
            model_path = snapshot_download(repo_id=repository, local_files_only=True)
            return model_name, model_path
        except Exception:
            continue

    if mode != "download":
        raise RuntimeError(
            "No compatible faster-whisper model is cached locally. Re-run with "
            "--audio-fallback download after approving the model download."
        )

    model_name = (
        candidates[0]
        if requested_model != "auto"
        else (
            "small.en" if any(language.lower().split("-")[0] == "en" for language in preferred_languages) else "small"
        )
    )
    repository = f"Systran/faster-whisper-{model_name}"
    model_path = snapshot_download(repo_id=repository, local_files_only=False)
    return model_name, model_path


def transcribe_audio_locally(
    url: str,
    preferred_languages: list[str],
    *,
    fallback_mode: str,
    requested_model: str,
) -> tuple[list[dict[str, Any]], dict[str, Any], list[str]]:
    try:
        from faster_whisper import WhisperModel
    except ImportError as exc:
        raise RuntimeError("faster-whisper is not installed for the local audio fallback.") from exc

    model_name, model_path = resolve_whisper_model(fallback_mode, requested_model, preferred_languages)
    logger = CaptureLogger()
    with tempfile.TemporaryDirectory(prefix="friday-youtube-audio-") as temporary_directory:
        output_template = str(Path(temporary_directory) / "%(id)s.%(ext)s")
        options = ydl_options(logger)
        options.update(
            {
                "skip_download": False,
                "format": "bestaudio/best",
                "outtmpl": output_template,
                "nopart": True,
                "overwrites": True,
            }
        )
        with yt_dlp.YoutubeDL(options) as ydl:
            audio_info = ydl.extract_info(url, download=True)
            requested_downloads = audio_info.get("requested_downloads") or []
            audio_path_value = requested_downloads[0].get("filepath") if requested_downloads else None
            audio_path = Path(audio_path_value or ydl.prepare_filename(audio_info))
        if not audio_path.exists():
            candidates = [path for path in Path(temporary_directory).iterdir() if path.is_file()]
            if not candidates:
                raise RuntimeError("yt-dlp completed without producing a temporary audio file.")
            audio_path = candidates[0]

        device = os.environ.get("FRIDAY_WHISPER_DEVICE", "cpu")
        compute_type = os.environ.get("FRIDAY_WHISPER_COMPUTE_TYPE", "int8")
        model = WhisperModel(model_path, device=device, compute_type=compute_type)
        forced_language = None
        if model_name.endswith(".en"):
            forced_language = "en"
        transcription, detected = model.transcribe(
            str(audio_path),
            language=forced_language,
            beam_size=5,
            vad_filter=True,
            condition_on_previous_text=True,
        )
        raw_segments: list[dict[str, Any]] = []
        for segment in transcription:
            text = clean_space(segment.text)
            if not text:
                continue
            start = float(segment.start)
            end = max(start, float(segment.end))
            raw_segments.append(
                {
                    "start": round(start, 3),
                    "end": round(end, 3),
                    "duration": round(end - start, 3),
                    "text": text,
                }
            )

    caption = {
        "source": "local-whisper",
        "language": getattr(detected, "language", None) or forced_language,
        "extension": "speech-to-text",
        "name": model_name,
    }
    warnings = list(logger.warnings)
    warnings.append(
        f"YouTube captions were unavailable; transcript was generated locally with faster-whisper {model_name}. "
        "Verify names, numbers, commands, and code."
    )
    return merge_readable_segments(raw_segments), caption, warnings


def ingest_video(
    url: str,
    cache_root: Path,
    preferred_languages: list[str],
    *,
    force: bool = False,
    metadata_only: bool = False,
    audio_fallback: str = "cached",
    whisper_model: str = "auto",
    max_transcription_minutes: int = 180,
) -> dict[str, Any]:
    guessed_id = known_video_id(url)
    if guessed_id and not force:
        cached_path = cache_root / "videos" / guessed_id / "ingest.json"
        cached = read_json(cached_path)
        if cached and (cached.get("status") == "complete" or metadata_only):
            result = dict(cached)
            result["cache_hit"] = True
            return result

    if yt_dlp is None:
        raise RuntimeError("yt-dlp is required. Install the Python package or CLI before using this skill.")

    logger = CaptureLogger()
    with yt_dlp.YoutubeDL(ydl_options(logger)) as ydl:
        info = ydl.extract_info(url, download=False)
        if not isinstance(info, dict):
            raise RuntimeError("yt-dlp did not return video metadata.")
        video_id = str(info.get("id") or guessed_id or "unknown")
        video_dir = cache_root / "videos" / video_id
        description_links = extract_description_links(info.get("description") or "")
        metadata = selected_metadata(info, description_links)
        metadata["id"] = video_id
        video_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_json(video_dir / "metadata.json", metadata)
        atomic_write_json(
            video_dir / "description-links.json",
            {"video_id": video_id, "count": len(description_links), "links": description_links},
        )

        caption = None if metadata_only else choose_caption(info, preferred_languages)
        segments: list[dict[str, Any]] = []
        warnings = list(logger.warnings)
        if caption:
            payload = None
            try:
                with ydl.urlopen(caption["url"]) as response:
                    payload = response.read()
            except Exception:
                try:
                    import urllib.request

                    req = urllib.request.Request(
                        caption["url"],
                        headers={
                            "User-Agent": (
                                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                                "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
                            )
                        },
                    )
                    with urllib.request.urlopen(req, timeout=30) as response:
                        payload = response.read()
                except Exception as exc:
                    warnings.append(f"Failed to download captions: {exc}")

            if payload:
                if caption["extension"] == "json3":
                    raw_segments = parse_json3(payload)
                elif caption["extension"] == "vtt":
                    raw_segments = remove_rolling_duplicates(parse_vtt(payload))
                else:  # Defensive: choose_caption currently filters these out.
                    raw_segments = []
                segments = merge_readable_segments(raw_segments)
            else:
                caption = None
        available = available_caption_languages(info)

    if not metadata_only and not segments and audio_fallback != "never":
        duration_minutes = float(metadata.get("duration_seconds") or 0) / 60.0
        if duration_minutes > max_transcription_minutes:
            warnings.append(
                f"Local audio fallback was not attempted because the video is {duration_minutes:.1f} minutes, "
                f"above the {max_transcription_minutes}-minute safety limit."
            )
        else:
            try:
                segments, caption, fallback_warnings = transcribe_audio_locally(
                    url,
                    preferred_languages,
                    fallback_mode=audio_fallback,
                    requested_model=whisper_model,
                )
                warnings.extend(fallback_warnings)
            except Exception as exc:
                warnings.append(f"Local audio transcription fallback unavailable: {exc}")

    if not metadata_only and not segments:
        warnings.append(f"No usable transcript was produced. Available YouTube caption languages: {available}")

    artifact_paths: dict[str, str] = {
        "ingest": str((video_dir / "ingest.json").resolve()),
        "metadata": str((video_dir / "metadata.json").resolve()),
        "description_links": str((video_dir / "description-links.json").resolve()),
    }
    transcript_summary: dict[str, Any] = {
        "available": bool(segments),
        "source": caption.get("source") if caption else None,
        "language": caption.get("language") if caption else None,
        "format": caption.get("extension") if caption else None,
        "segment_count": len(segments),
        "word_count": sum(len(segment["text"].split()) for segment in segments),
        "sha256": transcript_digest(segments) if segments else None,
        "first_timestamp": segments[0]["start"] if segments else None,
        "last_timestamp": segments[-1]["end"] if segments else None,
        "timeline_span_ratio": None,
    }

    duration = float(metadata.get("duration_seconds") or 0)
    if segments and duration > 0:
        span = max(0.0, float(segments[-1]["end"]) - float(segments[0]["start"]))
        transcript_summary["timeline_span_ratio"] = round(min(1.0, span / duration), 4)
        if span / duration < 0.65:
            warnings.append(
                "Captions span less than 65% of the video timeline. The video may contain long silent or visual "
                "sections, or the transcript may be incomplete."
            )
    if caption and caption.get("source") == "automatic":
        warnings.append(
            "Transcript uses automatic captions; verify names, numbers, commands, and code against the video "
            "or linked sources."
        )

    if segments:
        if caption is None:  # Defensive: every transcript source records its provenance.
            raise RuntimeError("Transcript segments were produced without caption provenance.")
        transcript_payload = {
            "schema_version": SCHEMA_VERSION,
            "video_id": video_id,
            "source_url": metadata.get("webpage_url"),
            "caption": {
                "source": caption.get("source"),
                "language": caption.get("language"),
                "extension": caption.get("extension"),
                "name": caption.get("name"),
            },
            "segment_count": len(segments),
            "segments": segments,
        }
        chunks = build_chunks(segments)
        chapters = build_chapters(metadata.get("chapters") or [], segments, metadata.get("duration_seconds"))
        atomic_write_json(video_dir / "transcript.json", transcript_payload)
        atomic_write_text(
            video_dir / "transcript.txt",
            "\n".join(f"[{format_timestamp(s['start'])}] {s['text']}" for s in segments) + "\n",
        )
        atomic_write_text(video_dir / "transcript.md", render_transcript_markdown(metadata, caption, segments))
        atomic_write_json(
            video_dir / "chunks.json",
            {
                "schema_version": SCHEMA_VERSION,
                "video_id": video_id,
                "complete_transcript": True,
                "chunk_count": len(chunks),
                "chunks": chunks,
            },
        )
        atomic_write_json(
            video_dir / "chapters.json",
            {"schema_version": SCHEMA_VERSION, "video_id": video_id, "chapters": chapters},
        )
        artifact_paths.update(
            {
                "transcript_json": str((video_dir / "transcript.json").resolve()),
                "transcript_text": str((video_dir / "transcript.txt").resolve()),
                "transcript_markdown": str((video_dir / "transcript.md").resolve()),
                "chunks": str((video_dir / "chunks.json").resolve()),
                "chapters": str((video_dir / "chapters.json").resolve()),
            }
        )

    status = "metadata-only" if metadata_only else ("complete" if segments else "partial")
    ingest = {
        "schema_version": SCHEMA_VERSION,
        "script_version": SCRIPT_VERSION,
        "ingested_at": utc_now(),
        "status": status,
        "cache_hit": False,
        "video": {
            "id": video_id,
            "title": metadata.get("title"),
            "url": metadata.get("webpage_url"),
            "channel": metadata.get("channel"),
            "duration_seconds": metadata.get("duration_seconds"),
            "duration": metadata.get("duration"),
        },
        "transcript": transcript_summary,
        "description_link_count": len(description_links),
        "warnings": list(dict.fromkeys(warnings)),
        "files": artifact_paths,
    }
    atomic_write_json(video_dir / "ingest.json", ingest)
    return ingest


def playlist_id_from_url(url: str) -> str | None:
    values = parse_qs(urlparse(url).query).get("list") or []
    return values[0] if values else None


def playlist_entry_url(entry: dict[str, Any]) -> str | None:
    entry_url = entry.get("webpage_url") or entry.get("url")
    if isinstance(entry_url, str) and entry_url.startswith(("http://", "https://")):
        return entry_url
    entry_id = entry.get("id") or entry_url
    if entry_id:
        return f"https://www.youtube.com/watch?v={entry_id}"
    return None


def playlist_entry_status(cache_root: Path, video_id: str | None) -> dict[str, Any]:
    if not video_id:
        return {"processed": False, "status": "unavailable"}
    ingest = read_json(cache_root / "videos" / video_id / "ingest.json")
    if not ingest:
        return {"processed": False, "status": "pending"}
    transcript_available = bool((ingest.get("transcript") or {}).get("available"))
    return {
        "processed": transcript_available,
        "status": ingest.get("status") or "unknown",
        "ingest_path": str((cache_root / "videos" / video_id / "ingest.json").resolve()),
    }


def render_playlist_markdown(manifest: dict[str, Any]) -> str:
    lines = [
        f"# {manifest.get('title') or manifest.get('id')}",
        "",
        f"- Source: {manifest.get('url')}",
        f"- Channel: {manifest.get('channel') or 'Unknown'}",
        f"- Videos: {manifest.get('video_count')}",
        f"- Processed: {manifest.get('processed_count')}",
        f"- Remaining: {manifest.get('remaining_count')}",
        f"- Refreshed: {manifest.get('refreshed_at')}",
        "",
        "## Videos",
        "",
    ]
    for entry in manifest.get("entries", []):
        marker = "x" if entry.get("processed") else " "
        duration = f" ({format_timestamp(entry.get('duration_seconds'))})" if entry.get("duration_seconds") else ""
        lines.append(
            f"- [{marker}] {entry.get('index')}. {entry.get('title') or '[Unavailable video]'}{duration} "
            f"- {entry.get('url') or 'No URL'}"
        )
    return "\n".join(lines).rstrip() + "\n"


def summarize_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    next_entry = next(
        (entry for entry in manifest.get("entries", []) if not entry.get("unavailable") and not entry.get("processed")),
        None,
    )
    next_summary = None
    if next_entry:
        next_summary = {
            "index": next_entry.get("index"),
            "id": next_entry.get("id"),
            "title": next_entry.get("title"),
            "url": next_entry.get("url"),
            "duration_seconds": next_entry.get("duration_seconds"),
        }
    return {
        "id": manifest.get("id"),
        "title": manifest.get("title"),
        "url": manifest.get("url"),
        "channel": manifest.get("channel"),
        "video_count": manifest.get("video_count"),
        "processed_count": manifest.get("processed_count"),
        "remaining_count": manifest.get("remaining_count"),
        "unavailable_count": manifest.get("unavailable_count"),
        "next_unprocessed": next_summary,
        "warnings": manifest.get("warnings") or [],
        "files": manifest.get("files") or {},
    }


def refresh_playlist(url: str, cache_root: Path) -> dict[str, Any]:
    if yt_dlp is None:
        raise RuntimeError("yt-dlp is required. Install the Python package or CLI before using this skill.")
    logger = CaptureLogger()
    with yt_dlp.YoutubeDL(ydl_options(logger, playlist=True)) as ydl:
        info = ydl.extract_info(url, download=False)
    if not isinstance(info, dict):
        raise RuntimeError("yt-dlp did not return playlist metadata.")

    playlist_id = str(info.get("id") or playlist_id_from_url(url) or "unknown-playlist")
    entries: list[dict[str, Any]] = []
    processed_count = 0
    unavailable_count = 0
    for index, raw_entry in enumerate(info.get("entries") or [], start=1):
        entry = raw_entry or {}
        video_id = str(entry.get("id")) if entry.get("id") else None
        title = entry.get("title")
        unavailable = not video_id or title in {"[Private video]", "[Deleted video]"}
        if unavailable:
            unavailable_count += 1
        state = playlist_entry_status(cache_root, video_id)
        processed_count += int(bool(state.get("processed")))
        entries.append(
            {
                "index": index,
                "id": video_id,
                "title": title,
                "url": playlist_entry_url(entry),
                "duration_seconds": entry.get("duration"),
                "channel": entry.get("channel") or entry.get("uploader"),
                "unavailable": unavailable,
                **state,
            }
        )

    remaining_count = sum(1 for entry in entries if not entry["unavailable"] and not entry["processed"])
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "refreshed_at": utc_now(),
        "id": playlist_id,
        "title": info.get("title"),
        "url": info.get("webpage_url") or url,
        "channel": info.get("channel") or info.get("uploader"),
        "channel_id": info.get("channel_id") or info.get("uploader_id"),
        "description": info.get("description") or "",
        "video_count": len(entries),
        "processed_count": processed_count,
        "remaining_count": remaining_count,
        "unavailable_count": unavailable_count,
        "warnings": logger.warnings,
        "entries": entries,
    }
    playlist_dir = cache_root / "playlists" / playlist_id
    playlist_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_json(playlist_dir / "manifest.json", manifest)
    atomic_write_text(playlist_dir / "manifest.md", render_playlist_markdown(manifest))
    manifest["files"] = {
        "manifest_json": str((playlist_dir / "manifest.json").resolve()),
        "manifest_markdown": str((playlist_dir / "manifest.md").resolve()),
    }
    return manifest


def process_playlist(
    url: str,
    cache_root: Path,
    mode: str,
    preferred_languages: list[str],
    *,
    max_videos: int,
    force: bool,
    metadata_only: bool,
    audio_fallback: str,
    whisper_model: str,
    max_transcription_minutes: int,
) -> dict[str, Any]:
    manifest = refresh_playlist(url, cache_root)
    result: dict[str, Any] = {
        "status": "manifest-ready",
        "mode": mode,
        "playlist": summarize_manifest(manifest),
        "processed_this_run": [],
    }
    if mode == "manifest":
        return result

    pending = [entry for entry in manifest["entries"] if not entry["unavailable"] and not entry["processed"]]
    if mode == "next":
        pending = pending[:1]
    elif mode == "all":
        pending = pending[:max_videos]

    for entry in pending:
        if not entry.get("url"):
            continue
        result["processed_this_run"].append(
            ingest_video(
                entry["url"],
                cache_root,
                preferred_languages,
                force=force,
                metadata_only=metadata_only,
                audio_fallback=audio_fallback,
                whisper_model=whisper_model,
                max_transcription_minutes=max_transcription_minutes,
            )
        )
    result["status"] = "processed" if result["processed_this_run"] else "nothing-pending"
    result["playlist"] = summarize_manifest(refresh_playlist(url, cache_root))
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Cache complete available YouTube captions, metadata, description links, and playlist state."
    )
    parser.add_argument("url", help="YouTube video or playlist URL")
    parser.add_argument(
        "--output-root",
        type=Path,
        default=default_cache_root(),
        help="Cache root (default: FRIDAY_YOUTUBE_CACHE or the OS local application-data directory)",
    )
    parser.add_argument(
        "--languages",
        default="en,en-US,en-GB",
        help="Comma-separated caption language preferences; any available language is a final fallback",
    )
    parser.add_argument(
        "--playlist-mode",
        choices=("auto", "manifest", "next", "all"),
        default="auto",
        help="Playlist handling. auto registers pure playlist URLs and ingests ordinary video URLs.",
    )
    parser.add_argument(
        "--max-videos",
        type=int,
        default=10,
        help="Maximum unprocessed videos for --playlist-mode all (default: 10, maximum: 100)",
    )
    parser.add_argument("--metadata-only", action="store_true", help="Save metadata and links without captions")
    parser.add_argument(
        "--audio-fallback",
        choices=("never", "cached", "download"),
        default="cached",
        help=(
            "When captions are absent: never disables local speech-to-text; cached uses only an existing "
            "faster-whisper model; download may fetch a model and should be used only with approval"
        ),
    )
    parser.add_argument(
        "--whisper-model",
        default="auto",
        help="faster-whisper model name for audio fallback (default: best compatible cached model)",
    )
    parser.add_argument(
        "--max-transcription-minutes",
        type=int,
        default=180,
        help="Do not run local speech-to-text above this duration (default: 180)",
    )
    parser.add_argument("--force", action="store_true", help="Refresh an existing cached video")
    parser.add_argument("--version", action="version", version=SCRIPT_VERSION)
    return parser


def main(argv: list[str] | None = None) -> int:
    if sys.platform == "win32":
        import io

        if hasattr(sys.stdout, "buffer"):
            sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
        if hasattr(sys.stderr, "buffer"):
            sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

    parser = build_parser()
    args = parser.parse_args(argv)
    if args.max_videos < 1 or args.max_videos > 100:
        parser.error("--max-videos must be between 1 and 100")
    if args.max_transcription_minutes < 1:
        parser.error("--max-transcription-minutes must be positive")
    preferred_languages = [value.strip() for value in args.languages.split(",") if value.strip()]
    if not preferred_languages:
        parser.error("--languages must contain at least one language")
    cache_root = args.output_root.expanduser().resolve()
    cache_root.mkdir(parents=True, exist_ok=True)

    mode = args.playlist_mode
    if mode == "auto":
        mode = "manifest" if is_playlist_only_url(args.url) else "video"

    try:
        if mode == "video":
            result = ingest_video(
                args.url,
                cache_root,
                preferred_languages,
                force=args.force,
                metadata_only=args.metadata_only,
                audio_fallback=args.audio_fallback,
                whisper_model=args.whisper_model,
                max_transcription_minutes=args.max_transcription_minutes,
            )
        else:
            result = process_playlist(
                args.url,
                cache_root,
                mode,
                preferred_languages,
                max_videos=args.max_videos,
                force=args.force,
                metadata_only=args.metadata_only,
                audio_fallback=args.audio_fallback,
                whisper_model=args.whisper_model,
                max_transcription_minutes=args.max_transcription_minutes,
            )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:  # Keep CLI failure machine-readable for agents.
        error = {
            "status": "error",
            "error_type": type(exc).__name__,
            "message": str(exc),
            "url": args.url,
        }
        print(json.dumps(error, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
