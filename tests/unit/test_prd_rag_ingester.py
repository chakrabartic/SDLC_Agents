"""``pm_agent.prd_rag.rag_ingester`` (+ ``email_parsing``, ``markdown_text``, ``watcher_state``) with in-memory fakes.

No network, no ffmpeg, no Gemini: GCS, the Gen AI client and Discovery Engine are fakes that record calls, so each
robustness guarantee in the module docstring is exercised directly (isolation, write-then-prune, two-phase state, CAS,
fail-closed model output, bounded recursion, delete-by-id).
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import threading
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from google.api_core.exceptions import NotFound, PreconditionFailed

from pm_agent.prd_rag import email_parsing, markdown_text, rag_ingester
from pm_agent.prd_rag.rag_ingester import (ConfigError, DataStoreIndex, IngestContext, IngesterConfig,
                                           MediaAnalysisError, MediaProcessingError, Scene, StateStore,
                                           WatcherState, WatcherStateConflict, WatcherStateError)

BUCKET = "rag-bucket"
REAL_EXTRACT_FRAMES = rag_ingester.extract_video_frames_jpeg  # captured before the autouse fake replaces it


# ============================================================================================ fakes
class FakeBlob:
    """Mirrors ``storage.Blob``: listed/fetched handles carry the generation seen at that time (a snapshot)."""

    def __init__(self, bucket: FakeBucket, name: str, generation: int | None = None) -> None:
        self.bucket, self.name, self._generation = bucket, name, generation

    @property
    def generation(self) -> int | None:
        return self._generation

    def upload_from_string(self, data: bytes | str, content_type: str | None = None,
                           if_generation_match: int | None = None) -> None:
        current = self.bucket.objects.get(self.name)
        if if_generation_match is not None and (current[2] if current else 0) != if_generation_match:
            raise PreconditionFailed("generation mismatch")
        self.bucket.counter += 1
        payload = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        self.bucket.objects[self.name] = (payload, content_type, self.bucket.counter)
        self.bucket.uploads.append(self.name)
        self._generation = self.bucket.counter

    def download_as_bytes(self, if_generation_match: int | None = None) -> bytes:
        obj = self.bucket.objects.get(self.name)
        if obj is None:
            raise NotFound(self.name)
        if if_generation_match is not None and obj[2] != if_generation_match:
            raise PreconditionFailed("changed")
        return obj[0]

    def download_to_filename(self, path: str) -> None:
        Path(path).write_bytes(self.download_as_bytes())

    def delete(self) -> None:
        if self.name not in self.bucket.objects:
            raise NotFound(self.name)
        del self.bucket.objects[self.name]
        self.bucket.deletes.append(self.name)


class FakeBucket:
    def __init__(self) -> None:
        self.name = BUCKET
        self.objects: dict[str, tuple[bytes, str | None, int]] = {}
        self.counter = 0
        self.uploads: list[str] = []
        self.deletes: list[str] = []

    def blob(self, name: str) -> FakeBlob:
        return FakeBlob(self, name)

    def get_blob(self, name: str) -> FakeBlob | None:
        return FakeBlob(self, name, self.objects[name][2]) if name in self.objects else None

    def list_blobs(self, prefix: str = "") -> list[FakeBlob]:
        return [FakeBlob(self, name, obj[2]) for name, obj in sorted(self.objects.items()) if name.startswith(prefix)]

    def put(self, name: str, data: bytes | str, content_type: str = "application/octet-stream") -> None:
        FakeBlob(self, name).upload_from_string(data, content_type)

    def text(self, name: str) -> str:
        return self.objects[name][0].decode("utf-8")


def scene(start: int, end: int, title: str = "Intro", **extra: Any) -> dict[str, Any]:
    return {"start_sec": start, "end_sec": end, "title": title, "on_screen_text": extra.get("on_screen", ""),
            "spoken_audio": extra.get("spoken", ""), "key_facts": extra.get("facts", [])}


def response(parsed: Any, finish: str = "STOP") -> SimpleNamespace:
    return SimpleNamespace(parsed=parsed, candidates=[SimpleNamespace(finish_reason=SimpleNamespace(name=finish))])


class FakeModels:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail_for: dict[str, Exception] = {}
        self.scenes = [scene(0, 4, "Kick-off", spoken="Refund limit is $500", facts=["Approval code APR-7731"]),
                       scene(4, 9, "Demo")]

    def generate_content(self, *, model: str, contents: list[Any], config: Any) -> SimpleNamespace:
        uri = contents[0].file_data.file_uri
        self.calls.append({"model": model, "uri": uri, "config": config})
        for needle, error in self.fail_for.items():
            if needle in uri:
                raise error
        return response(list(self.scenes))


class FakeGemini:
    def __init__(self) -> None:
        self.models = FakeModels()


class FakeOperation:
    def __init__(self, result: Any = None, error: Exception | None = None, name: str = "operations/import-1") -> None:
        self.operation = SimpleNamespace(name=name)
        self._result, self._error = result, error

    def result(self, timeout: float | None = None) -> Any:
        del timeout
        if self._error is not None:
            raise self._error
        return self._result


class FakeDocumentService:
    def __init__(self) -> None:
        self.imports: list[list[str]] = []
        self.deleted: list[str] = []
        self.fail_imports = 0
        self.error_samples: list[str] = []
        self.missing: set[str] = set()
        self.delete_error: Exception | None = None

    def import_documents(self, request: Any) -> FakeOperation:
        uris = list(request.gcs_source.input_uris)
        self.imports.append(uris)
        assert request.gcs_source.data_schema == "content"
        if self.fail_imports:
            self.fail_imports -= 1
            return FakeOperation(error=RuntimeError("import backend unavailable"))
        samples = [SimpleNamespace(message=message) for message in self.error_samples]
        return FakeOperation(result=SimpleNamespace(error_samples=samples))

    def delete_document(self, name: str) -> None:
        if self.delete_error is not None:
            raise self.delete_error
        if name.rsplit("/", 1)[-1] in self.missing:
            raise NotFound(name)
        self.deleted.append(name)


def make_ctx(bucket: FakeBucket | None = None, gemini: FakeGemini | None = None, **overrides: Any) -> IngestContext:
    config = IngesterConfig(project_id="demo-project", bucket=BUCKET, **overrides)
    return IngestContext(config=config, bucket=bucket or FakeBucket(), gemini=gemini or FakeGemini())  # type: ignore[arg-type]


def make_index(service: FakeDocumentService | None = None, batch_size: int = 1000) -> DataStoreIndex:
    return DataStoreIndex(service or FakeDocumentService(), "demo-project", "global", "store",  # type: ignore[arg-type]
                          batch_size=batch_size)


@pytest.fixture(autouse=True)
def fake_frames(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """``ffmpeg`` stand-in: writes three keyframes (and a non-frame file that must be ignored)."""
    calls: list[str] = []

    def extract(local_video: str, out_dir: str, **kwargs: Any) -> list[Path]:
        calls.append(local_video)
        assert Path(local_video).exists() and kwargs["every_sec"] >= 1
        for number in (1, 2, 3):
            (Path(out_dir) / f"{number}.jpeg").write_bytes(b"\xff\xd8jpeg")
        return [Path(out_dir) / f"{number}.jpeg" for number in (1, 2, 3)]

    monkeypatch.setattr(rag_ingester, "extract_video_frames_jpeg", extract)
    return calls


def make_eml(subject: str = "CFO sign-off", body: str = "Approved.\n# Not a heading", *, html: str | None = None,
             attachments: tuple[tuple[str, bytes, str, str], ...] = (), nested: EmailMessage | None = None) -> bytes:
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"], msg["Cc"] = subject, "cfo@example.com", "pm@example.com", "ux@example.com"
    msg["Date"], msg["Message-ID"] = "Mon, 07 Dec 2026 10:00:00 +0000", "<m1@example.com>"
    if html is not None:
        msg.set_content(html, subtype="html")
    else:
        msg.set_content(body)
    for name, data, maintype, subtype in attachments:
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
    if nested is not None:
        msg.add_attachment(nested)
    return msg.as_bytes()


def nested_email() -> EmailMessage:
    inner = EmailMessage()
    inner["Subject"], inner["From"] = "Original request", "pm@example.com"
    inner.set_content("Please approve the refund limit.")
    return inner


# ============================================================================================ config & paths
def test_config_validates_every_field() -> None:
    with pytest.raises(ConfigError) as caught:
        IngesterConfig(project_id="X", bucket="Bad_Bucket!", data_store_id="UPPER", location="Global", model="",
                       frame_interval_sec=0, max_frames=0, max_recursion_depth=11, max_attachment_bytes=0,
                       import_batch_size=0, gemini_timeout_sec=0, gemini_attempts=0, browser_host="bad host",
                       prefix="a\x00b")
    message = str(caught.value)
    for fragment in ("project id", "bucket name", "data store id", "Data Store location", "model", "browser host",
                     "NUL", "frame_interval_sec", "max_frames", "max_recursion_depth", "max_attachment_bytes",
                     "import_batch_size", "timeouts", "gemini_attempts"):
        assert fragment in message
    assert IngesterConfig(project_id="123456789012", bucket=BUCKET, prefix="/inbox/").prefix == "inbox"


@pytest.mark.parametrize(("arg", "expected"), [
    ("gs://rag-bucket", (BUCKET, "")), ("gs://rag-bucket/a/b/", (BUCKET, "a/b")), (" rag-bucket/x ", (BUCKET, "x")),
])
def test_parse_bucket_and_prefix(arg: str, expected: tuple[str, str]) -> None:
    assert rag_ingester.parse_bucket_and_prefix(arg) == expected


@pytest.mark.parametrize(("name", "derived"), [
    ("media/demo.mp4.md", True), ("media/demo.MP4-data/1.jpeg", True), ("mail/a.msg-data/x.pdf", True),
    ("docs/readme.md", False), ("media/demo.mp4", False), ("docs/notes.mp4x.md", False),
])
def test_is_derived_object(name: str, derived: bool) -> None:
    assert rag_ingester.is_derived_object(name) is derived


def test_document_id_matches_the_content_schema_contract() -> None:
    uri = "gs://rag-bucket/docs/spec.pdf"
    assert rag_ingester.document_id_for_uri(uri) == hashlib.sha256(uri.encode()).hexdigest()[:32]


def test_urls_are_percent_encoded_per_segment() -> None:
    ctx = make_ctx()
    assert ctx.browser_url("a b/c#d.pdf") == "https://storage.cloud.google.com/rag-bucket/a%20b/c%23d.pdf"
    assert ctx.console_url("x/y.pdf").endswith("/rag-bucket/x/y.pdf?project=demo-project")
    assert ctx.console_folder_url("/x/y-data/").endswith("/browser/rag-bucket/x/y-data?project=demo-project")


# ============================================================================================ Markdown safety
def test_markdown_helpers_neutralise_untrusted_text() -> None:
    assert markdown_text.md_inline("# [click](javascript:x) *b* <i>|") == \
        "\\# \\[click\\](javascript:x) \\*b\\* \\<i\\>\\|"
    assert markdown_text.md_inline("multi\nline\ttext") == "multi line text"
    assert markdown_text.md_code("gs://b/a`b") == "``gs://b/a`b``"
    assert markdown_text.md_code("`edge`") == "`` `edge` ``"
    assert markdown_text.md_code("") == ""
    block = markdown_text.md_block("# Approved\n  ```code\n<script>\nTitle\n-----\nplain - text")
    assert block.splitlines() == ["\\# Approved", "  \\```code", "\\<script>", "Title", "\\-----", "plain - text"]
    assert markdown_text.md_link("a]b", "https://x/y") == "[a\\]b](https://x/y)"
    assert markdown_text.md_table_cell("`a|b`") == "`a\\|b`"


def test_html_to_plain_text_skips_scripts_and_keeps_breaks() -> None:
    text = email_parsing.html_to_plain_text("<head><style>p{}</style></head><p>Hello&nbsp;<b>world</b></p>"
                                            "<script>alert(1)</script><div>Line&amp;2</div>")
    assert text == "Hello\xa0world\nLine&2"


@pytest.mark.parametrize(("raw", "expected"), [
    ("../../etc/passwd", "passwd"), ("..\\..\\evil.exe", "evil.exe"), ("", "attachment.bin"),
    ("ré sumé (1).pdf", "r__sum___1_.pdf"), ("...", "attachment.bin"),
])
def test_attachment_names_cannot_escape_the_data_folder(raw: str, expected: str) -> None:
    assert email_parsing.sanitize_attachment_name(raw, set()) == expected


def test_attachment_names_are_unique_and_bounded() -> None:
    used: set[str] = set()
    assert [email_parsing.sanitize_attachment_name("a.pdf", used) for _ in range(3)] == ["a.pdf", "a_2.pdf", "a_3.pdf"]
    long_name = email_parsing.sanitize_attachment_name("x" * 400 + ".docx", set())
    assert len(long_name) == email_parsing.MAX_ATTACHMENT_NAME_CHARS and long_name.endswith(".docx")


# ============================================================================================ email parsing
def test_parse_eml_reads_headers_body_and_attachments() -> None:
    raw = make_eml(attachments=(("terms.pdf", b"%PDF-1.7", "application", "pdf"),), nested=nested_email())
    parsed = email_parsing.parse_eml_bytes(raw)
    assert (parsed.subject, parsed.sender, parsed.cc, parsed.message_id) == (
        "CFO sign-off", "cfo@example.com", "ux@example.com", "<m1@example.com>")
    assert parsed.body.startswith("Approved.")
    assert [(a.filename, a.mime_type) for a in parsed.attachments] == [
        ("terms.pdf", "application/pdf"), ("Original request.eml", "message/rfc822")]
    assert b"Please approve" in parsed.attachments[1].data


def test_parse_eml_html_only_body_and_unknown_charset() -> None:
    assert email_parsing.parse_eml_bytes(make_eml(html="<p>Hi <b>team</b></p>")).body == "Hi team"
    raw = (b"Subject: odd\r\nContent-Type: text/plain; charset=\"x-unknown-charset\"\r\n"
           b"Content-Transfer-Encoding: 8bit\r\n\r\nCaf\xe9 limit $500\r\n")
    assert "limit $500" in email_parsing.parse_eml_bytes(raw).body


def test_parse_email_bytes_wraps_parser_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    def explode(raw: bytes) -> None:
        raise ValueError(f"bad {len(raw)}")

    monkeypatch.setattr(email_parsing, "parse_eml_bytes", explode)
    with pytest.raises(rag_ingester.EmailParseError, match="cannot parse .eml email: ValueError"):
        email_parsing.parse_email_bytes(b"x", ".eml")


class FakeMsg:
    def __init__(self, **attrs: Any) -> None:
        self.__dict__.update(attrs)

    def __enter__(self) -> FakeMsg:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False

    def exportBytes(self) -> bytes:  # pylint: disable=invalid-name  # extract_msg API name
        return b"embedded-msg"


def test_parse_msg_uses_extract_msg(monkeypatch: pytest.MonkeyPatch) -> None:
    attachments = [SimpleNamespace(longFilename="budget.xlsx", shortFilename=None, data=b"xlsx", mimetype=None),
                   SimpleNamespace(longFilename=None, shortFilename="FWD", data=FakeMsg()),
                   SimpleNamespace(longFilename="web-link", data=None)]
    message = FakeMsg(subject="Sign-off", sender="cfo@example.com", to="pm@example.com", cc=None, date="2026-12-07",
                      messageId="<x>", body="", htmlBody=b"<p>Approved</p>", attachments=attachments)
    monkeypatch.setitem(sys.modules, "extract_msg", SimpleNamespace(MSGFile=FakeMsg, openMsg=lambda raw: message))
    parsed = email_parsing.parse_email_bytes(b"ole2", ".msg")
    assert (parsed.subject, parsed.cc, parsed.body) == ("Sign-off", "", "Approved")
    import mimetypes
    assert [(a.filename, a.mime_type) for a in parsed.attachments] == [
        ("budget.xlsx", mimetypes.guess_type("budget.xlsx")[0] or "application/octet-stream"),
        ("FWD.msg", "application/vnd.ms-outlook")]


def test_msg_without_extract_msg_fails_with_install_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "extract_msg", None)
    with pytest.raises(rag_ingester.EmailParseError, match=r"slb-pm-agent\[prd-rag\]"):
        email_parsing.parse_email_bytes(b"ole2", ".msg")


# ============================================================================================ media
def test_validated_scenes_fail_closed() -> None:
    with pytest.raises(MediaAnalysisError, match="MAX_TOKENS"):
        rag_ingester.validated_scenes(response([scene(0, 1)], finish="MAX_TOKENS"), "v.mp4")
    with pytest.raises(MediaAnalysisError, match="malformed"):
        rag_ingester.validated_scenes(response(None), "v.mp4")
    with pytest.raises(MediaAnalysisError, match="malformed"):
        rag_ingester.validated_scenes(response([scene(5, 1)]), "v.mp4")
    with pytest.raises(MediaAnalysisError, match="empty"):
        rag_ingester.validated_scenes(response([]), "v.mp4")
    ordered = rag_ingester.validated_scenes(SimpleNamespace(parsed=[scene(9, 12), scene(0, 9)]), "v.mp4")
    assert [s.start_sec for s in ordered] == [0, 9]


def test_analyze_media_streams_from_gcs_with_structured_output() -> None:
    ctx = make_ctx()
    scenes = rag_ingester.analyze_media(ctx, "media/demo.mp4", "video/mp4")
    call = ctx.gemini.models.calls[0]  # type: ignore[attr-defined]
    assert call["uri"] == "gs://rag-bucket/media/demo.mp4" and call["config"].response_schema == list[Scene]
    assert call["config"].media_resolution.name == "MEDIA_RESOLUTION_LOW" and len(scenes) == 2


def test_extract_frames_handles_missing_failing_and_slow_ffmpeg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real_extract = REAL_EXTRACT_FRAMES
    monkeypatch.setattr(rag_ingester.shutil, "which", lambda name: None)
    with pytest.raises(MediaProcessingError, match="--no-keyframes"):
        real_extract("v.mp4", str(tmp_path))
    monkeypatch.setattr(rag_ingester.shutil, "which", lambda name: "/usr/bin/ffmpeg")

    def failing(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(returncode=1, stderr="Invalid data found when processing input")

    with pytest.raises(MediaProcessingError, match="status 1: Invalid data"):
        real_extract("v.mp4", str(tmp_path), runner=failing)

    def slow(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    with pytest.raises(MediaProcessingError, match="timed out"):
        real_extract("v.mp4", str(tmp_path), runner=slow, timeout_sec=5)

    def working(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        assert cmd[0] == "/usr/bin/ffmpeg" and "-nostdin" in cmd and kwargs["timeout"] == 1800.0
        for name in ("10.jpeg", "2.jpeg", "1.jpeg", "cover.jpeg"):
            (tmp_path / name).write_bytes(b"j")
        return SimpleNamespace(returncode=0, stderr="")

    assert [p.name for p in real_extract("v.mp4", str(tmp_path), runner=working)] == ["1.jpeg", "2.jpeg", "10.jpeg"]


def test_video_writes_markdown_and_frames_then_prunes_stale_objects() -> None:
    bucket = FakeBucket()
    bucket.put("media/demo.mp4", b"video", "video/mp4")
    bucket.put("media/demo.mp4-data/9.jpeg", b"stale", "image/jpeg")
    result = rag_ingester.process_object(make_ctx(bucket), "media/demo.mp4")
    assert result.indexable == ["media/demo.mp4.md", *(f"media/demo.mp4-data/{n}.jpeg" for n in (1, 2, 3))]
    assert "media/demo.mp4-data/9.jpeg" in bucket.deletes
    markdown = bucket.text("media/demo.mp4.md")
    assert "| Frame 2 (`2.jpeg`) | `4s` |" in markdown and "### Scene 1 [00s - 04s]: Kick-off" in markdown
    assert "Refund limit is $500" in markdown and "  - Approval code APR-7731" in markdown
    assert bucket.uploads.index("media/demo.mp4.md") > bucket.uploads.index("media/demo.mp4-data/3.jpeg")


def test_failed_analysis_leaves_previous_outputs_untouched(fake_frames: list[str]) -> None:
    bucket = FakeBucket()
    bucket.put("media/demo.mp4", b"video")
    bucket.put("media/demo.mp4.md", "old markdown")
    bucket.put("media/demo.mp4-data/1.jpeg", b"old frame")
    gemini = FakeGemini()
    gemini.models.fail_for["demo.mp4"] = RuntimeError("503 UNAVAILABLE")
    with pytest.raises(RuntimeError):
        rag_ingester.process_object(make_ctx(bucket, gemini), "media/demo.mp4")
    assert bucket.text("media/demo.mp4.md") == "old markdown" and "media/demo.mp4-data/1.jpeg" in bucket.objects
    assert not fake_frames and not bucket.deletes


def test_audio_and_disabled_keyframes_produce_markdown_only(fake_frames: list[str]) -> None:
    bucket = FakeBucket()
    bucket.put("calls/standup.mp3", b"audio")
    bucket.put("media/demo.mov", b"video")
    assert rag_ingester.process_object(make_ctx(bucket), "calls/standup.mp3").indexable == ["calls/standup.mp3.md"]
    ctx = make_ctx(bucket, extract_keyframes=False)
    assert rag_ingester.process_object(ctx, "media/demo.mov").indexable == ["media/demo.mov.md"]
    assert not fake_frames
    assert rag_ingester.process_object(ctx, "misc/archive.zip").indexable == []


# ============================================================================================ email processing
def test_email_recurses_into_attachments_with_bounded_size_and_depth() -> None:
    bucket = FakeBucket()
    attachments = (("terms.pdf", b"%PDF", "application", "pdf"), ("walkthrough.mp4", b"vid", "video", "mp4"),
                   ("huge.bin", b"x" * 10_000, "application", "octet-stream"))
    bucket.put("mail/approval.eml", make_eml(subject="# [Sign-off](javascript:x)", attachments=attachments,
                                             nested=nested_email()))
    bucket.put("mail/approval.eml-data/obsolete.txt", b"stale")
    result = rag_ingester.process_object(make_ctx(bucket, max_attachment_bytes=5_000), "mail/approval.eml")
    data = "mail/approval.eml-data"
    assert result.indexable == ["mail/approval.eml.md", f"{data}/terms.pdf", f"{data}/walkthrough.mp4.md",
                                *(f"{data}/walkthrough.mp4-data/{n}.jpeg" for n in (1, 2, 3)),
                                f"{data}/Original_request.eml.md"]
    assert any("huge.bin: skipped" in warning for warning in result.warnings)
    assert f"{data}/huge.bin" not in bucket.objects and f"{data}/obsolete.txt" in bucket.deletes
    markdown = bucket.text("mail/approval.eml.md")
    assert "# Email Message (`.eml`): [\\# \\[Sign-off\\](javascript:x)]" in markdown
    assert "\n\\# Not a heading" in markdown and "**Status**: " in markdown


def test_attachment_failure_is_a_warning_and_depth_limit_stops_recursion() -> None:
    bucket = FakeBucket()
    bucket.put("mail/a.eml", make_eml(attachments=(("clip.mp4", b"v", "video", "mp4"),
                                                  ("terms.pdf", b"%PDF", "application", "pdf"))))
    gemini = FakeGemini()
    gemini.models.fail_for["clip.mp4"] = RuntimeError("model overloaded")
    result = rag_ingester.process_object(make_ctx(bucket, gemini), "mail/a.eml")
    assert result.indexable == ["mail/a.eml.md", "mail/a.eml-data/terms.pdf"]
    assert result.warnings == ["mail/a.eml-data/clip.mp4: RuntimeError: model overloaded"]
    assert "**Processing Warning**" in bucket.text("mail/a.eml.md")
    shallow = rag_ingester.process_object(make_ctx(bucket, max_recursion_depth=0), "mail/a.eml")
    assert shallow.indexable == ["mail/a.eml.md", "mail/a.eml-data/terms.pdf"]


# ============================================================================================ Data Store index
def test_import_in_batches_surfaces_samples_and_keeps_failed_batches() -> None:
    service = FakeDocumentService()
    service.error_samples = ["gs://rag-bucket/b: unsupported"]
    service.fail_imports = 1
    outcome = make_index(service, batch_size=2).import_uris([f"gs://rag-bucket/{c}" for c in "edcba"])
    assert service.imports == [["gs://rag-bucket/a", "gs://rag-bucket/b"], ["gs://rag-bucket/c", "gs://rag-bucket/d"],
                               ["gs://rag-bucket/e"]]
    assert outcome.failed == ["gs://rag-bucket/a", "gs://rag-bucket/b"]
    assert outcome.done == ["gs://rag-bucket/c", "gs://rag-bucket/d", "gs://rag-bucket/e"]
    assert outcome.operations == ["operations/import-1"] * 2
    assert outcome.errors[0].startswith("RuntimeError") and outcome.errors.count("gs://rag-bucket/b: unsupported") == 2


def test_delete_by_document_id_tolerates_missing_documents() -> None:
    service = FakeDocumentService()
    gone = rag_ingester.document_id_for_uri("gs://rag-bucket/gone.md")
    service.missing.add(gone)
    index = make_index(service)
    outcome = index.delete_uris(["gs://rag-bucket/x.md", "gs://rag-bucket/gone.md"])
    assert outcome.done == ["gs://rag-bucket/gone.md", "gs://rag-bucket/x.md"] and not outcome.failed
    assert service.deleted == [f"{index.parent}/documents/{rag_ingester.document_id_for_uri('gs://rag-bucket/x.md')}"]
    service.delete_error = RuntimeError("permission denied")
    assert make_index(service).delete_uris(["gs://rag-bucket/y.md"]).failed == ["gs://rag-bucket/y.md"]


# ============================================================================================ state
def test_state_round_trip_and_legacy_formats() -> None:
    state = WatcherState(generations={"a.pdf": 3}, derived_by_source={"a.pdf": ["a.pdf"]})
    state.queue_import(["x.md", "y.md"])
    state.queue_delete(["y.md", "z.md"])
    state.queue_import(["z.md"])
    assert (state.pending_import, state.pending_delete) == (["x.md", "z.md"], ["y.md"])
    assert WatcherState.from_json(json.loads(json.dumps(state.to_json()))) == state
    legacy = WatcherState.from_json({"a.pdf": "7", "_meta": "ignored"})
    assert legacy.generations == {"a.pdf": 7} and legacy.derived_by_source == {}
    v1 = WatcherState.from_json({"generations": {"b.eml": 1}, "derived_by_source": {"b.eml": ["b.eml.md"]}})
    assert v1.derived_by_source == {"b.eml": ["b.eml.md"]} and v1.pending_import == []


@pytest.mark.parametrize("raw", [[], {"generations": []}, {"generations": {"a": "x"}},
                                 {"generations": {}, "derived_by_source": {"a": "a.md"}},
                                 {"generations": {}, "pending_import": [1]}])
def test_malformed_state_fails_closed(raw: object) -> None:
    with pytest.raises(WatcherStateError):
        WatcherState.from_json(raw)


def test_state_store_compare_and_swap() -> None:
    bucket = FakeBucket()
    store = StateStore(bucket, "inbox/.watcher_state.json")  # type: ignore[arg-type]
    assert store.load() == (WatcherState(), 0)
    generation = store.save(WatcherState(generations={"a": 1}), 0)
    assert store.load() == (WatcherState(generations={"a": 1}), generation)
    with pytest.raises(WatcherStateConflict):
        store.save(WatcherState(), 0)
    bucket.put("inbox/.watcher_state.json", "{not json")
    with pytest.raises(WatcherStateError, match="not valid JSON"):
        store.load()


def test_state_store_detects_a_change_during_read() -> None:
    class RacingBucket(FakeBucket):
        def get_blob(self, name: str) -> FakeBlob | None:
            blob = super().get_blob(name)
            self.put(name, "{}")  # another watcher writes between metadata read and download
            return blob

    bucket = RacingBucket()
    FakeBucket.put(bucket, ".watcher_state.json", "{}")
    with pytest.raises(WatcherStateConflict, match="changed while being read"):
        StateStore(bucket, ".watcher_state.json").load()  # type: ignore[arg-type]


# ============================================================================================ watcher pass
def seeded_bucket() -> FakeBucket:
    bucket = FakeBucket()
    bucket.put("inbox/docs/spec.pdf", b"%PDF")
    bucket.put("inbox/media/demo.mp4", b"video")
    bucket.put("inbox/mail/approval.eml", make_eml(attachments=(("terms.pdf", b"%PDF", "application", "pdf"),)))
    bucket.put("inbox/misc/archive.zip", b"zip")
    bucket.put("inbox/.hidden", b"x")
    bucket.put("inbox/folder/", b"")
    bucket.put("outside/ignored.pdf", b"%PDF")
    return bucket


def test_watcher_processes_imports_and_then_idles() -> None:
    bucket, service = seeded_bucket(), FakeDocumentService()
    ctx, index = make_ctx(bucket, prefix="inbox"), make_index(service)
    report = rag_ingester.scan_and_process_bucket_changes(ctx, index)
    assert report.processed_sources == ["inbox/docs/spec.pdf", "inbox/mail/approval.eml", "inbox/media/demo.mp4"]
    assert report.skipped_sources == ["inbox/misc/archive.zip"] and report.ok and report.changed_sources_count == 3
    assert "gs://rag-bucket/inbox/mail/approval.eml-data/terms.pdf" in report.imported_uris
    assert len(report.imported_uris) == 7 and report.import_operations == ["operations/import-1"]
    state = json.loads(bucket.text("inbox/.watcher_state.json"))
    assert state["version"] == 2 and state["pending_import"] == [] and "inbox/misc/archive.zip" in state["generations"]
    uploads, calls = len(bucket.uploads), len(ctx.gemini.models.calls)  # type: ignore[attr-defined]
    idle = rag_ingester.scan_and_process_bucket_changes(ctx, index)
    assert not idle.has_activity and idle.ok and len(bucket.uploads) == uploads
    assert len(ctx.gemini.models.calls) == calls and len(service.imports) == 1  # type: ignore[attr-defined]


def test_changed_and_deleted_sources_are_reconciled() -> None:
    bucket, service = seeded_bucket(), FakeDocumentService()
    ctx, index = make_ctx(bucket, prefix="inbox"), make_index(service)
    rag_ingester.scan_and_process_bucket_changes(ctx, index)
    bucket.put("inbox/mail/approval.eml", make_eml(subject="v2"))  # the attachment is gone in the new version
    del bucket.objects["inbox/media/demo.mp4"]
    report = rag_ingester.scan_and_process_bucket_changes(ctx, index)
    assert report.processed_sources == ["inbox/mail/approval.eml"] and report.deleted_sources == ["inbox/media/demo.mp4"]
    assert "gs://rag-bucket/inbox/mail/approval.eml-data/terms.pdf" in report.purged_uris
    assert "gs://rag-bucket/inbox/media/demo.mp4.md" in report.purged_uris
    assert not any(name.startswith("inbox/media/demo.mp4") for name in bucket.objects)
    assert "inbox/mail/approval.eml-data/terms.pdf" not in bucket.objects
    assert report.ok and report.pending_delete == 0


def test_failed_source_is_isolated_and_retried_next_pass() -> None:
    bucket, gemini = seeded_bucket(), FakeGemini()
    gemini.models.fail_for["demo.mp4"] = RuntimeError("quota exhausted")
    ctx, index = make_ctx(bucket, gemini, prefix="inbox"), make_index()
    report = rag_ingester.scan_and_process_bucket_changes(ctx, index)
    assert report.failed_sources == [{"source": "inbox/media/demo.mp4", "error": "RuntimeError: quota exhausted"}]
    assert "inbox/docs/spec.pdf" in report.processed_sources and not report.ok
    assert "inbox/media/demo.mp4" not in json.loads(bucket.text("inbox/.watcher_state.json"))["generations"]
    gemini.models.fail_for.clear()
    assert rag_ingester.scan_and_process_bucket_changes(ctx, index).processed_sources == ["inbox/media/demo.mp4"]


def test_failed_import_is_retried_without_reprocessing() -> None:
    bucket, service = seeded_bucket(), FakeDocumentService()
    service.fail_imports = 1
    ctx, index = make_ctx(bucket, prefix="inbox"), make_index(service)
    first = rag_ingester.scan_and_process_bucket_changes(ctx, index)
    assert not first.ok and first.pending_import == 7 and first.imported_uris == []
    calls = len(ctx.gemini.models.calls)  # type: ignore[attr-defined]
    second = rag_ingester.scan_and_process_bucket_changes(ctx, index)
    assert second.processed_sources == [] and len(second.imported_uris) == 7 and second.ok
    assert len(ctx.gemini.models.calls) == calls  # type: ignore[attr-defined]


def test_force_reprocesses_and_cleanup_failures_are_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    bucket = seeded_bucket()
    ctx, index = make_ctx(bucket, prefix="inbox"), make_index()
    rag_ingester.scan_and_process_bucket_changes(ctx, index)
    assert len(rag_ingester.scan_and_process_bucket_changes(ctx, index, force_reprocess=True).processed_sources) == 3
    del bucket.objects["inbox/docs/spec.pdf"]

    def broken_prune(folder: str, keep: set[str]) -> list[str]:
        raise RuntimeError(f"cannot list {folder} ({len(keep)})")

    monkeypatch.setattr(ctx, "prune", broken_prune)
    report = rag_ingester.scan_and_process_bucket_changes(ctx, index)
    assert report.failed_sources[0]["source"] == "inbox/docs/spec.pdf" and report.deleted_sources == []


# ============================================================================================ loop & CLI
class StopAfter:
    """``threading.Event`` stand-in that stops the loop after *passes* waits and records the delays."""

    def __init__(self, passes: int) -> None:
        self.passes, self.delays = passes, []

    def is_set(self) -> bool:
        return len(self.delays) >= self.passes

    def wait(self, delay: float) -> bool:
        self.delays.append(delay)
        return True


def test_watch_loop_backs_off_and_survives_conflicts(monkeypatch: pytest.MonkeyPatch) -> None:
    outcomes: list[Any] = [RuntimeError("503"), RuntimeError("503"), WatcherStateConflict("raced"),
                           rag_ingester.ScanReport(processed_sources=["a.pdf"])]
    forced: list[bool] = []

    def fake_scan(ctx: Any, index: Any, *, force_reprocess: bool) -> Any:
        forced.append(force_reprocess)
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(rag_ingester, "scan_and_process_bucket_changes", fake_scan)
    reports: list[Any] = []
    stop = StopAfter(4)
    rag_ingester.run_watch_loop(None, None, poll_interval_sec=10, force_first=True, stop=stop,  # type: ignore[arg-type]
                                max_backoff_sec=30, on_report=reports.append)
    assert stop.delays == [20, 30, 10, 10] and forced == [True, True, True, True] and len(reports) == 1


def test_watch_loop_reraises_unreadable_state(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_scan(*args: Any, **kwargs: Any) -> None:
        raise WatcherStateError("corrupt")

    monkeypatch.setattr(rag_ingester, "scan_and_process_bucket_changes", fake_scan)
    with pytest.raises(WatcherStateError):
        rag_ingester.run_watch_loop(None, None, poll_interval_sec=1, stop=threading.Event())  # type: ignore[arg-type]


def test_cli_usage_errors(capsys: pytest.CaptureFixture[str]) -> None:
    assert rag_ingester.main([], environ={}) == rag_ingester.EXIT_USAGE
    assert rag_ingester.main(["--project-id", "demo-project", "--bucket", "Bad!"], environ={}) == 2
    assert rag_ingester.main(["--project-id", "demo-project", "--bucket", BUCKET, "--poll-interval", "0"],
                             environ={}) == 2
    key_env = {"GOOGLE_CLOUD_PROJECT": "demo-project", "RAG_BUCKET_NAME": BUCKET, "GEMINI_API_KEY": "k"}
    assert rag_ingester.main([], environ=key_env) == 2
    assert capsys.readouterr().out == ""


def test_cli_once_prints_the_report_and_sets_the_exit_code(monkeypatch: pytest.MonkeyPatch,
                                                           capsys: pytest.CaptureFixture[str]) -> None:
    bucket, gemini = seeded_bucket(), FakeGemini()
    seen: list[IngesterConfig] = []

    def fake_context(config: IngesterConfig) -> IngestContext:
        seen.append(config)
        return IngestContext(config=config, bucket=bucket, gemini=gemini)  # type: ignore[arg-type]

    monkeypatch.setattr(rag_ingester, "build_context", fake_context)
    monkeypatch.setattr(rag_ingester, "build_index", lambda config: make_index())
    env = {"GOOGLE_CLOUD_PROJECT": "demo-project", "RAG_BUCKET_NAME": f"gs://{BUCKET}/inbox"}
    assert rag_ingester.main(["--once", "--no-keyframes", "--frame-interval", "6"], environ=env) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert (seen[0].prefix, seen[0].extract_keyframes, seen[0].frame_interval_sec) == ("inbox", False, 6)
    bucket.put("inbox/new.mp4", b"v")
    gemini.models.fail_for["new.mp4"] = RuntimeError("blocked")
    assert rag_ingester.main(["--once"], environ=env) == rag_ingester.EXIT_FAILURES


def test_cli_watch_mode_wires_the_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: dict[str, Any] = {}
    monkeypatch.setattr(rag_ingester, "build_context", lambda config: "ctx")
    monkeypatch.setattr(rag_ingester, "build_index", lambda config: "index")
    monkeypatch.setattr(rag_ingester, "_install_signal_handlers", lambda stop: calls.setdefault("installed", stop))
    monkeypatch.setattr(rag_ingester, "run_watch_loop", lambda ctx, index, **kw: calls.update(kw, ctx=ctx))
    argv = ["--project-id", "demo-project", "--bucket", BUCKET, "--poll-interval", "30", "--force"]
    assert rag_ingester.main(argv, environ={}) == 0
    assert (calls["ctx"], calls["poll_interval_sec"], calls["force_first"]) == ("ctx", 30.0, True)
    assert calls["installed"] is calls["stop"] and calls["on_report"] is rag_ingester._print_report


def test_signal_handler_stops_after_the_current_pass(monkeypatch: pytest.MonkeyPatch,
                                                     capsys: pytest.CaptureFixture[str]) -> None:
    handlers: dict[int, Any] = {}
    monkeypatch.setattr(rag_ingester.signal, "signal", lambda signum, handler: handlers.__setitem__(signum, handler))
    stop = threading.Event()
    rag_ingester._install_signal_handlers(stop)
    handlers[rag_ingester.signal.SIGTERM](rag_ingester.signal.SIGTERM, None)
    assert stop.is_set() and set(handlers) == {rag_ingester.signal.SIGTERM, rag_ingester.signal.SIGINT}
    rag_ingester._print_report(rag_ingester.ScanReport(processed_sources=["a"]))
    assert json.loads(capsys.readouterr().out)["changed_sources_count"] == 1


def test_builders_use_enterprise_endpoints_with_bounded_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    from google import genai
    from google.cloud import discoveryengine_v1, storage

    recorded: dict[str, Any] = {}
    monkeypatch.setattr(genai, "Client", lambda **kwargs: recorded.setdefault("genai", kwargs))
    monkeypatch.setattr(storage, "Client", lambda **kwargs: SimpleNamespace(
        bucket=lambda name: recorded.setdefault("bucket", (kwargs, name))))
    monkeypatch.setattr(discoveryengine_v1, "DocumentServiceClient",
                        lambda **kwargs: recorded.setdefault("de", []).append(kwargs) or "client")
    config = IngesterConfig(project_id="demo-project", bucket=BUCKET, location="us", gemini_attempts=3)
    ctx = rag_ingester.build_context(config)
    options = recorded["genai"]["http_options"]
    assert recorded["genai"]["enterprise"] is True and recorded["genai"]["location"] == "global"
    assert options.timeout == 900_000 and options.retry_options.attempts == 3 and 429 in options.retry_options.http_status_codes
    assert recorded["bucket"] == ({"project": "demo-project"}, BUCKET) and ctx.config is config
    assert rag_ingester.build_index(config).parent.startswith("projects/demo-project/locations/us/")
    rag_ingester.make_document_service_client("global")
    assert recorded["de"][0]["client_options"].api_endpoint == "us-discoveryengine.googleapis.com"
    assert recorded["de"][1] == {}


def test_run_once_uses_the_real_builders(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rag_ingester, "build_context", lambda config: "ctx")
    monkeypatch.setattr(rag_ingester, "build_index", lambda config: "index")
    monkeypatch.setattr(rag_ingester, "scan_and_process_bucket_changes",
                        lambda ctx, index, force_reprocess: (ctx, index, force_reprocess))
    config = IngesterConfig(project_id="demo-project", bucket=BUCKET)
    assert rag_ingester.run_once(config, force_reprocess=True) == ("ctx", "index", True)  # type: ignore[comparison-overlap]
