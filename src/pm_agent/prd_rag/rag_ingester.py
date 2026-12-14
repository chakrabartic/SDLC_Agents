#!/usr/bin/env python3
"""Bucket watcher and recursive multimodal pre-processor that keeps one Gemini Enterprise Data Store in sync.

The unstructured Data Store cannot index video, audio, or Outlook / RFC 822 emails directly. This module converts
them into Markdown plus extracted subresources, and keeps the Data Store in sync with the bucket:

* derived Markdown ``<source>.md``, rendered in Python (never by the model) with clickable links back to the source;
* derived subresources ``<source>-data/<subresource>``: video keyframes ``<n>.jpeg`` and email attachments. An
  attachment that is itself media or an email gets its own ``<attachment>.md`` and ``<attachment>-data/`` (the
  recursion depth is bounded).

Robustness guarantees (``tests/unit/test_prd_rag_ingester.py`` exercises each one):

1. **Per-source isolation.** A corrupt email, a failed Gemini call or a missing ``ffmpeg`` fails only that source.
   The source is listed in ``failed_sources`` and retried on the next pass, because its generation is not committed.
2. **Write new outputs, then prune old ones.** Derived objects are generated and uploaded first. Only then are
   objects under ``<source>-data/`` that the new output no longer references deleted, so a failure part-way through
   never leaves Markdown that links to deleted keyframes.
3. **Two-phase state with compare-and-swap writes** (``watcher_state``). Processing results are committed before the
   Data Store is touched, and the ``pending_import`` / ``pending_delete`` queues are drained only after the Data
   Store accepts the changes. A failed ``ImportDocuments`` call is therefore retried without re-running Gemini, and a
   concurrent writer stops the pass instead of causing a lost update.
4. **Model output fails closed.** Scenes come from structured output validated by Pydantic. A truncated
   (``MAX_TOKENS``), blocked, empty or malformed response raises an error and is never indexed. Untrusted text is
   Markdown-escaped (``markdown_text``).
5. **Bounded work.** Recursion depth, attachment size, keyframe count, ``ffmpeg`` run time, Gemini retries and
   timeouts, and import batch size are all explicit, validated limits.
6. **No full-index scans.** A document imported with ``data_schema="content"`` has the ID ``hex(SHA256(uri))[:32]``
   (``GcsSource.data_schema`` contract), so stale documents are deleted by ID instead of by listing the Data Store.

Gemini is called through ``genai.Client(enterprise=True, …)`` with Application Default Credentials. API keys are
refused (GEMINI.md). Usage: ``python -m pm_agent.prd_rag.rag_ingester --bucket gs://<bucket>/<prefix> --once``.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import logging
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import pydantic
from google.api_core.exceptions import NotFound
from google.genai import types as genai_types

from pm_agent.prd_rag import DEFAULT_DATA_STORE_ID, DEFAULT_GE_LOCATION, DEFAULT_MODEL
from pm_agent.prd_rag.email_parsing import (Attachment, ParsedEmail, html_to_plain_text, parse_email_bytes,
                                            parse_eml_bytes, parse_msg_bytes, sanitize_attachment_name)
from pm_agent.prd_rag.errors import (ConfigError, EmailParseError, IngestError, MediaAnalysisError,
                                     MediaProcessingError, WatcherStateConflict, WatcherStateError)
from pm_agent.prd_rag.markdown_text import md_block, md_code, md_inline, md_link, md_table_cell
from pm_agent.prd_rag.watcher_state import STATE_OBJECT, StateStore, WatcherState, state_object_path
from pm_agent.settings import ConfigurationError, refuse_api_keys

if TYPE_CHECKING:  # pragma: no cover - the heavy clients are imported lazily by the builders below
    from google import genai
    from google.cloud import discoveryengine_v1, storage

__all__ = [
    "Attachment", "ConfigError", "DataStoreIndex", "EmailParseError", "IngestContext", "IngestError",
    "IngesterConfig", "MediaAnalysisError", "MediaProcessingError", "ParsedEmail", "ProcessResult", "STATE_OBJECT",
    "ScanReport", "Scene", "StateStore", "WatcherState", "WatcherStateConflict", "WatcherStateError",
    "build_context", "build_index", "document_id_for_uri", "html_to_plain_text", "is_derived_object", "main",
    "parse_bucket_and_prefix", "parse_email_bytes", "parse_eml_bytes", "parse_msg_bytes", "process_object",
    "run_once", "run_watch_loop", "sanitize_attachment_name", "scan_and_process_bucket_changes",
]

LOG = logging.getLogger(__name__)

DEFAULT_BROWSER_HOST = "storage.cloud.google.com"
MARKDOWN_TYPE = "text/markdown"
EXIT_OK, EXIT_FAILURES, EXIT_USAGE = 0, 1, 2
RETRYABLE_HTTP_STATUSES = (408, 429, 500, 502, 503, 504)
MAX_SCENE_OUTPUT_TOKENS = 65536

MEDIA_MIME: dict[str, str] = {
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".avi": "video/x-msvideo",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".m4a": "audio/mp4",
    ".flac": "audio/flac",
    ".ogg": "audio/ogg",
}
EMAIL_EXTENSIONS = frozenset({".msg", ".eml"})
IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp"})
NATIVE_DOC_EXTENSIONS = frozenset({".pdf", ".docx", ".pptx", ".xlsx", ".txt", ".html", ".md"}) | IMAGE_EXTENSIONS
SOURCE_EXTENSIONS = frozenset(MEDIA_MIME) | EMAIL_EXTENSIONS

_SRC_EXT_PATTERN = "|".join(sorted(ext.lstrip(".") for ext in SOURCE_EXTENSIONS))
_DERIVED_PATH_RE = re.compile(rf"\.(?:{_SRC_EXT_PATTERN})(?:-data/|\.md$)", re.IGNORECASE)

_PROJECT_RE = re.compile(r"^(?:[a-z][a-z0-9.:-]{4,61}[a-z0-9]|[0-9]{6,20})$")  # project id or project number
_BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]$")
_RESOURCE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
_LOCATION_RE = re.compile(r"^[a-z][a-z0-9-]{0,40}$")
_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/@:-]*$")
_HOST_RE = re.compile(r"^[a-z0-9][a-z0-9.-]*(:[0-9]{1,5})?$")


# ============================================================================================ configuration
@dataclass(frozen=True)
class IngesterConfig:
    """Validated settings for one watcher (a bucket prefix and the Data Store it feeds)."""

    project_id: str
    bucket: str
    prefix: str = ""
    data_store_id: str = DEFAULT_DATA_STORE_ID
    location: str = DEFAULT_GE_LOCATION  # Data Store location: global | us | eu
    gemini_location: str = DEFAULT_GE_LOCATION  # Gemini 3.x models are served from the global endpoint
    model: str = DEFAULT_MODEL
    browser_host: str = DEFAULT_BROWSER_HOST
    extract_keyframes: bool = True
    frame_interval_sec: int = 4
    max_frames: int = 150
    max_recursion_depth: int = 3
    max_attachment_bytes: int = 100 * 1024 * 1024  # per-file limit for data_schema="content" imports
    import_batch_size: int = 1000
    import_timeout_sec: float = 1800.0
    ffmpeg_timeout_sec: float = 1800.0
    gemini_timeout_sec: float = 900.0
    gemini_attempts: int = 5

    def __post_init__(self) -> None:
        object.__setattr__(self, "prefix", self.prefix.strip("/"))
        problems = [message for failed, message in self._checks() if failed]
        if problems:
            raise ConfigError("; ".join(problems))

    def _checks(self) -> list[tuple[bool, str]]:
        timeouts = (self.import_timeout_sec, self.ffmpeg_timeout_sec, self.gemini_timeout_sec)
        return [
            (not _PROJECT_RE.match(self.project_id), f"invalid project id {self.project_id!r}"),
            (not _BUCKET_RE.match(self.bucket), f"invalid bucket name {self.bucket!r}"),
            (not _RESOURCE_ID_RE.match(self.data_store_id), f"invalid data store id {self.data_store_id!r}"),
            (not _LOCATION_RE.match(self.location), f"invalid Data Store location {self.location!r}"),
            (not _LOCATION_RE.match(self.gemini_location), f"invalid Gemini location {self.gemini_location!r}"),
            (not _MODEL_RE.match(self.model), f"invalid model {self.model!r}"),
            (not _HOST_RE.match(self.browser_host), f"invalid browser host {self.browser_host!r}"),
            ("\x00" in self.prefix, "the object prefix contains a NUL byte"),
            (not 1 <= self.frame_interval_sec <= 3600, "frame_interval_sec must be within 1..3600"),
            (not 1 <= self.max_frames <= 10_000, "max_frames must be within 1..10000"),
            (not 0 <= self.max_recursion_depth <= 10, "max_recursion_depth must be within 0..10"),
            (self.max_attachment_bytes < 1, "max_attachment_bytes must be positive"),
            (not 1 <= self.import_batch_size <= 100_000, "import_batch_size must be within 1..100000"),
            (min(timeouts) <= 0, "timeouts must be positive"),
            (not 1 <= self.gemini_attempts <= 10, "gemini_attempts must be within 1..10"),
        ]


# ============================================================================================ paths & context
def parse_bucket_and_prefix(bucket_arg: str) -> tuple[str, str]:
    """Splits ``gs://<bucket>/<optional_prefix>`` (or ``<bucket>/<prefix>``) into ``(bucket, prefix)``."""
    cleaned = bucket_arg.strip()
    cleaned = cleaned[len("gs://"):] if cleaned.startswith("gs://") else cleaned
    bucket, _, prefix = cleaned.partition("/")
    return bucket, prefix.strip("/")


