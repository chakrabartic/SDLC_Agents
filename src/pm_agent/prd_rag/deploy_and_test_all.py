#!/usr/bin/env python3
"""Idempotent greenfield deployment and smoke test for the multimodal RAG / PRD agent sample.

Each step provisions what is missing and reuses what already exists, so the script is safe to re-run. It never
deletes anything.

1. Enable the required APIs (Service Usage ``batchEnable``), resolve the project number and, optionally, set up
   Gemini Enterprise licensing.
2. Create a private GCS bucket (uniform bucket-level access, public access prevention enforced).
3. Create the unified unstructured Data Store (layout parsing, layout-based chunking with ancestor headings).
4. Run one ``rag_ingester`` pass (``<source>.md`` + ``<source>-data/…`` into the Data Store).
5. Create the Gemini Enterprise search app (engine) over that Data Store.
6. Grant IAM roles to the Agent Runtime service agent, then deploy the ADK agent on Agent Runtime from a
   deterministic source archive (``adk_agent.py`` + ``agent_requirements.txt``). If the source fingerprint is
   unchanged, the multi-minute rebuild is skipped.
7. Pre-warm an Agent Platform Shell Sandbox (with the same ``ShellSandboxManager`` the agent uses) and check it
   with ``execute_bash``.
8. Register the agent in Gemini Enterprise, pinned to the Data Store through ``dataStoreSpecs``.
9. Run a ``:streamQuery`` smoke test against the deployed engine.

Failure handling: a single ``RestClient`` always retries HTTP 429, and retries 5xx and connection errors only for
idempotent calls. Retries honour ``Retry-After`` and otherwise use exponential backoff with jitter. Long-running
operations are polled with backoff up to a deadline, list calls follow ``nextPageToken``, and IAM changes use policy
version 3, never modify conditional bindings, and retry on etag conflicts.

Usage: ``python -m pm_agent.prd_rag.deploy_and_test_all --project-id <id> --bucket gs://<bucket>/<prefix>``.
"""

from __future__ import annotations

import argparse
import base64
import dataclasses
import gzip
import hashlib
import io
import json
import logging
import os
import random
import re
import sys
import tarfile
import time
import urllib.parse
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from importlib import resources
from typing import Any, Protocol

from requests import exceptions as requests_exceptions

from pm_agent.connectors.http import retry_after_seconds
from pm_agent.prd_rag import DEFAULT_AGENT_REGION, DEFAULT_DATA_STORE_ID, DEFAULT_GE_LOCATION, DEFAULT_MODEL
from pm_agent.prd_rag import adk_agent, rag_ingester
from pm_agent.settings import ConfigurationError, refuse_api_keys

LOG = logging.getLogger(__name__)

SERVICE_USAGE = "https://serviceusage.googleapis.com/v1"
RESOURCE_MANAGER = "https://cloudresourcemanager.googleapis.com/v1"
STORAGE = "https://storage.googleapis.com/storage/v1"
REQUIRED_APIS = ("storage.googleapis.com", "aiplatform.googleapis.com", "discoveryengine.googleapis.com",
                 "cloudresourcemanager.googleapis.com")
SERVICE_AGENT_ROLES = ("roles/discoveryengine.viewer", "roles/aiplatform.user")
DEFAULT_ENGINE_ID = "prd-enterprise-app"
GE_AGENT_DISPLAY_NAME = "Enterprise PRD & Multimodal RAG Agent"
AGENT_MODULE = "adk_agent"
AGENT_PYTHON_VERSION = "3.12"
FINGERPRINT_ENV = "PRD_AGENT_SOURCE_FINGERPRINT"
HTTP_STATUS_KEY = "_http_status"
DEFAULT_SMOKE_QUERY = ("Search the Data Store and return the exact Approval Code and autonomous refund limit from the "
                       "CFO sign-off email.")
EXIT_OK, EXIT_FAILED, EXIT_USAGE = 0, 1, 2

_ENGINE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
_REGION_RE = re.compile(r"^[a-z]+-[a-z]+[0-9]+$")
_BUCKET_LOCATION_RE = re.compile(r"^[A-Za-z0-9-]{2,40}$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_TRANSPORT_ERRORS = (requests_exceptions.ConnectionError, requests_exceptions.Timeout,
                     requests_exceptions.ChunkedEncodingError)

DATA_STORE_SPEC: dict[str, Any] = {
    "displayName": "PRD Unstructured Multimodal Docs Store",
    "industryVertical": "GENERIC",
    "solutionTypes": ["SOLUTION_TYPE_SEARCH"],
    "contentConfig": "CONTENT_REQUIRED",
    "documentProcessingConfig": {
        "chunkingConfig": {"layoutBasedChunkingConfig": {"chunkSize": 500, "includeAncestorHeadings": True}},
        "defaultParsingConfig": {"layoutParsingConfig": {"enableTableAnnotation": True,
                                                         "enableImageAnnotation": True}},
    },
}
LICENSE_CONFIG: dict[str, Any] = {"licenseCount": 5, "subscriptionTier": "SUBSCRIPTION_TIER_SEARCH_AND_ASSISTANT",
                                  "subscriptionTerm": "SUBSCRIPTION_TERM_ONE_MONTH", "autoRenew": True,
                                  "freeTrial": True}


