# Multimodal RAG + PRD agent sample (`pm_agent.prd_rag`)

This sample indexes a GCS bucket (documents, video and audio recordings, Outlook `.msg` and `.eml` emails with nested
attachments) into one Gemini Enterprise unstructured Data Store. A requirements-engineering agent on Agent Runtime
answers questions and drafts PRDs from that store, and runs shell commands in an Agent Platform Shell Sandbox.

The sample is separate from the PM Agent's governed write path (docs/07). It reads the Data Store and writes only to
its own scratch workspace and its sandbox. `tools/policy_lint.py` (PL007–PL009) and
`tests/architecture/test_layering.py` treat `adk_agent` as LLM-side code, so it can never load write-side modules.

```mermaid
flowchart LR
  B["GCS bucket / prefix"] --> W["rag_ingester (watcher)"]
  W -->|"source.md, source-data/…"| B
  W -->|"ImportDocuments (content schema)"| DS["Unstructured Data Store"]
  S["datastore_search_agent (VertexAiSearchTool)"] --> DS
  R["root_agent (AntigravityAgent)"] --> S
  R -->|"run_sandbox_command"| SB["Agent Platform Shell Sandbox"]
  GE["Gemini Enterprise agent"] --> R
  D["deploy_and_test_all"] -.->|"provisions & smoke-tests"| GE
```

## Modules

| File | Role | Entry point |
|---|---|---|
| `src/pm_agent/prd_rag/rag_ingester.py` | Bucket watcher and multimodal pre-processor; keeps the Data Store in sync | `python -m pm_agent.prd_rag.rag_ingester` |
| `src/pm_agent/prd_rag/adk_agent.py` | The PRD agent. It is **self-contained** (no `pm_agent` imports) and ships as a single-file source archive | Agent Runtime `adk_agent:app`; ADK tooling `root_agent` |
| `src/pm_agent/prd_rag/deploy_and_test_all.py` | Idempotent provisioning, deployment and smoke test | `python -m pm_agent.prd_rag.deploy_and_test_all` |
| `email_parsing.py`, `markdown_text.py`, `watcher_state.py`, `errors.py` | Helpers split out of `rag_ingester.py` (it exceeded the 1000-line lint budget) | — |
| `agent_requirements.txt` | Runtime pins for the agent archive (packaged as `requirements.txt`) | — |

## Running it

```bash
pip install -e ".[dev,prd-rag]"            # prd-rag adds google-adk[antigravity] and extract-msg
gcloud auth application-default login       # ADC only: GOOGLE_API_KEY / GEMINI_API_KEY are refused
brew install ffmpeg                         # or apt-get; only needed for video keyframes (else --no-keyframes)

# one ingestion pass (prints a JSON report; exit 1 if any source, import or delete failed)
python -m pm_agent.prd_rag.rag_ingester --project-id <project> --bucket gs://<bucket>/<prefix> --once

# continuous watcher (SIGTERM/SIGINT stop it after the current pass)
python -m pm_agent.prd_rag.rag_ingester --project-id <project> --bucket gs://<bucket>/<prefix> --poll-interval 60

# provision or reuse everything, deploy the agent and smoke-test it (safe to re-run)
python -m pm_agent.prd_rag.deploy_and_test_all --project-id <project> --bucket gs://<bucket>/<prefix>
```

`make rag-ingest ARGS="..."` and `make prd-rag-deploy ARGS="..."` wrap the same commands.

Useful deploy flags: `--skip-ingest`, `--skip-smoke-test`, `--smoke-test-query "…"`, `--force-agent-update` (rebuild
even if the source fingerprint is unchanged), `--force-watcher`, `--model-location` (the Gemini endpoint; Gemini 3.x
requires `global`) and `--provision-license` (creates a free-trial license config; **billing impact**).

### Environment variables

| Component | Variables (flags win) |
|---|---|
| Ingester | `GOOGLE_CLOUD_PROJECT`, `RAG_BUCKET_NAME`, `GE_DATA_STORE_ID`, `GE_LOCATION`, `GEMINI_LOCATION`, `GEMINI_MODEL`, `GCS_BROWSER_HOST`, `PM_AGENT_LOG_LEVEL` |
| Agent (set by the deploy script) | `GCP_PROJECT_ID` (or `GOOGLE_CLOUD_PROJECT`), `MODEL_ID`, `MODEL_LOCATION`, `AGENT_ENGINE_LOCATION`, `DATA_STORE_ID`, `DATA_STORE_LOCATION`, `ANTIGRAVITY_WORKSPACE`, `ANTIGRAVITY_SAVE_DIR` (default `<workspace>-state`, which must be outside the workspace), `SANDBOX_TTL`, `SANDBOX_ENGINE_NAME` |
| Deploy | `GOOGLE_CLOUD_PROJECT`, `RAG_BUCKET_NAME`, `RAG_BUCKET_LOCATION`, `GE_LOCATION`, `MODEL_LOCATION`, `AGENT_ENGINE_REGION`, `GE_DATA_STORE_ID`, `GE_ENGINE_ID`, `MODEL_ID` |

## Changes from the original three files

**Defects fixed**