def is_derived_object(object_name: str) -> bool:
    """True only for generated ``<source>.md`` files and objects inside ``<source>-data/``."""
    return bool(_DERIVED_PATH_RE.search(object_name))


def suffix_of(object_path: str) -> str:
    return pathlib.PurePosixPath(object_path).suffix.lower()


def markdown_path(object_path: str) -> str:
    return f"{object_path}.md"


def data_folder(object_path: str) -> str:
    return f"{object_path}-data"


def document_id_for_uri(uri: str) -> str:
    """Data Store document ID for content imported from *uri*: the first 128 bits of SHA-256, hex (``GcsSource``)."""
    return hashlib.sha256(uri.encode("utf-8")).hexdigest()[:32]


def _quote_path(path: str) -> str:
    return "/".join(urllib.parse.quote(part, safe="") for part in path.split("/"))


@dataclass
class IngestContext:
    """One watcher's bucket, Gemini client and configuration (no module-level clients or globals)."""

    config: IngesterConfig
    bucket: storage.Bucket
    gemini: genai.Client

    def gcs_uri(self, path: str) -> str:
        return f"gs://{self.config.bucket}/{path}"

    def _project_query(self) -> str:
        return f"?project={urllib.parse.quote(self.config.project_id, safe='')}"

    def browser_url(self, path: str) -> str:
        return f"https://{self.config.browser_host}/{self.config.bucket}/{_quote_path(path)}"

    def console_url(self, path: str) -> str:
        return (f"https://console.cloud.google.com/storage/browser/_details/{self.config.bucket}/"
                f"{_quote_path(path)}{self._project_query()}")

    def console_folder_url(self, folder: str) -> str:
        return (f"https://console.cloud.google.com/storage/browser/{self.config.bucket}/"
                f"{_quote_path(folder.strip('/'))}{self._project_query()}")

    def download(self, path: str) -> bytes:
        return bytes(self.bucket.blob(path).download_as_bytes())

    def upload(self, path: str, data: bytes | str, content_type: str) -> str:
        self.bucket.blob(path).upload_from_string(data, content_type=content_type)
        return path

    def delete_quietly(self, path: str) -> None:
        """Deletes one object; an object that is already gone counts as deleted."""
        try:
            self.bucket.blob(path).delete()
        except NotFound:
            LOG.debug("already deleted: %s", path)

    def prune(self, folder: str, keep: set[str]) -> list[str]:
        """Deletes every object under ``<folder>/`` that is not in *keep* and returns what it deleted."""
        removed = []
        for blob in self.bucket.list_blobs(prefix=f"{folder.rstrip('/')}/"):
            if blob.name not in keep:
                self.delete_quietly(blob.name)
                removed.append(str(blob.name))
        return removed