def discovery_base(location: str) -> str:
    host = "discoveryengine.googleapis.com" if location == "global" else f"{location}-discoveryengine.googleapis.com"
    return f"https://{host}/v1alpha"


def aiplatform_base(region: str) -> str:
    return f"https://{region}-aiplatform.googleapis.com/v1beta1"


class DeployError(RuntimeError):
    """A deployment step failed; the message names the call and the server's answer."""


# ============================================================================================ REST plumbing
class HttpSession(Protocol):
    def request(self, method: str, url: str, **kwargs: Any) -> Any: ...


@dataclass(frozen=True)
class RetryPolicy:
    attempts: int = 6
    initial_delay_sec: float = 1.0
    max_delay_sec: float = 60.0
    retry_statuses: frozenset[int] = frozenset({500, 502, 503, 504})

    def backoff(self, attempt: int) -> float:
        base = min(self.max_delay_sec, self.initial_delay_sec * 2.0 ** (attempt - 1))
        return base * (0.5 + random.random() / 2)  # jitter spreads concurrent retries; not security-relevant


def _body_text(response: Any) -> str:
    return str(getattr(response, "text", "") or "")


def _header(response: Any, name: str) -> str | None:
    value = (getattr(response, "headers", None) or {}).get(name)
    return None if value is None else str(value)


def _json_object(response: Any, method: str, url: str) -> dict[str, Any]:
    if not _body_text(response).strip():
        return {}
    try:
        body = response.json()
    except ValueError as exc:
        raise DeployError(f"{method} {url}: success status with a non-JSON body") from exc
    if not isinstance(body, dict):
        raise DeployError(f"{method} {url}: expected a JSON object, got {type(body).__name__}")
    return body


def _with_query(url: str, **params: str) -> str:
    return f"{url}{'&' if '?' in url else '?'}{urllib.parse.urlencode(params)}"


