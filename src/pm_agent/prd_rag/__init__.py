"""Multimodal RAG + PRD agent sample: bucket → Gemini Enterprise Data Store → ADK agent on Agent Runtime.

This sample is independent of the PM Agent's governed write path (docs/07): it reads one unstructured Data Store and
writes only to its own scratch workspace and an isolated Agent Platform Shell Sandbox.

* ``rag_ingester`` — bucket watcher and multimodal pre-processor. Videos, audio and ``.msg`` / ``.eml`` emails become
  ``<source>.md`` plus ``<source>-data/…`` subresources, and one unstructured Data Store is kept in sync
  (``python -m pm_agent.prd_rag.rag_ingester --help``).
* ``adk_agent`` — the requirements-engineering (PRD) agent. It is self-contained (nothing from ``pm_agent``) so that
  ``deploy_and_test_all`` can ship it as a single-file source archive. Agent Runtime loads it as ``adk_agent:app``.
* ``deploy_and_test_all`` — idempotent provisioning, deployment and smoke test
  (``python -m pm_agent.prd_rag.deploy_and_test_all --help``).

Operations guide and verification status: ``deploy/prd_rag/README.md``.
"""

# Shared defaults. ``adk_agent`` keeps its own copies because it must stay self-contained;
# ``tests/unit/test_prd_rag_adk_agent.py`` checks that the two sets are identical.
DEFAULT_MODEL = "gemini-3.8-flash"
DEFAULT_DATA_STORE_ID = "prd-unstructured-docs-store"
DEFAULT_GE_LOCATION = "global"
DEFAULT_AGENT_REGION = "us-central1"