@dataclass
class ProcessResult:
    """What processing one object produced: Data Store inputs, the objects it owns, and non-fatal warnings."""

    indexable: list[str] = field(default_factory=list)
    written: set[str] = field(default_factory=set)
    warnings: list[str] = field(default_factory=list)

    def absorb(self, child: ProcessResult) -> None:
        self.indexable.extend(path for path in child.indexable if path not in self.indexable)
        self.written.update(child.written)
        self.warnings.extend(child.warnings)


def _lineage_lines(ctx: IngestContext, object_path: str, label: str) -> list[str]:
    md, folder = markdown_path(object_path), data_folder(object_path)
    return [
        "## Source & Lineage Links",
        f"- **{label}**: {md_link(object_path, ctx.browser_url(object_path))} | "
        f"[GCP Console]({ctx.console_url(object_path)}) | {md_code(ctx.gcs_uri(object_path))}",
        f"- **Processed Markdown (`.md`)**: {md_link(md, ctx.console_url(md))} | {md_code(ctx.gcs_uri(md))}",
        f"- **Extracted Subresources Folder (`-data`)**: {md_link(folder + '/', ctx.console_folder_url(folder))} | "
        f"{md_code(ctx.gcs_uri(folder) + '/')}",
    ]


# ============================================================================================ 1. video & audio
class Scene(pydantic.BaseModel):
    """One chronological scene of a recording (also the Gemini ``response_schema``)."""

    start_sec: int
    end_sec: int
    title: str
    on_screen_text: str
    spoken_audio: str
    key_facts: list[str]

    @pydantic.model_validator(mode="after")
    def _ordered(self) -> Scene:
        if self.start_sec < 0 or self.end_sec < self.start_sec:
            raise ValueError(f"invalid scene bounds {self.start_sec}s..{self.end_sec}s")
        return self


_SCENES = pydantic.TypeAdapter(list[Scene])

SCENE_PROMPT = (
    "Segment this recording into chronological scenes. For each scene return "
    "exact start_sec and end_sec, a concise title, all visible on-screen text, "
    "a verbatim transcript of spoken audio, and key_facts (metrics, KPI targets, "
    "dollar amounts, risk score thresholds, and approval codes)."
)


@dataclass(frozen=True)
class Frame:
    number: int
    timestamp_sec: int
    object_path: str


def analyze_media(ctx: IngestContext, object_path: str, mime_type: str) -> list[Scene]:
    """Scene breakdown of a recording that Gemini streams directly from GCS (``Part.from_uri``, no inline limits)."""
    response = ctx.gemini.models.generate_content(
        model=ctx.config.model,
        contents=[genai_types.Part.from_uri(file_uri=ctx.gcs_uri(object_path), mime_type=mime_type), SCENE_PROMPT],
        config=genai_types.GenerateContentConfig(
            temperature=0.1,
            media_resolution=genai_types.MediaResolution.MEDIA_RESOLUTION_LOW,  # multi-hour media fits the context
            response_mime_type="application/json",
            response_schema=list[Scene],
            max_output_tokens=MAX_SCENE_OUTPUT_TOKENS,
        ),
    )
    return validated_scenes(response, object_path)


def _enum_name(value: object) -> str:
    if value is None:
        return ""
    name = getattr(value, "name", None)
    return name if isinstance(name, str) else str(value)


def validated_scenes(response: Any, object_path: str) -> list[Scene]:
    """Parses a structured-output response and fails closed: only a complete, schema-valid, non-empty list passes."""
    candidates = getattr(response, "candidates", None) or []
    finish = _enum_name(getattr(candidates[0], "finish_reason", None)) if candidates else ""
    if finish not in ("", "STOP", "FINISH_REASON_UNSPECIFIED"):
        raise MediaAnalysisError(f"scene extraction for {object_path!r} stopped early (finish_reason={finish})")
    try:
        scenes = _SCENES.validate_python(getattr(response, "parsed", None))
    except pydantic.ValidationError as exc:
        raise MediaAnalysisError(f"malformed scene breakdown for {object_path!r} "
                                 f"({exc.error_count()} validation error(s))") from exc
    if not scenes:
        raise MediaAnalysisError(f"empty scene breakdown for {object_path!r}")
    return sorted(scenes, key=lambda scene: (scene.start_sec, scene.end_sec))


Runner = Callable[..., Any]  # ``subprocess.run``-compatible; injectable for tests