class RestClient:
    """JSON over an authorized session, with bounded retries that respect idempotency.

    HTTP 429 is always retried, because the server did not process the request. 5xx answers and connection errors
    are retried only for idempotent calls; retrying a non-idempotent create could duplicate the resource.
    """

    def __init__(self, session: HttpSession, *, retry: RetryPolicy | None = None, timeout_sec: float = 180.0,
                 max_pages: int = 100, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._session = session
        self._retry = retry or RetryPolicy()
        self._timeout_sec = timeout_sec
        self._max_pages = max_pages
        self.sleep = sleep
        self._clock = clock

    def call(self, method: str, url: str, payload: Mapping[str, Any] | None = None, *, idempotent: bool = True,
             allow: Iterable[int] = ()) -> dict[str, Any]:
        """Sends one JSON request. A status listed in *allow* returns ``{HTTP_STATUS_KEY: code, "detail": text}``."""
        allowed, attempts = frozenset(allow), self._retry.attempts
        for attempt in range(1, attempts + 1):
            try:
                response = self._session.request(method, url, json=payload, timeout=self._timeout_sec)
            except _TRANSPORT_ERRORS as exc:
                if not idempotent or attempt == attempts:
                    raise DeployError(f"{method} {url}: {type(exc).__name__}: {exc}") from exc
                self.sleep(self._retry.backoff(attempt))
                continue
            status = int(response.status_code)
            if status in allowed:
                return {HTTP_STATUS_KEY: status, "detail": _body_text(response)}
            if 200 <= status < 300:
                return _json_object(response, method, url)
            retryable = status == 429 or (idempotent and status in self._retry.retry_statuses)
            if not retryable or attempt == attempts:
                raise DeployError(f"HTTP {status} {method} {url}: {_body_text(response)[:2000]}")
            delay = retry_after_seconds(_header(response, "Retry-After"))
            self.sleep(self._retry.backoff(attempt) if delay is None else min(self._retry.max_delay_sec, delay))
        raise DeployError(f"{method} {url}: no attempts were made")  # only reachable with attempts < 1

    def list_all(self, url: str, key: str) -> list[dict[str, Any]]:
        """Every item of a paginated list call (follows ``nextPageToken`` for at most ``max_pages`` pages)."""
        items: list[dict[str, Any]] = []
        token = ""
        for _ in range(self._max_pages):
            page = self.call("GET", _with_query(url, pageToken=token) if token else url)
            items.extend(item for item in page.get(key, []) if isinstance(item, dict))
            token = str(page.get("nextPageToken") or "")
            if not token:
                return items
        raise DeployError(f"GET {url}: more than {self._max_pages} pages")

    def wait_operation(self, op_url: str, label: str, *, timeout_sec: float, first_poll_sec: float = 5.0,
                       max_poll_sec: float = 30.0) -> dict[str, Any]:
        """Polls a long-running operation until it is ``done``; its ``error`` or the deadline raises ``DeployError``."""
        deadline, poll = self._clock() + timeout_sec, first_poll_sec
        while True:
            operation = self.call("GET", op_url)
            if operation.get("done"):
                if "error" in operation:
                    raise DeployError(f"operation {label} failed: {json.dumps(operation['error'])}")
                LOG.info("  [DONE] %s", label)
                return operation
            if self._clock() + poll > deadline:
                raise DeployError(f"operation {label} did not finish within {timeout_sec:.0f}s: {op_url}")
            self.sleep(poll)
            poll = min(max_poll_sec, poll * 1.5)


def make_session(project_id: str) -> Any:
    """An ``AuthorizedSession`` with Application Default Credentials, billed to *project_id*."""
    import google.auth  # pylint: disable=import-outside-toplevel
    from google.auth.transport.requests import AuthorizedSession  # pylint: disable=import-outside-toplevel

    credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    session = AuthorizedSession(credentials)  # type: ignore[no-untyped-call]
    session.headers.update({"X-Goog-User-Project": project_id})
    return session


def find_by_display_name(items: Sequence[Mapping[str, Any]], display_name: str) -> dict[str, Any] | None:
    """The first resource with *display_name*; duplicates are reported because they make reuse ambiguous."""
    matches = [dict(item) for item in items if item.get("displayName") == display_name]
    if len(matches) > 1:
        LOG.warning("  %d resources are named %r; reusing %s", len(matches), display_name, matches[0].get("name"))
    return matches[0] if matches else None


# ============================================================================================ configuration
@dataclass(frozen=True)
class DeployConfig:
    """Validated deployment settings (bucket, Data Store and locations are validated by ``IngesterConfig``)."""

    project_id: str
    bucket: str
    bucket_prefix: str = ""
    bucket_location: str = "US"
    ge_location: str = DEFAULT_GE_LOCATION
    model_location: str = DEFAULT_GE_LOCATION
    agent_region: str = DEFAULT_AGENT_REGION
    data_store_id: str = DEFAULT_DATA_STORE_ID
    engine_id: str = DEFAULT_ENGINE_ID
    model: str = DEFAULT_MODEL
    provision_license: bool = False
    license_user: str = ""
    force_watcher: bool = False
    skip_ingest: bool = False
    skip_smoke_test: bool = False
    force_agent_update: bool = False
    smoke_test_query: str = DEFAULT_SMOKE_QUERY
    lro_timeout_sec: float = 1800.0
    smoke_test_timeout_sec: float = 600.0

    def __post_init__(self) -> None:
        self.ingester_config()
        checks = [
            (not _ENGINE_ID_RE.match(self.engine_id), f"invalid engine id {self.engine_id!r}"),
            (not _REGION_RE.match(self.agent_region), f"invalid Agent Runtime region {self.agent_region!r}"),
            (not _BUCKET_LOCATION_RE.match(self.bucket_location), f"invalid bucket location {self.bucket_location!r}"),
            (bool(self.license_user) and not _EMAIL_RE.match(self.license_user), "--license-user must be an email"),
            (not self.smoke_test_query.strip(), "--smoke-test-query must not be empty"),
            (min(self.lro_timeout_sec, self.smoke_test_timeout_sec) <= 0, "timeouts must be positive"),
        ]
        problems = [message for failed, message in checks if failed]
        if problems:
            raise rag_ingester.ConfigError("; ".join(problems))

    def ingester_config(self) -> rag_ingester.IngesterConfig:
        return rag_ingester.IngesterConfig(project_id=self.project_id, bucket=self.bucket, prefix=self.bucket_prefix,
                                           data_store_id=self.data_store_id, location=self.ge_location,
                                           gemini_location=self.model_location, model=self.model)

    def agent_settings(self, engine_name: str) -> adk_agent.AgentSettings:
        return adk_agent.AgentSettings(project_id=self.project_id, model_id=self.model,
                                       model_location=self.model_location, agent_engine_location=self.agent_region,
                                       data_store_id=self.data_store_id, data_store_location=self.ge_location,
                                       sandbox_engine_name=engine_name)

    def collection_path(self) -> str:
        return f"projects/{self.project_id}/locations/{self.ge_location}/collections/default_collection"


@dataclass
class DeploySummary:
    project_number: str = ""
    data_store: str = ""
    search_engine: str = ""
    ingestion: dict[str, Any] = field(default_factory=dict)
    reasoning_engine: str = ""
    reasoning_engine_rebuilt: bool = False
    sandbox: str = ""
    ge_agent: str = ""
    smoke_test_answer_chars: int = 0
    web_app_url: str = ""


# ============================================================================================ steps 1–5
def _step(number: int, title: str) -> None:
    LOG.info("=== STEP %d: %s ===", number, title)


def _await_if_operation(rest: RestClient, cfg: DeployConfig, response: Mapping[str, Any], base: str,
                        label: str) -> None:
    if response.get(HTTP_STATUS_KEY) == 409:
        LOG.info("  %s: already exists; reusing it", label)
        return
    name = str(response.get("name", ""))
    if "/operations/" in name and not response.get("done"):
        rest.wait_operation(f"{base}/{name}", label, timeout_sec=cfg.lro_timeout_sec)


def enable_apis(rest: RestClient, cfg: DeployConfig) -> None:
    operation = rest.call("POST", f"{SERVICE_USAGE}/projects/{cfg.project_id}/services:batchEnable",
                          {"serviceIds": list(REQUIRED_APIS)})
    if operation.get("name") and not operation.get("done"):
        rest.wait_operation(f"{SERVICE_USAGE}/{operation['name']}", "EnableCloudAPIs", timeout_sec=cfg.lro_timeout_sec)


def resolve_project_number(rest: RestClient, cfg: DeployConfig) -> str:
    number = str(rest.call("GET", f"{RESOURCE_MANAGER}/projects/{cfg.project_id}").get("projectNumber", ""))
    if not number.isdigit():
        raise DeployError(f"could not resolve the project number of {cfg.project_id!r}")
    return number


def ensure_ge_license(rest: RestClient, cfg: DeployConfig) -> None:
    """Optional licensing: reuses an existing ``default_user_store``, otherwise creates a free-trial license config."""
    base = f"{discovery_base(cfg.ge_location)}/projects/{cfg.project_id}/locations/{cfg.ge_location}"
    store_url = f"{base}/userStores/default_user_store"
    existing = rest.call("GET", store_url, allow={404})
    if HTTP_STATUS_KEY not in existing and existing.get("name"):
        LOG.info("  Existing Gemini Enterprise user store %s: reusing the customer's license configuration",
                 existing["name"])
        return
    license_name = str(rest.call("POST", f"{base}/licenseConfigs", LICENSE_CONFIG, idempotent=False).get("name", ""))
    if not license_name:
        raise DeployError("licenseConfigs.create returned no license config name")
    rest.call("POST", f"{base}/userStores?userStoreId=default_user_store",
              {"defaultLicenseConfig": license_name, "enableLicenseAutoRegister": True}, allow={409})
    if cfg.license_user:
        rest.call("POST", f"{store_url}:batchUpdateUserLicenses", {"inlineSource": {"userLicenses": [{
            "userPrincipal": cfg.license_user, "licenseConfig": license_name, "licenseAssignmentState": "ASSIGNED"}]}})


def ensure_bucket(rest: RestClient, cfg: DeployConfig) -> None:
    """Reuses the bucket if this project can read it; otherwise creates it private (UBLA + public access prevention).

    A name conflict (HTTP 409) is only accepted if the bucket is readable afterwards. A name owned by someone else
    fails here, with a clear message, instead of failing later during ingestion.
    """
    bucket_url = f"{STORAGE}/b/{urllib.parse.quote(cfg.bucket, safe='')}"
    if rest.call("GET", bucket_url, allow={404}).get(HTTP_STATUS_KEY) != 404:
        LOG.info("  Bucket gs://%s already exists; reusing it", cfg.bucket)
        return
    LOG.info("  Creating private bucket gs://%s in %s", cfg.bucket, cfg.bucket_location)
    created = rest.call("POST", f"{STORAGE}/b?project={cfg.project_id}", {
        "name": cfg.bucket, "location": cfg.bucket_location,
        "iamConfiguration": {"uniformBucketLevelAccess": {"enabled": True}, "publicAccessPrevention": "enforced"},
    }, allow={409})
    if created.get(HTTP_STATUS_KEY) == 409 and rest.call("GET", bucket_url, allow={403, 404}).get(HTTP_STATUS_KEY):
        raise DeployError(f"bucket name gs://{cfg.bucket} is taken by another project; choose another --bucket")


def ensure_data_store(rest: RestClient, cfg: DeployConfig) -> str:
    """Creates the unified unstructured Data Store unless it exists, and returns its resource name."""
    base = discovery_base(cfg.ge_location)
    response = rest.call("POST", f"{base}/{cfg.collection_path()}/dataStores?dataStoreId={cfg.data_store_id}",
                         DATA_STORE_SPEC, allow={409})
    _await_if_operation(rest, cfg, response, base, f"CreateDataStore({cfg.data_store_id})")
    return f"{cfg.collection_path()}/dataStores/{cfg.data_store_id}"


def run_ingestion(cfg: DeployConfig, ingest: Callable[..., rag_ingester.ScanReport]) -> dict[str, Any]:
    """One watcher pass. Per-source problems are reported but do not abort the deployment (the watcher retries)."""
    if cfg.skip_ingest:
        LOG.info("  Ingestion skipped (--skip-ingest)")
        return {"skipped": True}
    report = ingest(cfg.ingester_config(), force_reprocess=cfg.force_watcher)
    LOG.info("  Watcher processed %d source file(s)", report.changed_sources_count)
    if not report.ok:
        LOG.warning("  Ingestion finished with problems: %s", json.dumps({
            "failed_sources": report.failed_sources, "error_samples": report.error_samples,
            "pending_import": report.pending_import, "pending_delete": report.pending_delete}))
    return report.to_dict()


def ensure_search_engine(rest: RestClient, cfg: DeployConfig) -> str:
    """Creates the Gemini Enterprise search app over the Data Store unless it exists, and returns its name."""
    base = discovery_base(cfg.ge_location)
    response = rest.call("POST", f"{base}/{cfg.collection_path()}/engines?engineId={cfg.engine_id}", {
        "displayName": "Enterprise Multimodal RAG App", "solutionType": "SOLUTION_TYPE_SEARCH",
        "industryVertical": "GENERIC", "appType": "APP_TYPE_INTRANET", "dataStoreIds": [cfg.data_store_id],
        "commonConfig": {"companyName": "Enterprise"},
        "searchEngineConfig": {"searchTier": "SEARCH_TIER_ENTERPRISE", "searchAddOns": ["SEARCH_ADD_ON_LLM"]},
    }, allow={409})
    _await_if_operation(rest, cfg, response, base, f"CreateEngine({cfg.engine_id})")
    return f"{cfg.collection_path()}/engines/{cfg.engine_id}"


# ============================================================================================ step 6
def add_unconditional_members(policy: dict[str, Any], roles: Iterable[str], member: str) -> bool:
    """Adds *member* to an unconditional binding for each role (never to a conditional one); True if changed."""
    bindings: list[dict[str, Any]] = policy.setdefault("bindings", [])
    changed = False
    for role in roles:
        binding = next((b for b in bindings if b.get("role") == role and "condition" not in b), None)
        if binding is None:
            bindings.append({"role": role, "members": [member]})
            changed = True
        elif member not in binding.setdefault("members", []):
            binding["members"].append(member)
            changed = True
    return changed


def grant_service_agent_roles(rest: RestClient, cfg: DeployConfig, project_number: str, *,
                              attempts: int = 5) -> bool:
    """Grants the Agent Runtime service agent its runtime roles (policy version 3, read-modify-write by etag).

    Returns False when the service agent does not exist yet; it is created together with the project's first
    reasoning engine, so the caller retries after deploying. Etag conflicts are retried with backoff.
    """
    member = f"serviceAccount:service-{project_number}@gcp-sa-aiplatform-re.iam.gserviceaccount.com"
    url = f"{RESOURCE_MANAGER}/projects/{cfg.project_id}"
    for attempt in range(1, attempts + 1):
        policy = rest.call("POST", f"{url}:getIamPolicy", {"options": {"requestedPolicyVersion": 3}})
        if not add_unconditional_members(policy, SERVICE_AGENT_ROLES, member):
            return True
        policy["version"] = 3
        result = rest.call("POST", f"{url}:setIamPolicy", {"policy": policy}, allow={400, 409, 412})
        status, detail = result.get(HTTP_STATUS_KEY), str(result.get("detail", ""))
        if status is None:
            LOG.info("  Granted %s to %s", ", ".join(SERVICE_AGENT_ROLES), member)
            return True
        if status == 400 and "does not exist" in detail.lower():
            LOG.info("  %s does not exist yet; granting after the engine is created", member)
            return False
        if status == 400:
            raise DeployError(f"setIamPolicy rejected the change: {detail[:2000]}")
        LOG.info("  IAM policy changed concurrently (HTTP %s); retrying (%d/%d)", status, attempt, attempts)
        rest.sleep(min(30.0, 2.0 ** attempt))
    raise DeployError("could not update the project IAM policy after repeated etag conflicts")


def build_source_archive() -> bytes:
    """Builds a deterministic ``.tar.gz`` of ``adk_agent.py`` + ``requirements.txt`` (fixed order, mtime, mode)."""
    package = resources.files("pm_agent.prd_rag")
    files = {f"{AGENT_MODULE}.py": package.joinpath(f"{AGENT_MODULE}.py").read_bytes(),
             "requirements.txt": package.joinpath("agent_requirements.txt").read_bytes()}
    raw = io.BytesIO()
    with gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as compressed:
        with tarfile.open(fileobj=compressed, mode="w", format=tarfile.USTAR_FORMAT) as tar:
            for name, data in sorted(files.items()):
                info = tarfile.TarInfo(name)
                info.size, info.mtime, info.mode = len(data), 0, 0o644
                tar.addfile(info, io.BytesIO(data))
    return raw.getvalue()


def agent_env(cfg: DeployConfig) -> dict[str, str]:
    return {"GCP_PROJECT_ID": cfg.project_id, "DATA_STORE_ID": cfg.data_store_id,
            "DATA_STORE_LOCATION": cfg.ge_location, "MODEL_ID": cfg.model, "MODEL_LOCATION": cfg.model_location,
            "AGENT_ENGINE_LOCATION": cfg.agent_region}


def source_fingerprint(archive: bytes, env: Mapping[str, str]) -> str:
    """Identity of what would be deployed: the archive bytes, the environment, the Python version and the entrypoint."""
    digest = hashlib.sha256(archive)
    digest.update(json.dumps({"env": dict(sorted(env.items())), "python": AGENT_PYTHON_VERSION,
                              "entrypoint": f"{AGENT_MODULE}:app"}, sort_keys=True).encode("utf-8"))
    return digest.hexdigest()[:32]


def deployed_fingerprint(engine: Mapping[str, Any]) -> str:
    env = ((engine.get("spec") or {}).get("deploymentSpec") or {}).get("env") or []
    return next((str(item.get("value", "")) for item in env if item.get("name") == FINGERPRINT_ENV), "")


def _engine_payload(archive: bytes, env: Mapping[str, str]) -> dict[str, Any]:
    return {"displayName": adk_agent.REASONING_ENGINE_DISPLAY_NAME, "spec": {
        "agentFramework": "google-adk",
        "sourceCodeSpec": {
            "inlineSource": {"sourceArchive": base64.b64encode(archive).decode("ascii")},
            "pythonSpec": {"version": AGENT_PYTHON_VERSION, "entrypointModule": AGENT_MODULE,
                           "entrypointObject": "app", "requirementsFile": "requirements.txt"}},
        "deploymentSpec": {"env": [{"name": name, "value": value} for name, value in sorted(env.items())]}}}


def deploy_reasoning_engine(rest: RestClient, cfg: DeployConfig, archive: bytes,
                            env: Mapping[str, str]) -> tuple[str, bool]:
    """Creates or updates the agent's reasoning engine and returns ``(name, rebuilt)``.

    Creation is never retried on 5xx, because a retried POST could create a duplicate engine. An existing engine
    already deployed with the same source fingerprint is left alone unless ``--force-agent-update`` is given.
    """
    base = aiplatform_base(cfg.agent_region)
    collection = f"{base}/projects/{cfg.project_id}/locations/{cfg.agent_region}/reasoningEngines"
    fingerprint = source_fingerprint(archive, env)
    existing = find_by_display_name(rest.list_all(collection, "reasoningEngines"),
                                    adk_agent.REASONING_ENGINE_DISPLAY_NAME)
    if existing is None:
        operation = rest.call("POST", collection, _engine_payload(archive, {**env, FINGERPRINT_ENV: fingerprint}),
                              idempotent=False)
        done = rest.wait_operation(f"{base}/{operation['name']}", "CreateReasoningEngine",
                                   timeout_sec=cfg.lro_timeout_sec)
        name = str((done.get("response") or {}).get("name", ""))
        if not name:
            raise DeployError("CreateReasoningEngine finished without a resource name")
        return name, True
    name = str(existing["name"])
    if not cfg.force_agent_update and deployed_fingerprint(rest.call("GET", f"{base}/{name}")) == fingerprint:
        LOG.info("  Agent source and configuration unchanged (%s); skipping the rebuild", fingerprint)
        return name, False
    payload = _engine_payload(archive, {**env, "SANDBOX_ENGINE_NAME": name, FINGERPRINT_ENV: fingerprint})
    operation = rest.call("PATCH", f"{base}/{name}?updateMask=spec", payload)
    rest.wait_operation(f"{base}/{operation['name']}", "UpdateReasoningEngine", timeout_sec=cfg.lro_timeout_sec)
    return name, True


# ============================================================================================ steps 7–9
def ensure_sandbox(cfg: DeployConfig, engine_name: str,
                   manager_factory: Callable[[adk_agent.AgentSettings], Any] = adk_agent.ShellSandboxManager) -> str:
    """Pre-warms the agent's ``default`` sandbox under the deployed engine and checks that ``execute_bash`` works."""
    result = manager_factory(cfg.agent_settings(engine_name)).execute(
        "uname -s && pwd", cwd=adk_agent.SANDBOX_WORKDIR, timeout=60, session_id="default")
    if result.get("status") != "ok":
        raise DeployError(f"shell sandbox check failed: {json.dumps(result)[:2000]}")
    LOG.info("  [SANDBOX OK] %s (%s)", result["sandbox_name"], str(result.get("stdout", "")).strip())
    return str(result["sandbox_name"])


def _ge_agent_body(cfg: DeployConfig, project_number: str, engine_path: str) -> dict[str, Any]:
    return {
        "displayName": GE_AGENT_DISPLAY_NAME,
        "description": ("Enterprise PRD & Multimodal RAG Agent over native docs, <full_path_of_original>.mp4.md, "
                        "<full_path_of_original>.mp4-data/<frame_number>.jpeg, and <full_path_of_original>.msg.md + "
                        "<full_path_of_original>.msg-data/<subresource>."),
        "adkAgentDefinition": {
            "toolSettings": {"toolDescription": ("Use this agent to answer product-requirement questions, inspect "
                                                 "demo video scenes/frames and approval emails, and draft PRDs.")},
            "provisionedReasoningEngine": {"reasoningEngine": engine_path}},
        "dataStoreSpecs": {"specs": [{"dataStore": f"projects/{project_number}/locations/{cfg.ge_location}/"
                                                  f"collections/default_collection/dataStores/{cfg.data_store_id}"}]},
        "starterPrompts": [
            {"text": "Synthesize the PRD requirements, video demo timestamps, and email sign-offs, and include "
                     "clickable links to the original video (.mp4) and email (.msg) sources."},
            {"text": "List the extracted video frame screenshots (<full_path_of_original>-data/<frame_number>.jpeg) "
                     "and summarize what happens in each scene."},
            {"text": "Summarize the Outlook (.msg) approval email and its extracted attachments under "
                     "<full_path_of_original>-data/<subresource>."},
        ],
    }


def register_ge_agent(rest: RestClient, cfg: DeployConfig, project_number: str, engine_name: str) -> str:
    """Registers (or updates) the ADK agent in Gemini Enterprise with ``dataStoreSpecs`` pinned to the Data Store."""
    base = discovery_base(cfg.ge_location)
    agents_url = f"{base}/{cfg.collection_path()}/engines/{cfg.engine_id}/assistants/default_assistant/agents"
    engine_id = engine_name.rsplit("/", 1)[-1]
    engine_path = f"projects/{cfg.project_id}/locations/{cfg.agent_region}/reasoningEngines/{engine_id}"
    body = _ge_agent_body(cfg, project_number, engine_path)
    existing = find_by_display_name(rest.list_all(agents_url, "agents"), GE_AGENT_DISPLAY_NAME)
    if existing is not None:
        mask = "displayName,description,adkAgentDefinition,dataStoreSpecs,starterPrompts"
        registered = rest.call("PATCH", f"{base}/{existing['name']}?updateMask={mask}", body)
    else:
        registered = rest.call("POST", agents_url, body, idempotent=False)
    name = str(registered.get("name", ""))
    if not name:
        raise DeployError("the Gemini Enterprise agent registration returned no resource name")
    return name


def _event_text(event: Mapping[str, Any]) -> list[str]:
    content = event.get("content")
    parts = content.get("parts", []) if isinstance(content, dict) else []
    return [str(part["text"]) for part in parts if isinstance(part, dict) and part.get("text")]


def parse_stream_query(body: str) -> tuple[str, list[str]]:
    """``(answer, problems)`` from a newline-delimited JSON ``:streamQuery`` body (non-JSON lines are reported)."""
    chunks: list[str] = []
    problems: list[str] = []
    for raw_line in body.splitlines():
        line = raw_line.strip().removeprefix("data:").strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            problems.append(f"non-JSON line: {line[:200]}")
            continue
        if not isinstance(event, dict):
            continue
        if "error" in event or {"code", "message"} <= event.keys():
            problems.append(json.dumps(event.get("error", event))[:500])
        chunks.extend(_event_text(event))
    return "".join(chunks).strip(), problems


def smoke_test(session: HttpSession, cfg: DeployConfig, engine_name: str, *, attempts: int = 2,
               sleep: Callable[[float], None] = time.sleep) -> str:
    """Asks the deployed engine one question through ``:streamQuery`` and returns the answer text.

    A 5xx answer (for example, the first request after a cold start) is retried; the query only reads data.
    """
    url = f"{aiplatform_base(cfg.agent_region)}/{engine_name}:streamQuery"
    payload = {"input": {"user_id": "deploy_smoke_test", "message": cfg.smoke_test_query}}
    response = session.request("POST", url, json=payload, timeout=(30, cfg.smoke_test_timeout_sec))
    for _ in range(max(0, attempts - 1)):
        if int(response.status_code) < 500:
            break
        sleep(10.0)
        response = session.request("POST", url, json=payload, timeout=(30, cfg.smoke_test_timeout_sec))
    if not 200 <= int(response.status_code) < 300:
        raise DeployError(f"smoke test HTTP {response.status_code} {url}: {_body_text(response)[:2000]}")
    answer, problems = parse_stream_query(_body_text(response))
    if not answer:
        raise DeployError(f"smoke test returned no answer from {engine_name}: {problems or _body_text(response)[:500]}")
    LOG.info("  [SMOKE TEST OK] %d characters:\n%s", len(answer), answer[:2000])
    return answer


def web_app_url(rest: RestClient, cfg: DeployConfig, ge_agent_name: str) -> str:
    widget = rest.call("GET", f"{discovery_base(cfg.ge_location)}/{cfg.collection_path()}/engines/{cfg.engine_id}"
                              "/widgetConfigs/default_search_widget_config", allow={404})
    config_id = str(widget.get("configId", ""))
    agent_id = ge_agent_name.rsplit("/", 1)[-1]
    return f"https://vertexaisearch.cloud.google.com/home/cid/{config_id}/r/agent/{agent_id}" if config_id else ""


def run(cfg: DeployConfig, rest: RestClient, session: HttpSession, *,
        ingest: Callable[..., rag_ingester.ScanReport] = rag_ingester.run_once,
        sandbox_factory: Callable[[adk_agent.AgentSettings], Any] = adk_agent.ShellSandboxManager) -> DeploySummary:
    """Runs the nine steps in order and returns what was provisioned or reused."""
    summary = DeploySummary()
    _step(1, f"Enabling APIs and resolving project metadata for {cfg.project_id}")
    enable_apis(rest, cfg)
    summary.project_number = resolve_project_number(rest, cfg)
    if cfg.provision_license:
        ensure_ge_license(rest, cfg)
    _step(2, f"Ensuring private GCS bucket gs://{cfg.bucket}")
    ensure_bucket(rest, cfg)
    _step(3, f"Ensuring unified Data Store {cfg.data_store_id} in {cfg.ge_location}")
    summary.data_store = ensure_data_store(rest, cfg)
    _step(4, "Running the prefix-aware bucket watcher and multimodal pre-processor")
    summary.ingestion = run_ingestion(cfg, ingest)
    _step(5, f"Ensuring Gemini Enterprise engine {cfg.engine_id}")
    summary.search_engine = ensure_search_engine(rest, cfg)
    _step(6, f"Deploying ADK agent {adk_agent.REASONING_ENGINE_DISPLAY_NAME} to {cfg.agent_region}")
    granted = grant_service_agent_roles(rest, cfg, summary.project_number)
    summary.reasoning_engine, summary.reasoning_engine_rebuilt = deploy_reasoning_engine(
        rest, cfg, build_source_archive(), agent_env(cfg))
    if not granted and not grant_service_agent_roles(rest, cfg, summary.project_number):
        raise DeployError("the Agent Runtime service agent still does not exist after the engine was created")
    _step(7, f"Ensuring and verifying the Agent Platform Shell Sandbox under {summary.reasoning_engine}")
    summary.sandbox = ensure_sandbox(cfg, summary.reasoning_engine, sandbox_factory)
    _step(8, f"Registering the agent in Gemini Enterprise ({cfg.engine_id}) with dataStoreSpecs")
    summary.ge_agent = register_ge_agent(rest, cfg, summary.project_number, summary.reasoning_engine)
    if cfg.skip_smoke_test:
        LOG.info("=== STEP 9: skipped (--skip-smoke-test) ===")
    else:
        _step(9, "Running the post-deploy :streamQuery smoke test")
        summary.smoke_test_answer_chars = len(smoke_test(session, cfg, summary.reasoning_engine))
    summary.web_app_url = web_app_url(rest, cfg, summary.ge_agent)
    if summary.web_app_url:
        LOG.info("  Gemini Enterprise agent web app: %s", summary.web_app_url)
    return summary


# ============================================================================================ CLI
def build_parser(environ: Mapping[str, str]) -> argparse.ArgumentParser:
    """CLI flags; the defaults come from the environment variables the original sample used."""
    parser = argparse.ArgumentParser(
        prog="python -m pm_agent.prd_rag.deploy_and_test_all",
        description="Provision or reuse the bucket, optional Gemini Enterprise licensing, the unified Data Store, "
                    "one ingestion pass, the Agent Runtime ADK agent with its Shell Sandbox, and the Gemini "
                    "Enterprise agent registration; then smoke-test the deployment.")
    parser.add_argument("--project-id", default=environ.get("GOOGLE_CLOUD_PROJECT", ""))
    parser.add_argument("--bucket", default=environ.get("RAG_BUCKET_NAME", ""), help="gs://<BUCKET>/<OPTIONAL_PREFIX>")
    parser.add_argument("--bucket-location", default=environ.get("RAG_BUCKET_LOCATION", "US"))
    parser.add_argument("--location", default=environ.get("GE_LOCATION", DEFAULT_GE_LOCATION),
                        help="Gemini Enterprise / Data Store location (global, us or eu)")
    parser.add_argument("--model-location", default=environ.get("MODEL_LOCATION", DEFAULT_GE_LOCATION),
                        help="Gemini endpoint location (Gemini 3.x needs global)")
    parser.add_argument("--agent-region", default=environ.get("AGENT_ENGINE_REGION", DEFAULT_AGENT_REGION))
    parser.add_argument("--data-store-id", default=environ.get("GE_DATA_STORE_ID", DEFAULT_DATA_STORE_ID))
    parser.add_argument("--engine-id", default=environ.get("GE_ENGINE_ID", DEFAULT_ENGINE_ID))
    parser.add_argument("--model", default=environ.get("MODEL_ID", DEFAULT_MODEL))
    parser.add_argument("--provision-license", action="store_true",
                        help="create a free-trial license config and user store if none exists (billing impact)")
    parser.add_argument("--license-user", default="", help="user email to assign a license to")
    parser.add_argument("--force-watcher", action="store_true", help="reprocess every source during ingestion")
    parser.add_argument("--skip-ingest", action="store_true", help="skip the ingestion pass (step 4)")
    parser.add_argument("--force-agent-update", action="store_true", help="rebuild the engine even if unchanged")
    parser.add_argument("--skip-smoke-test", action="store_true", help="skip the :streamQuery smoke test (step 9)")
    parser.add_argument("--smoke-test-query", default=DEFAULT_SMOKE_QUERY)
    parser.add_argument("--log-level", default=environ.get("PM_AGENT_LOG_LEVEL", "INFO"))
    return parser


def config_from_args(args: argparse.Namespace) -> DeployConfig:
    """Builds and validates the deployment configuration (raises ``rag_ingester.ConfigError`` on any problem)."""
    if not args.project_id or not args.bucket:
        raise rag_ingester.ConfigError("--project-id (or GOOGLE_CLOUD_PROJECT) and --bucket (or RAG_BUCKET_NAME) "
                                       "are required")
    bucket, prefix = rag_ingester.parse_bucket_and_prefix(args.bucket)
    return DeployConfig(project_id=args.project_id, bucket=bucket, bucket_prefix=prefix,
                        bucket_location=args.bucket_location, ge_location=args.location,
                        model_location=args.model_location, agent_region=args.agent_region,
                        data_store_id=args.data_store_id, engine_id=args.engine_id, model=args.model,
                        provision_license=args.provision_license, license_user=args.license_user,
                        force_watcher=args.force_watcher, skip_ingest=args.skip_ingest,
                        skip_smoke_test=args.skip_smoke_test, force_agent_update=args.force_agent_update,
                        smoke_test_query=args.smoke_test_query)


def main(argv: Sequence[str] | None = None, environ: Mapping[str, str] | None = None) -> int:
    """CLI entry point. Exit codes: 0 deployed, 1 a step failed, 2 usage or configuration error."""
    env = os.environ if environ is None else environ
    args = build_parser(env).parse_args(argv)
    logging.basicConfig(level=str(args.log_level).upper(), format="[%(asctime)s] %(message)s", datefmt="%H:%M:%S")
    try:
        refuse_api_keys(env)
        cfg = config_from_args(args)
    except (ValueError, ConfigurationError) as exc:
        LOG.error("%s", exc)
        return EXIT_USAGE
    try:
        session = make_session(cfg.project_id)
        summary = run(cfg, RestClient(session), session)
    except (DeployError, rag_ingester.IngestError, adk_agent.SandboxError) as exc:
        LOG.error("deployment failed: %s", exc)
        return EXIT_FAILED
    except Exception as exc:  # pylint: disable=broad-exception-caught  # e.g. missing ADC: report, no traceback
        LOG.exception("deployment failed unexpectedly: %s", exc)
        return EXIT_FAILED
    print(json.dumps(dataclasses.asdict(summary), indent=2, sort_keys=True))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
