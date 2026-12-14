"""Persisted watcher state (``.watcher_state.json``) with optimistic concurrency.

Reads are pinned to the generation that was listed, and writes use ``if_generation_match``. A concurrent writer
therefore turns into a ``WatcherStateConflict`` (the pass stops and the next one reconciles) instead of a lost update.
An unreadable document is a ``WatcherStateError``: the watcher fails closed rather than silently re-indexing the whole
bucket, which would mean paying for Gemini again on every recording.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from google.api_core.exceptions import PreconditionFailed

from pm_agent.prd_rag.errors import WatcherStateConflict, WatcherStateError

if TYPE_CHECKING:  # pragma: no cover
    from google.cloud import storage

STATE_OBJECT = ".watcher_state.json"
STATE_VERSION = 2


def state_object_path(prefix: str) -> str:
    clean = prefix.strip("/")
    return f"{clean}/{STATE_OBJECT}" if clean else STATE_OBJECT


def _str_list(value: object, what: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise WatcherStateError(f"malformed watcher state: {what} must be a list of strings")
    return list(value)


@dataclass
class WatcherState:
    """Watcher state, schema version 2 (version-1 files are migrated when read).

    ``pending_import`` and ``pending_delete`` hold object paths (not URIs) whose Data Store change has not been
    accepted yet. They are kept disjoint: the latest intent for a path wins.
    """

    generations: dict[str, int] = field(default_factory=dict)
    derived_by_source: dict[str, list[str]] = field(default_factory=dict)
    pending_import: list[str] = field(default_factory=list)
    pending_delete: list[str] = field(default_factory=list)

    @classmethod
    def from_json(cls, raw: object) -> WatcherState:
        """Validates a decoded state document: v2, v1 with ``generations``, or the legacy flat ``{path: gen}`` map."""
        if not isinstance(raw, dict):
            raise WatcherStateError("malformed watcher state: expected a JSON object")
        flat = "generations" not in raw
        generations = {k: v for k, v in raw.items() if not str(k).startswith("_")} if flat else raw["generations"]
        derived = {} if flat else raw.get("derived_by_source", {})
        if not isinstance(generations, dict) or not isinstance(derived, dict):
            raise WatcherStateError("malformed watcher state: generations/derived_by_source must be objects")
        try:
            parsed_generations = {str(path): int(gen) for path, gen in generations.items()}
        except (TypeError, ValueError) as exc:
            raise WatcherStateError(f"malformed watcher state: {exc}") from exc
        return cls(generations=parsed_generations,
                   derived_by_source={str(k): _str_list(v, f"derived_by_source[{k!r}]") for k, v in derived.items()},
                   pending_import=_str_list(raw.get("pending_import", []), "pending_import"),
                   pending_delete=_str_list(raw.get("pending_delete", []), "pending_delete"))

    def to_json(self) -> dict[str, Any]:
        return {"version": STATE_VERSION, "generations": dict(sorted(self.generations.items())),
                "derived_by_source": dict(sorted(self.derived_by_source.items())),
                "pending_import": sorted(set(self.pending_import)), "pending_delete": sorted(set(self.pending_delete))}

    def queue_import(self, paths: Iterable[str]) -> None:
        new = set(paths)
        self.pending_delete = [path for path in self.pending_delete if path not in new]
        self.pending_import = sorted(set(self.pending_import) | new)

    def queue_delete(self, paths: Iterable[str]) -> None:
        gone = set(paths)
        self.pending_import = [path for path in self.pending_import if path not in gone]
        self.pending_delete = sorted(set(self.pending_delete) | gone)


class StateStore:
    """``.watcher_state.json`` in the watched bucket (generation-pinned reads, compare-and-swap writes)."""

    def __init__(self, bucket: storage.Bucket, path: str) -> None:
        self._bucket = bucket
        self.path = path

    def load(self) -> tuple[WatcherState, int]:
        """Returns ``(state, generation)``, with generation 0 when no state exists yet."""
        blob = self._bucket.get_blob(self.path)
        if blob is None:
            return WatcherState(), 0
        generation = int(blob.generation or 0)
        try:
            raw = json.loads(blob.download_as_bytes(if_generation_match=generation))
        except PreconditionFailed as exc:
            raise WatcherStateConflict(f"{self.path} changed while being read") from exc
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise WatcherStateError(f"{self.path} is not valid JSON: {exc}") from exc
        return WatcherState.from_json(raw), generation

    def save(self, state: WatcherState, generation: int) -> int:
        """Writes *state* only if the object is still at *generation* (0: must not exist yet); returns the new one."""
        blob = self._bucket.blob(self.path)
        try:
            blob.upload_from_string(json.dumps(state.to_json(), indent=2), content_type="application/json",
                                    if_generation_match=generation)
        except PreconditionFailed as exc:
            raise WatcherStateConflict(f"{self.path} was updated by another writer; reconciling next pass") from exc
        return int(blob.generation or 0)