| Area | Original behaviour | Now |
|---|---|---|
| Deploy → ingester import | `import rag_ingestor` (typo) through a `sys.path` hack, while the file lived in `src/pm_agent/`: the script failed at import | Package import `from pm_agent.prd_rag import rag_ingester` |
| Agent archive | Packaged `adk_agent_src/agent.py` and `requirements.txt`, neither of which existed | Deterministic archive of `adk_agent.py` + `agent_requirements.txt`, `entrypointModule=adk_agent` |
| `AdkApp` import | `vertexai.agent_engines` (google-cloud-aiplatform, not a dependency) | `agentplatform.frameworks.AdkApp` (google-cloud-agentplatform 2.10, introspected) |
| Antigravity API | `from google.antigravity import policy`, `BuiltinTools.file_tools()` (neither is in the SDK docs) | Documented `google.antigravity.hooks.policy`; explicit `types.BuiltinTools.*` |
| Project ID | Silently fell back to the literal `"<PROJECT_ID>"` | Validated; a clear configuration error |
| Model location | Overwrote `GOOGLE_CLOUD_LOCATION` for the whole process at import time | `Gemini(client_kwargs={"enterprise": True, "location": …})` for the search agent only |
| Gen AI client | `genai.Client(vertexai=True)`, which policy lint rule PL006 rejects | `enterprise=True` with bounded HTTP retries and a timeout |
| Sandbox sessions | Session IDs truncated to 24 characters, so two sessions could share a sandbox | Readable slug plus a SHA-256 suffix |
| Sandbox errors | Any error while checking a cached sandbox or template provisioned a replacement (lost workspace, leaked sandboxes) | Only HTTP 404 means "gone". A paused sandbox is resumed. Other errors propagate |
| Sandbox polling | SDK default poll interval of 0.1 s during multi-minute provisioning | 2 s |
| Bucket | A 409 on create counted as success even when another project owned the name | Re-read; a foreign bucket is a clear error |
| IAM | Could add the service agent to a *conditional* binding; no policy version 3 | Version 3, unconditional bindings only, etag retries, deferred grant if the service agent does not exist yet |
| Regional Gemini Enterprise | The deploy script always used the global Discovery Engine host | `{location}-discoveryengine.googleapis.com` for `us` / `eu` |
| Lists | Pagination ignored, so existing engines/agents could be missed and duplicated | `nextPageToken` followed |
| Licensing | Continued with an empty license config name after a conflict | Fails loudly |
| Smoke test | Crashed on the first non-JSON line; no cold-start tolerance | Non-JSON lines and error events are reported; one 5xx retry |

**Robustness added**: per-source failure isolation; the watcher survives outages with exponential backoff; derived
objects are written before stale ones are pruned; two-phase compare-and-swap state with `pending_import` /
`pending_delete` queues (a failed import is retried without re-running Gemini); fail-closed structured output
(`MAX_TOKENS`, blocked, empty and malformed responses all raise); Markdown escaping of untrusted text; size and depth
limits on attachments; bounded `ffmpeg`; delete-by-ID instead of listing the whole Data Store; idempotency-aware HTTP
retries that honour `Retry-After`; long-running-operation deadlines; a source fingerprint that skips unchanged
rebuilds; `run_command` denied in the agent container; truncated tool output; errors returned to the model instead of
failing the turn; no import-time side effects in `adk_agent`.

## Verification status (2026-12-11)

* **Introspected against installed packages** (google-adk 2.15.0, google-genai 2.34.0, google-cloud-agentplatform
  2.10.0, google-cloud-discoveryengine 0.13.12, google-cloud-storage 3.17.2): the `agentplatform.Client` `sandboxes` /
  `sandboxes.templates` / `runtimes` signatures and state enums, `agentplatform.frameworks.AdkApp(agent=…)`,
  `VertexAiSearchTool(data_store_id=…, max_results=…)`, ADK `Gemini(client_kwargs=…, retry_options=…)`,
  `AntigravityAgent` sub-agent rules (non-empty descriptions, unique names, `save_dir` for multi-turn memory),
  `genai.Client(enterprise=True, http_options=HttpOptions(timeout, retry_options))`, `Part.from_uri`, and the
  `data_schema="content"` document-ID contract (`hex(SHA256(uri))[:32]`).
* **Not verified locally** (the configured package index does not serve these): the `google-antigravity` API (taken
  from the SDK reference docs; the root-agent wiring is tested with fakes) and `extract-msg` (as the original sample
  used it; tested with a fake module).
* **Not exercised against live services**: the REST shapes for Agent Runtime inline-source deployment, Gemini
  Enterprise agent registration and licensing are carried over from the original sample. They are unit-tested for
  structure and failure handling, not run against the platform. Whether the Data Store parses `text/markdown` objects
  was likewise not re-verified.

## Known limitations

* **Tenancy:** all conversations in one deployment share the workspace directory and the `default` sandbox (see the
  `adk_agent` docstring). Deploy one agent per team or tenant.
* **One watcher per prefix:** compare-and-swap writes prevent lost updates, but two watchers on the same prefix
  duplicate work.
* **No scheduler or IaC for the watcher yet:** `deploy/Dockerfile` does not include `ffmpeg` or the `prd-rag` extra,
  and there is no CronJob or Terraform service account for continuous ingestion (docs/17, TD-14).