def extract_video_frames_jpeg(local_video_path: str, out_dir: str, *, every_sec: int = 4, max_frames: int = 150,
                              timeout_sec: float = 1800.0, runner: Runner = subprocess.run) -> list[pathlib.Path]:
    """Extracts ``1.jpeg``, ``2.jpeg``, … (one frame every *every_sec* seconds) in one bounded ``ffmpeg`` pass."""
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise MediaProcessingError("ffmpeg not found on PATH: install ffmpeg or run with --no-keyframes")
    command = [ffmpeg, "-nostdin", "-y", "-loglevel", "error", "-i", local_video_path, "-vf", f"fps=1/{every_sec}",
               "-frames:v", str(max_frames), "-q:v", "2", str(pathlib.Path(out_dir) / "%d.jpeg")]
    try:
        completed = runner(command, check=False, capture_output=True, text=True, timeout=timeout_sec)
    except subprocess.TimeoutExpired as exc:
        raise MediaProcessingError(f"ffmpeg timed out after {timeout_sec:.0f}s") from exc
    if completed.returncode != 0:
        stderr = (completed.stderr or "").strip()[-500:]
        raise MediaProcessingError(f"ffmpeg exited with status {completed.returncode}: {stderr}")
    frames = [path for path in pathlib.Path(out_dir).glob("*.jpeg") if path.stem.isdigit()]
    return sorted(frames, key=lambda path: int(path.stem))


def _extract_and_upload_frames(ctx: IngestContext, object_path: str) -> list[Frame]:
    cfg = ctx.config
    frames: list[Frame] = []
    with tempfile.TemporaryDirectory(prefix="rag-frames-") as tmp:
        local_video = os.path.join(tmp, "source_video")
        ctx.bucket.blob(object_path).download_to_filename(local_video)
        for jpeg in extract_video_frames_jpeg(local_video, tmp, every_sec=cfg.frame_interval_sec,
                                              max_frames=cfg.max_frames, timeout_sec=cfg.ffmpeg_timeout_sec):
            number = int(jpeg.stem)
            frame_path = ctx.upload(f"{data_folder(object_path)}/{jpeg.name}", jpeg.read_bytes(), "image/jpeg")
            frames.append(Frame(number, (number - 1) * cfg.frame_interval_sec, frame_path))
    return frames


def _nearest_frame(frames: Sequence[Frame], timestamp_sec: int) -> Frame | None:
    return min(frames, key=lambda frame: abs(frame.timestamp_sec - timestamp_sec), default=None)


def _frames_table(ctx: IngestContext, object_path: str, frames: Sequence[Frame]) -> list[str]:
    if not frames:
        return []
    src_url, basename = ctx.browser_url(object_path), pathlib.PurePosixPath(object_path).name
    lines = ["## Extracted Frame Screenshots (`<full_path_of_original>-data/<frame_number>.jpeg`)", "",
             "| Frame # | Timestamp | Original Video Source Link | Extracted Frame Screenshot Link | GCS URI |",
             "| :-- | :-- | :-- | :-- | :-- |"]
    for frame in frames:
        source_link = md_link(f"{basename} (t={frame.timestamp_sec}s)", f"{src_url}#t={frame.timestamp_sec}")
        frame_link = md_link(frame.object_path, ctx.browser_url(frame.object_path))
        lines.append(f"| Frame {frame.number} (`{frame.number}.jpeg`) | `{frame.timestamp_sec}s` | {source_link} "
                     f"| {frame_link} ([Console]({ctx.console_url(frame.object_path)})) "
                     f"| {md_table_cell(md_code(ctx.gcs_uri(frame.object_path)))} |")
    return [*lines, ""]


def _scene_lines(ctx: IngestContext, object_path: str, index: int, scene: Scene, frames: Sequence[Frame]) -> list[str]:
    src_url, at = ctx.browser_url(object_path), scene.start_sec
    # The source link sits in every heading so that ``includeAncestorHeadings`` attaches it to every chunk.
    lines = [f"### Scene {index} [{scene.start_sec:02d}s - {scene.end_sec:02d}s]: {md_inline(scene.title)} "
             f"([Original Source @ {at}s]({src_url}#t={at}))"]
    nearest = _nearest_frame(frames, at)
    if nearest is not None:
        frame_link = md_link(f"{nearest.object_path} (t={nearest.timestamp_sec}s)",
                             ctx.browser_url(nearest.object_path))
        lines.append(f"- **Frame Screenshot**: {frame_link} ({md_code(ctx.gcs_uri(nearest.object_path))})")
    lines.append(f"- **Original Source Deep Link**: {md_link(f'{object_path}#t={at}', f'{src_url}#t={at}')} "
                 f"({md_code(ctx.gcs_uri(object_path))})")
    if scene.on_screen_text:
        lines.append(f"- **On-Screen Text**: {md_inline(scene.on_screen_text)}")
    if scene.spoken_audio:
        lines.append(f"- **Spoken Audio Transcript**: {md_inline(scene.spoken_audio)}")
    if scene.key_facts:
        lines.append("- **Key Facts & Metrics**:")
        lines.extend(f"  - {md_inline(fact)}" for fact in scene.key_facts)
    return [*lines, ""]


def render_media_markdown(ctx: IngestContext, object_path: str, scenes: Sequence[Scene],
                          frames: Sequence[Frame]) -> str:
    """Renders ``<source>.md`` for a recording: lineage links, keyframe table and timestamped scenes."""
    src_url = ctx.browser_url(object_path)
    lines = [f"# Multimodal Media Analysis: {md_link(pathlib.PurePosixPath(object_path).name, src_url)}", "",
             *_lineage_lines(ctx, object_path, "Original Source File"), "",
             *_frames_table(ctx, object_path, frames),
             f"## Timestamped Scene & Audio Breakdown (Source: {md_link(object_path, src_url)})", ""]
    for index, scene in enumerate(scenes, start=1):
        lines.extend(_scene_lines(ctx, object_path, index, scene, frames))
    return "\n".join(lines)


