"""Exception hierarchy shared by the ``pm_agent.prd_rag`` ingestion modules."""


class IngestError(RuntimeError):
    """Base class for ingestion failures."""


class ConfigError(IngestError, ValueError):
    """Invalid configuration (reported as a usage error by the CLIs)."""


class MediaAnalysisError(IngestError):
    """Gemini returned no usable scene breakdown (truncated, blocked, empty or malformed)."""


class MediaProcessingError(IngestError):
    """Local media processing (``ffmpeg``) failed."""


class EmailParseError(IngestError):
    """An email container could not be parsed."""


class WatcherStateError(IngestError):
    """``.watcher_state.json`` is unreadable: repair it, or delete it to force a full re-index."""


class WatcherStateConflict(IngestError):
    """Another writer changed the state object during this pass; the next pass reconciles."""