def process_video_to_markdown_and_screenshots(ctx: IngestContext, object_path: str,
                                              mime_type: str = "video/mp4") -> ProcessResult:
    """Writes ``<source>.md``, plus ``<source>-data/<n>.jpeg`` keyframes for video, for one recording.

    The order keeps the derived set consistent: Gemini analysis (no side effects), then keyframes, then the Markdown,
    and finally pruning of objects the new output no longer references.
    """
    scenes = analyze_media(ctx, object_path, mime_type)
    wants_frames = mime_type.startswith("video/") and ctx.config.extract_keyframes
    frames = _extract_and_upload_frames(ctx, object_path) if wants_frames else []
    markdown = render_media_markdown(ctx, object_path, scenes, frames)
    md_path = ctx.upload(markdown_path(object_path), markdown, MARKDOWN_TYPE)
    result = ProcessResult(indexable=[md_path, *(frame.object_path for frame in frames)])
    result.written.update(result.indexable)
    ctx.prune(data_folder(object_path), keep=result.written)
    return result


# ============================================================================================ 2. .msg / .eml
def _derive_attachment(ctx: IngestContext, att_path: str, depth: int) -> tuple[ProcessResult, str]:
    if depth >= ctx.config.max_recursion_depth:
        return ProcessResult(indexable=[att_path] if suffix_of(att_path) in NATIVE_DOC_EXTENSIONS else []), ""
    try:
        return process_object(ctx, att_path, depth=depth + 1), ""
    except Exception as exc:  # pylint: disable=broad-exception-caught  # isolate one attachment; email still indexed
        LOG.warning("attachment %s failed: %s", att_path, exc)
        return ProcessResult(), f"{att_path}: {type(exc).__name__}: {exc}"


def _store_attachment(ctx: IngestContext, parent: str, attachment: Attachment, used: set[str], depth: int,
                      result: ProcessResult) -> str:
    safe_name = sanitize_attachment_name(attachment.filename, used)
    att_path = f"{data_folder(parent)}/{safe_name}"
    parent_link = md_link(parent, ctx.browser_url(parent))
    lines = [f"### Attachment: {md_link(safe_name, ctx.browser_url(att_path))} (from {parent_link})"]
    size = len(attachment.data)
    if size > ctx.config.max_attachment_bytes:
        warning = f"{att_path}: skipped, {size} bytes exceed the {ctx.config.max_attachment_bytes}-byte limit"
        result.warnings.append(warning)
        return "\n".join([*lines, f"- **Status**: {md_inline(warning)}"])
    ctx.upload(att_path, attachment.data, attachment.mime_type)
    result.written.add(att_path)
    derived, warning = _derive_attachment(ctx, att_path, depth)
    result.absorb(derived)
    artifacts = ", ".join(md_code(ctx.gcs_uri(path)) for path in derived.indexable) or "none"
    lines += [f"- **Parent Email Source**: {parent_link} ({md_code(ctx.gcs_uri(parent))})",
              f"- **Extracted Subresource Link**: {md_link(att_path, ctx.browser_url(att_path))} | "
              f"[GCP Console]({ctx.console_url(att_path)}) | {md_code(ctx.gcs_uri(att_path))}",
              f"- **MIME Type & Size**: {md_code(attachment.mime_type)} ({size} bytes)",
              f"- **Indexed Artifacts**: {artifacts}"]
    if warning:
        result.warnings.append(warning)
        lines.append(f"- **Processing Warning**: {md_inline(warning)}")
    return "\n".join(lines)


def render_email_markdown(ctx: IngestContext, object_path: str, parsed: ParsedEmail, sections: Sequence[str]) -> str:
    """Renders ``<source>.md`` for an email: lineage links, headers, body and one section per attachment."""
    ext, src_url = suffix_of(object_path), ctx.browser_url(object_path)
    title = parsed.subject or pathlib.PurePosixPath(object_path).name
    lines = [f"# Email Message (`{ext}`): {md_link(title, src_url)}", "",
             *_lineage_lines(ctx, object_path, f"Original Source Email (`{ext}`)"),
             f"- **Container Format**: `{parsed.container_format}`",
             f"- **Subject**: {md_inline(parsed.subject)}",
             f"- **From**: {md_inline(parsed.sender)}",
             f"- **To**: {md_inline(parsed.to)}",
             f"- **Cc**: {md_inline(parsed.cc)}",
             f"- **Date**: {md_inline(parsed.date)}",
             f"- **Message-ID**: {md_code(parsed.message_id)}", "",
             f"## Email Body (Source: {md_link(object_path, src_url)})", "", md_block(parsed.body), ""]
    if sections:
        lines += [f"## Extracted Subresources ({md_code(data_folder(object_path) + '/')})", "", "\n\n".join(sections),
                  ""]
    return "\n".join(lines)


def process_msg_to_markdown_and_subresources(ctx: IngestContext, object_path: str, depth: int = 0) -> ProcessResult:
    """Writes ``<source>.md`` and ``<source>-data/<attachment>`` for one email; attachments recurse (bounded).

    An attachment that fails to process is recorded as a warning, both in the result and in its Markdown section. The
    email itself is still indexed, so one bad attachment never hides the message.
    """
    parsed = parse_email_bytes(ctx.download(object_path), suffix_of(object_path))
    result = ProcessResult()
    used: set[str] = set()
    sections = [_store_attachment(ctx, object_path, att, used, depth, result) for att in parsed.attachments]
    markdown = render_email_markdown(ctx, object_path, parsed, sections)
    md_path = ctx.upload(markdown_path(object_path), markdown, MARKDOWN_TYPE)
    result.indexable.insert(0, md_path)
    result.written.add(md_path)
    ctx.prune(data_folder(object_path), keep=result.written)
    return result


# ============================================================================================ 3. dispatch & index
def process_object(ctx: IngestContext, object_path: str, depth: int = 0) -> ProcessResult:
    """The single recursive dispatcher for media, emails and natively indexed documents (other types: nothing)."""
    ext = suffix_of(object_path)
    if ext in MEDIA_MIME:
        return process_video_to_markdown_and_screenshots(ctx, object_path, MEDIA_MIME[ext])
    if ext in EMAIL_EXTENSIONS:
        return process_msg_to_markdown_and_subresources(ctx, object_path, depth=depth)
    if ext in NATIVE_DOC_EXTENSIONS:
        return ProcessResult(indexable=[object_path])
    return ProcessResult()


def make_document_service_client(location: str = DEFAULT_GE_LOCATION) -> discoveryengine_v1.DocumentServiceClient:
    """A regional or global Discovery Engine ``DocumentServiceClient`` (Application Default Credentials)."""
    from google.api_core.client_options import ClientOptions  # pylint: disable=import-outside-toplevel
    from google.cloud import discoveryengine_v1 as de  # pylint: disable=import-outside-toplevel

    if location and location != "global":
        return de.DocumentServiceClient(client_options=ClientOptions(
            api_endpoint=f"{location}-discoveryengine.googleapis.com"))
    return de.DocumentServiceClient()


@dataclass
class SyncOutcome:
    done: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    operations: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


class DataStoreIndex:
    """The Data Store's default branch, with documents addressed by GCS URI (``data_schema="content"``)."""

    def __init__(self, client: discoveryengine_v1.DocumentServiceClient, project: str, location: str,
                 data_store_id: str, *, batch_size: int = 1000, timeout_sec: float = 1800.0) -> None:
        self._client = client
        self.parent = (f"projects/{project}/locations/{location}/collections/default_collection/"
                       f"dataStores/{data_store_id}/branches/default_branch")
        self._batch_size = batch_size
        self._timeout_sec = timeout_sec

    def import_uris(self, uris: Sequence[str]) -> SyncOutcome:
        """Runs an INCREMENTAL import in batches. A failed batch stays pending, and ``error_samples`` are reported."""
        from google.cloud import discoveryengine_v1 as de  # pylint: disable=import-outside-toplevel

        outcome, ordered = SyncOutcome(), sorted(set(uris))
        for start in range(0, len(ordered), self._batch_size):
            batch = ordered[start:start + self._batch_size]
            try:
                operation = self._client.import_documents(request=de.ImportDocumentsRequest(
                    parent=self.parent, gcs_source=de.GcsSource(input_uris=batch, data_schema="content"),
                    reconciliation_mode=de.ImportDocumentsRequest.ReconciliationMode.INCREMENTAL))
                response = operation.result(timeout=self._timeout_sec)  # type: ignore[no-untyped-call]
            except Exception as exc:  # pylint: disable=broad-exception-caught  # batch stays queued for next pass
                LOG.error("ImportDocuments failed for %d URI(s): %s", len(batch), exc)
                outcome.failed.extend(batch)
                outcome.errors.append(f"{type(exc).__name__}: {exc}")
                continue
            outcome.done.extend(batch)
            outcome.operations.append(str(getattr(getattr(operation, "operation", None), "name", "") or ""))
            samples = [str(getattr(sample, "message", sample)) for sample in getattr(response, "error_samples", [])]
            for message in samples:
                LOG.warning("[ImportWarning] %s", message)
            outcome.errors.extend(samples)
        return outcome

    def delete_uris(self, uris: Sequence[str]) -> SyncOutcome:
        """Deletes documents by their content-schema ID; a document that is already gone counts as deleted."""
        outcome = SyncOutcome()
        for uri in sorted(set(uris)):
            try:
                self._client.delete_document(name=f"{self.parent}/documents/{document_id_for_uri(uri)}")
            except NotFound:
                LOG.debug("document for %s was already gone", uri)
            except Exception as exc:  # pylint: disable=broad-exception-caught  # stays queued for the next pass
                outcome.failed.append(uri)
                outcome.errors.append(f"delete {uri}: {type(exc).__name__}: {exc}")
                continue
            outcome.done.append(uri)
        return outcome


# ============================================================================================ 4. watcher
@dataclass
class ScanReport:
    """The outcome of one watcher pass; ``to_dict`` is the CLI's JSON output."""

    processed_sources: list[str] = field(default_factory=list)
    skipped_sources: list[str] = field(default_factory=list)
    failed_sources: list[dict[str, str]] = field(default_factory=list)
    deleted_sources: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    imported_uris: list[str] = field(default_factory=list)
    purged_uris: list[str] = field(default_factory=list)
    import_operations: list[str] = field(default_factory=list)
    error_samples: list[str] = field(default_factory=list)
    pending_import: int = 0
    pending_delete: int = 0

    @property
    def changed_sources_count(self) -> int:
        return len(self.processed_sources)

    @property
    def ok(self) -> bool:
        return not (self.failed_sources or self.error_samples or self.pending_import or self.pending_delete)

    @property
    def has_activity(self) -> bool:
        return bool(self.processed_sources or self.deleted_sources or self.failed_sources or self.imported_uris
                    or self.purged_uris or self.error_samples)

    def to_dict(self) -> dict[str, Any]:
        return {**dataclasses.asdict(self), "changed_sources_count": self.changed_sources_count, "ok": self.ok}


def list_sources(ctx: IngestContext) -> dict[str, int]:
    """``{object_name: generation}`` for every source object under the prefix (derived and hidden objects excluded)."""
    prefix = f"{ctx.config.prefix}/" if ctx.config.prefix else ""
    sources: dict[str, int] = {}
    for blob in ctx.bucket.list_blobs(prefix=prefix):
        name = str(blob.name)
        if name.endswith("/") or pathlib.PurePosixPath(name).name.startswith(".") or is_derived_object(name):
            continue
        sources[name] = int(blob.generation)
    return sources


def _process_changed(ctx: IngestContext, state: WatcherState, sources: Mapping[str, int], force: bool,
                     report: ScanReport) -> None:
    for name, generation in sorted(sources.items()):
        if not force and state.generations.get(name) == generation:
            continue
        try:
            result = process_object(ctx, name)
        except Exception as exc:  # pylint: disable=broad-exception-caught  # isolate; generation kept, retried
            LOG.warning("source %s failed: %s", name, exc)
            report.failed_sources.append({"source": name, "error": f"{type(exc).__name__}: {exc}"})
            continue
        stale = [path for path in state.derived_by_source.get(name, []) if path not in result.indexable]
        state.generations[name] = generation
        state.derived_by_source[name] = list(result.indexable)
        state.queue_delete(stale)
        state.queue_import(result.indexable)
        report.warnings.extend(result.warnings)
        (report.processed_sources if result.indexable else report.skipped_sources).append(name)


def _reconcile_deleted(ctx: IngestContext, state: WatcherState, sources: Mapping[str, int],
                       report: ScanReport) -> None:
    for source in sorted(set(state.generations) - set(sources)):
        try:
            ctx.prune(data_folder(source), keep=set())
            ctx.delete_quietly(markdown_path(source))
        except Exception as exc:  # pylint: disable=broad-exception-caught  # retried on the next pass
            report.failed_sources.append({"source": source, "error": f"cleanup failed: {type(exc).__name__}: {exc}"})
            continue
        state.queue_delete(state.derived_by_source.pop(source, [source]))
        state.generations.pop(source, None)
        report.deleted_sources.append(source)


def _drain(paths: Sequence[str], action: Callable[[list[str]], SyncOutcome],
           uri_of: Callable[[str], str]) -> tuple[list[str], SyncOutcome]:
    by_uri = {uri_of(path): path for path in paths}
    outcome = action(list(by_uri))
    return sorted(by_uri[uri] for uri in outcome.failed), outcome


def _sync_datastore(ctx: IngestContext, index: DataStoreIndex, state: WatcherState, report: ScanReport) -> bool:
    changed = False
    if state.pending_delete:
        state.pending_delete, deleted = _drain(state.pending_delete, index.delete_uris, ctx.gcs_uri)
        report.purged_uris, changed = deleted.done, True
        report.error_samples.extend(deleted.errors)
    if state.pending_import:
        state.pending_import, imported = _drain(state.pending_import, index.import_uris, ctx.gcs_uri)
        report.imported_uris, report.import_operations, changed = imported.done, imported.operations, True
        report.error_samples.extend(imported.errors)
    return changed


def scan_and_process_bucket_changes(ctx: IngestContext, index: DataStoreIndex, *,
                                    force_reprocess: bool = False) -> ScanReport:
    """One watcher pass: process changed sources, reconcile deletions, commit state, then sync the Data Store.

    Raises ``WatcherStateConflict`` when another writer changed the state object during the pass, and
    ``WatcherStateError`` when the state object is unreadable.
    """
    store = StateStore(ctx.bucket, state_object_path(ctx.config.prefix))
    state, generation = store.load()
    report = ScanReport()
    sources = list_sources(ctx)
    _process_changed(ctx, state, sources, force_reprocess, report)
    _reconcile_deleted(ctx, state, sources, report)
    touched = report.processed_sources or report.skipped_sources or report.deleted_sources
    if touched or state.pending_import or state.pending_delete:
        generation = store.save(state, generation)  # phase 1: processing results are durable
        if _sync_datastore(ctx, index, state, report):
            store.save(state, generation)  # phase 2: drained queues
    report.pending_import, report.pending_delete = len(state.pending_import), len(state.pending_delete)
    return report


def run_watch_loop(ctx: IngestContext, index: DataStoreIndex, *, poll_interval_sec: float,
                   force_first: bool = False, stop: threading.Event | None = None, max_backoff_sec: float = 600.0,
                   on_report: Callable[[ScanReport], None] | None = None) -> None:
    """Polls until *stop* is set. Transient failures back off exponentially instead of killing the watcher.

    An unreadable state object (``WatcherStateError``) is re-raised, because only an operator can fix it.
    """
    stop = stop or threading.Event()
    failures, force = 0, force_first
    while not stop.is_set():
        delay = poll_interval_sec
        try:
            report = scan_and_process_bucket_changes(ctx, index, force_reprocess=force)
        except WatcherStateConflict as exc:
            LOG.warning("%s", exc)
        except WatcherStateError:
            raise
        except Exception:  # pylint: disable=broad-exception-caught  # a long-running watcher must survive outages
            failures += 1
            delay = min(max_backoff_sec, poll_interval_sec * 2 ** failures)
            LOG.exception("watcher pass failed (%d in a row); retrying in %.0fs", failures, delay)
        else:
            failures, force = 0, False
            if on_report is not None and report.has_activity:
                on_report(report)
        stop.wait(delay)


# ============================================================================================ 5. CLI
def build_context(config: IngesterConfig) -> IngestContext:
    """Real clients: GCS, and Gemini on Gemini Enterprise Agent Platform with bounded retries and a timeout."""
    from google import genai  # pylint: disable=import-outside-toplevel,redefined-outer-name
    from google.cloud import storage  # pylint: disable=import-outside-toplevel,redefined-outer-name

    retry = genai_types.HttpRetryOptions(attempts=config.gemini_attempts, initial_delay=2.0, max_delay=60.0,
                                         http_status_codes=list(RETRYABLE_HTTP_STATUSES))
    http_options = genai_types.HttpOptions(timeout=int(config.gemini_timeout_sec * 1000), retry_options=retry)
    gemini = genai.Client(enterprise=True, project=config.project_id, location=config.gemini_location,
                          http_options=http_options)
    bucket = storage.Client(project=config.project_id).bucket(config.bucket)
    return IngestContext(config=config, bucket=bucket, gemini=gemini)


def build_index(config: IngesterConfig) -> DataStoreIndex:
    return DataStoreIndex(make_document_service_client(config.location), config.project_id, config.location,
                          config.data_store_id, batch_size=config.import_batch_size,
                          timeout_sec=config.import_timeout_sec)


def run_once(config: IngesterConfig, *, force_reprocess: bool = False) -> ScanReport:
    """One pass with real clients (used by ``deploy_and_test_all``)."""
    return scan_and_process_bucket_changes(build_context(config), build_index(config), force_reprocess=force_reprocess)


def build_parser(environ: Mapping[str, str]) -> argparse.ArgumentParser:
    """CLI flags; the defaults come from the environment variables the original sample used."""
    parser = argparse.ArgumentParser(
        prog="python -m pm_agent.prd_rag.rag_ingester",
        description="Watch a GCS prefix for native documents, video/audio and Outlook/RFC 822 emails, derive "
                    "<source>.md and <source>-data/<subresource>, and keep one Gemini Enterprise Data Store in sync.")
    parser.add_argument("--project-id", default=environ.get("GOOGLE_CLOUD_PROJECT", ""))
    parser.add_argument("--bucket", default=environ.get("RAG_BUCKET_NAME", ""), help="gs://<BUCKET>/<OPTIONAL_PREFIX>")
    parser.add_argument("--data-store-id", default=environ.get("GE_DATA_STORE_ID", DEFAULT_DATA_STORE_ID))
    parser.add_argument("--location", default=environ.get("GE_LOCATION", DEFAULT_GE_LOCATION),
                        help="Data Store location (global, us or eu)")
    parser.add_argument("--gemini-location", default=environ.get("GEMINI_LOCATION", DEFAULT_GE_LOCATION),
                        help="Gemini endpoint location (Gemini 3.x needs global)")
    parser.add_argument("--model", default=environ.get("GEMINI_MODEL", DEFAULT_MODEL))
    parser.add_argument("--browser-host", default=environ.get("GCS_BROWSER_HOST", DEFAULT_BROWSER_HOST))
    parser.add_argument("--poll-interval", type=float, default=15.0, help="seconds between passes (watch mode)")
    parser.add_argument("--frame-interval", type=int, default=4, help="seconds between extracted keyframes")
    parser.add_argument("--no-keyframes", action="store_true", help="skip ffmpeg keyframe extraction")
    parser.add_argument("--once", action="store_true", help="run a single pass, print the JSON report and exit")
    parser.add_argument("--force", action="store_true", help="reprocess every source on the first pass")
    parser.add_argument("--log-level", default=environ.get("PM_AGENT_LOG_LEVEL", "INFO"))
    return parser


def config_from_args(args: argparse.Namespace) -> IngesterConfig:
    """Builds and validates the configuration from parsed flags (``ConfigError`` on any problem)."""
    if not args.project_id or not args.bucket:
        raise ConfigError("--project-id (or GOOGLE_CLOUD_PROJECT) and --bucket (or RAG_BUCKET_NAME) are required")
    if args.poll_interval <= 0:
        raise ConfigError("--poll-interval must be positive")
    bucket, prefix = parse_bucket_and_prefix(args.bucket)
    return IngesterConfig(project_id=args.project_id, bucket=bucket, prefix=prefix, data_store_id=args.data_store_id,
                          location=args.location, gemini_location=args.gemini_location, model=args.model,
                          browser_host=args.browser_host, extract_keyframes=not args.no_keyframes,
                          frame_interval_sec=args.frame_interval)


def _print_report(report: ScanReport) -> None:
    print(json.dumps(report.to_dict(), sort_keys=True), flush=True)


def _install_signal_handlers(stop: threading.Event) -> None:
    def _handle(signum: int, frame: object) -> None:
        del frame
        LOG.info("signal %d received: stopping after the current pass", signum)
        stop.set()

    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, _handle)


def main(argv: Sequence[str] | None = None, environ: Mapping[str, str] | None = None) -> int:
    """CLI entry point. Exit codes: 0 ok, 1 failures (see the JSON report), 2 usage or configuration error."""
    env = os.environ if environ is None else environ
    args = build_parser(env).parse_args(argv)
    logging.basicConfig(level=str(args.log_level).upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        refuse_api_keys(env)
        config = config_from_args(args)
    except (ConfigError, ConfigurationError) as exc:
        LOG.error("%s", exc)
        return EXIT_USAGE
    ctx, index = build_context(config), build_index(config)
    if args.once:
        report = scan_and_process_bucket_changes(ctx, index, force_reprocess=args.force)
        print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
        return EXIT_OK if report.ok else EXIT_FAILURES
    stop = threading.Event()
    _install_signal_handlers(stop)
    run_watch_loop(ctx, index, poll_interval_sec=args.poll_interval, force_first=args.force, stop=stop,
                   on_report=_print_report)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
