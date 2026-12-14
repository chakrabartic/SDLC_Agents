"""``pm_agent.prd_rag.deploy_and_test_all``: REST retries, idempotent steps, IAM safety, archive, smoke test, CLI.

Every Google API is a routed fake session (``Router``), so each step's request shape and its failure handling are
checked without credentials or network.
"""
from __future__ import annotations

import gzip
import io
import json
import logging
import re
import tarfile
from importlib import resources
from types import SimpleNamespace
from typing import Any, Callable

import pytest
from requests import exceptions as requests_exceptions

from pm_agent.prd_rag import deploy_and_test_all as deploy
from pm_agent.prd_rag import rag_ingester
from pm_agent.prd_rag.deploy_and_test_all import HTTP_STATUS_KEY, DeployConfig, DeployError, RestClient

ENGINE = "projects/123456789012/locations/us-central1/reasoningEngines/42"
DE = "https://discoveryengine.googleapis.com/v1alpha"
AIP = "https://us-central1-aiplatform.googleapis.com/v1beta1"


class FakeResponse:
    def __init__(self, status: int = 200, body: Any = None, text: str | None = None,
                 headers: dict[str, str] | None = None) -> None:
        self.status_code = status
        self.headers = headers or {}
        self.text = text if text is not None else ("" if body is None else json.dumps(body))

    def json(self) -> Any:
        return json.loads(self.text)


Reply = FakeResponse | Exception | Callable[[Any], FakeResponse]


class Router:
    """Fake ``AuthorizedSession``: the first rule matching method + URL answers; its last reply repeats."""

    def __init__(self) -> None:
        self.rules: list[tuple[str, re.Pattern[str], list[Reply]]] = []
        self.calls: list[tuple[str, str, Any]] = []

    def on(self, method: str, pattern: str, *replies: Reply) -> Router:
        self.rules.append((method, re.compile(pattern), list(replies)))
        return self

    def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append((method, url, kwargs.get("json")))
        for rule_method, pattern, replies in self.rules:
            if rule_method == method and pattern.search(url):
                reply = replies.pop(0) if len(replies) > 1 else replies[0]
                if isinstance(reply, Exception):
                    raise reply
                return reply(kwargs.get("json")) if callable(reply) else reply
        raise AssertionError(f"unexpected request {method} {url}")

    def urls(self, method: str) -> list[str]:
        return [url for m, url, _ in self.calls if m == method]


class FakeClock:
    def __init__(self) -> None:
        self.now, self.sleeps = 0.0, []

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def __call__(self) -> float:
        return self.now


def client(router: Router, clock: FakeClock | None = None, **kwargs: Any) -> RestClient:
    clock = clock or FakeClock()
    return RestClient(router, sleep=clock.sleep, clock=clock, **kwargs)


def config(**overrides: Any) -> DeployConfig:
    return DeployConfig(project_id="demo-project", bucket="rag-bucket", bucket_prefix="inbox", lro_timeout_sec=60,
                        **overrides)


# ============================================================================================ REST client
def test_call_decodes_objects_and_allowed_statuses() -> None:
    router = Router().on("GET", "/ok", FakeResponse(200, {"a": 1})).on("GET", "/empty", FakeResponse(204, text=""))
    router.on("GET", "/missing", FakeResponse(404, text="nope"))
    rest = client(router)
    assert rest.call("GET", "https://x/ok") == {"a": 1} and rest.call("GET", "https://x/empty") == {}
    assert rest.call("GET", "https://x/missing", allow={404}) == {HTTP_STATUS_KEY: 404, "detail": "nope"}
    with pytest.raises(DeployError, match="HTTP 404 GET https://x/missing: nope"):
        rest.call("GET", "https://x/missing")


@pytest.mark.parametrize(("text", "fragment"), [("<html>", "non-JSON"), ("[1, 2]", "expected a JSON object")])
def test_success_with_an_unusable_body_is_an_error(text: str, fragment: str) -> None:
    with pytest.raises(DeployError, match=fragment):
        client(Router().on("GET", "/", FakeResponse(200, text=text))).call("GET", "https://x/")


def test_429_is_retried_with_retry_after_even_for_non_idempotent_calls() -> None:
    clock = FakeClock()
    router = Router().on("POST", "/create", FakeResponse(429, headers={"Retry-After": "7"}), FakeResponse(200, {"ok": 1}))
    assert client(router, clock).call("POST", "https://x/create", {}, idempotent=False) == {"ok": 1}
    assert clock.sleeps == [7.0]


def test_5xx_and_transport_errors_are_retried_only_when_idempotent() -> None:
    clock = FakeClock()
    router = Router().on("GET", "/flaky", FakeResponse(503), requests_exceptions.ConnectionError("reset"),
                         FakeResponse(200, {"ok": 1}))
    assert client(router, clock).call("GET", "https://x/flaky") == {"ok": 1}
    assert len(clock.sleeps) == 2 and all(0.5 <= s <= 2.0 for s in clock.sleeps)
    router = Router().on("POST", "/create", FakeResponse(503))
    with pytest.raises(DeployError, match="HTTP 503"):
        client(router).call("POST", "https://x/create", {}, idempotent=False)
    assert len(router.calls) == 1
    router = Router().on("POST", "/create", requests_exceptions.Timeout("slow"))
    with pytest.raises(DeployError, match="Timeout"):
        client(router).call("POST", "https://x/create", {}, idempotent=False)
    assert len(router.calls) == 1


def test_retries_are_bounded() -> None:
    router = Router().on("GET", "/down", FakeResponse(500))
    with pytest.raises(DeployError, match="HTTP 500"):
        client(router, retry=deploy.RetryPolicy(attempts=3)).call("GET", "https://x/down")
    assert len(router.calls) == 3
    with pytest.raises(DeployError, match="no attempts"):
        client(router, retry=deploy.RetryPolicy(attempts=0)).call("GET", "https://x/down")
    assert deploy.RetryPolicy(initial_delay_sec=10, max_delay_sec=15).backoff(5) <= 15


def test_list_all_follows_page_tokens_with_a_bound() -> None:
    router = Router().on("GET", r"pageToken=t2", FakeResponse(200, {"items": [{"n": 2}, "junk"]}))
    router.on("GET", r"/things$", FakeResponse(200, {"items": [{"n": 1}], "nextPageToken": "t2"}))
    assert client(router).list_all("https://x/things", "items") == [{"n": 1}, {"n": 2}]
    endless = Router().on("GET", "/things", FakeResponse(200, {"items": [], "nextPageToken": "again"}))
    with pytest.raises(DeployError, match="more than 3 pages"):
        client(endless, max_pages=3).list_all("https://x/things?filter=a", "items")
    assert "filter=a&pageToken=again" in endless.calls[1][1]


def test_wait_operation_polls_with_backoff_until_done_error_or_deadline() -> None:
    clock = FakeClock()
    router = Router().on("GET", "/op1", FakeResponse(200, {"done": False}), FakeResponse(200, {"done": False}),
                         FakeResponse(200, {"done": True, "response": {"name": "r"}}))
    assert client(router, clock).wait_operation("https://x/op1", "Op", timeout_sec=60)["response"] == {"name": "r"}
    assert clock.sleeps == [5.0, 7.5]
    failing = Router().on("GET", "/op2", FakeResponse(200, {"done": True, "error": {"code": 9, "message": "boom"}}))
    with pytest.raises(DeployError, match="operation Op failed: .*boom"):
        client(failing).wait_operation("https://x/op2", "Op", timeout_sec=60)
    stuck = Router().on("GET", "/op3", FakeResponse(200, {"done": False}))
    with pytest.raises(DeployError, match="did not finish within 20s"):
        client(stuck).wait_operation("https://x/op3", "Op", timeout_sec=20)


def test_make_session_uses_adc_and_bills_the_project(monkeypatch: pytest.MonkeyPatch) -> None:
    import google.auth
    import google.auth.transport.requests as transport

    monkeypatch.setattr(google.auth, "default", lambda scopes: (("creds", tuple(scopes)), "p"))

    class Session:
        def __init__(self, credentials: Any) -> None:
            self.credentials, self.headers = credentials, {}

    monkeypatch.setattr(transport, "AuthorizedSession", Session)
    session = deploy.make_session("demo-project")
    assert session.credentials == ("creds", ("https://www.googleapis.com/auth/cloud-platform",))
    assert session.headers == {"X-Goog-User-Project": "demo-project"}


# ============================================================================================ config
def test_config_validation_and_derived_settings() -> None:
    cfg = config(model_location="global", agent_region="europe-west4")
    assert cfg.ingester_config().prefix == "inbox" and cfg.collection_path().endswith("/global/collections/"
                                                                                       "default_collection")
    settings = cfg.agent_settings(ENGINE)
    assert (settings.agent_engine_location, settings.sandbox_engine_name) == ("europe-west4", ENGINE)
    with pytest.raises(rag_ingester.ConfigError) as caught:
        config(engine_id="Bad Engine", agent_region="us", bucket_location="!", license_user="nobody",
               smoke_test_query=" ", smoke_test_timeout_sec=0)
    for fragment in ("engine id", "region", "bucket location", "--license-user", "--smoke-test-query", "timeouts"):
        assert fragment in str(caught.value)
    with pytest.raises(rag_ingester.ConfigError, match="bucket name"):
        DeployConfig(project_id="demo-project", bucket="Bad_Bucket")


def test_endpoints_follow_the_location() -> None:
    assert deploy.discovery_base("global") == DE
    assert deploy.discovery_base("eu") == "https://eu-discoveryengine.googleapis.com/v1alpha"
    assert deploy.aiplatform_base("us-central1") == AIP


# ============================================================================================ steps 1–5
def test_enable_apis_and_project_number() -> None:
    router = Router().on("POST", "services:batchEnable", FakeResponse(200, {"name": "operations/e1"}))
    router.on("GET", "operations/e1", FakeResponse(200, {"done": True}))
    router.on("GET", "/projects/demo-project$", FakeResponse(200, {"projectNumber": "123456789012"}))
    rest = client(router)
    deploy.enable_apis(rest, config())
    assert router.calls[0][2] == {"serviceIds": list(deploy.REQUIRED_APIS)}
    assert deploy.resolve_project_number(rest, config()) == "123456789012"
    with pytest.raises(DeployError, match="project number"):
        deploy.resolve_project_number(client(Router().on("GET", "projects", FakeResponse(200, {}))), config())


def test_bucket_is_reused_created_or_rejected_when_taken() -> None:
    reuse = Router().on("GET", "/b/rag-bucket$", FakeResponse(200, {"name": "rag-bucket"}))
    deploy.ensure_bucket(client(reuse), config())
    assert reuse.urls("POST") == []
    create = Router().on("GET", "/b/rag-bucket$", FakeResponse(404)).on("POST", r"/b\?project=", FakeResponse(200, {}))
    deploy.ensure_bucket(client(create), config())
    body = create.calls[1][2]
    assert body["iamConfiguration"] == {"uniformBucketLevelAccess": {"enabled": True},
                                        "publicAccessPrevention": "enforced"} and body["location"] == "US"
    taken = Router().on("GET", "/b/rag-bucket$", FakeResponse(404), FakeResponse(403)).on("POST", "/b", FakeResponse(409))
    with pytest.raises(DeployError, match="taken by another project"):
        deploy.ensure_bucket(client(taken), config())
    raced = Router().on("GET", "/b/rag-bucket$", FakeResponse(404), FakeResponse(200, {})).on("POST", "/b",
                                                                                             FakeResponse(409))
    deploy.ensure_bucket(client(raced), config())


def test_data_store_and_engine_are_created_once() -> None:
    router = Router().on("POST", r"dataStores\?dataStoreId=", FakeResponse(200, {"name": "projects/p/operations/ds"}))
    router.on("GET", "operations/ds", FakeResponse(200, {"done": True}))
    router.on("POST", r"engines\?engineId=", FakeResponse(409, text="exists"))
    rest = client(router)
    assert deploy.ensure_data_store(rest, config()).endswith("/dataStores/prd-unstructured-docs-store")
    spec = router.calls[0][2]["documentProcessingConfig"]
    assert spec["chunkingConfig"]["layoutBasedChunkingConfig"]["includeAncestorHeadings"] is True
    assert deploy.ensure_search_engine(rest, config()).endswith("/engines/prd-enterprise-app")
    assert router.urls("GET") == [f"{DE}/projects/p/operations/ds"]


def test_optional_license_reuses_or_provisions() -> None:
    existing = Router().on("GET", "userStores/default_user_store$", FakeResponse(200, {"name": "us/1"}))
    deploy.ensure_ge_license(client(existing), config(provision_license=True))
    assert existing.urls("POST") == []
    fresh = Router().on("GET", "userStores/default_user_store$", FakeResponse(404))
    fresh.on("POST", "licenseConfigs$", FakeResponse(200, {"name": "lc/1"}))
    fresh.on("POST", r"userStores\?userStoreId", FakeResponse(409))
    fresh.on("POST", "batchUpdateUserLicenses$", FakeResponse(200, {}))
    deploy.ensure_ge_license(client(fresh), config(license_user="pm@example.com"))
    assigned = fresh.calls[-1][2]["inlineSource"]["userLicenses"][0]
    assert assigned == {"userPrincipal": "pm@example.com", "licenseConfig": "lc/1", "licenseAssignmentState": "ASSIGNED"}
    nameless = Router().on("GET", "userStores", FakeResponse(404)).on("POST", "licenseConfigs", FakeResponse(200, {}))
    with pytest.raises(DeployError, match="no license config name"):
        deploy.ensure_ge_license(client(nameless), config())


def test_ingestion_problems_are_reported_without_aborting(caplog: pytest.LogCaptureFixture) -> None:
    calls: list[Any] = []

    def ingest(cfg: rag_ingester.IngesterConfig, force_reprocess: bool) -> rag_ingester.ScanReport:
        calls.append((cfg.prefix, force_reprocess))
        return rag_ingester.ScanReport(processed_sources=["a"], failed_sources=[{"source": "b", "error": "x"}])

    result = deploy.run_ingestion(config(force_watcher=True), ingest)
    assert calls == [("inbox", True)] and result["changed_sources_count"] == 1 and result["ok"] is False
    assert "Ingestion finished with problems" in caplog.text
    assert deploy.run_ingestion(config(skip_ingest=True), ingest) == {"skipped": True} and len(calls) == 1


# ============================================================================================ IAM
def test_add_unconditional_members_never_touches_conditional_bindings() -> None:
    policy: dict[str, Any] = {"bindings": [
        {"role": "roles/aiplatform.user", "members": ["user:a"], "condition": {"expression": "request.time < x"}},
        {"role": "roles/discoveryengine.viewer", "members": ["user:b"]}]}
    assert deploy.add_unconditional_members(policy, deploy.SERVICE_AGENT_ROLES, "serviceAccount:sa")
    assert policy["bindings"][0]["members"] == ["user:a"]
    assert policy["bindings"][1]["members"] == ["user:b", "serviceAccount:sa"]
    assert policy["bindings"][2] == {"role": "roles/aiplatform.user", "members": ["serviceAccount:sa"]}
    assert not deploy.add_unconditional_members(policy, deploy.SERVICE_AGENT_ROLES, "serviceAccount:sa")


def test_grant_uses_policy_v3_and_retries_etag_conflicts() -> None:
    clock = FakeClock()
    router = Router().on("POST", ":getIamPolicy$", FakeResponse(200, {"bindings": [], "etag": "e1"}))
    router.on("POST", ":setIamPolicy$", FakeResponse(409, text="etag mismatch"), FakeResponse(200, {"etag": "e2"}))
    assert deploy.grant_service_agent_roles(client(router, clock), config(), "123456789012")
    assert router.calls[0][2] == {"options": {"requestedPolicyVersion": 3}}
    sent = router.calls[-1][2]["policy"]
    assert sent["version"] == 3 and sent["etag"] == "e1"
    assert {"role": "roles/aiplatform.user",
            "members": ["serviceAccount:service-123456789012@gcp-sa-aiplatform-re.iam.gserviceaccount.com"]} \
        in sent["bindings"]
    assert clock.sleeps == [2.0]


def test_grant_reports_missing_service_agent_and_rejects_other_errors() -> None:
    member = "serviceAccount:service-123456789012@gcp-sa-aiplatform-re.iam.gserviceaccount.com"
    present = Router().on("POST", ":getIamPolicy$", FakeResponse(200, {"bindings": [
        {"role": role, "members": [member]} for role in deploy.SERVICE_AGENT_ROLES]}))
    assert deploy.grant_service_agent_roles(client(present), config(), "123456789012")
    assert present.urls("POST") == [f"{deploy.RESOURCE_MANAGER}/projects/demo-project:getIamPolicy"]
    missing = Router().on("POST", ":getIamPolicy$", FakeResponse(200, {})).on(
        "POST", ":setIamPolicy$", FakeResponse(400, text="Service account service-1@x does not exist."))
    assert deploy.grant_service_agent_roles(client(missing), config(), "123456789012") is False
    invalid = Router().on("POST", ":getIamPolicy$", FakeResponse(200, {})).on(
        "POST", ":setIamPolicy$", FakeResponse(400, text="Policy members must be of the form"))
    with pytest.raises(DeployError, match="rejected"):
        deploy.grant_service_agent_roles(client(invalid), config(), "123456789012")
    busy = Router().on("POST", ":getIamPolicy$", FakeResponse(200, {})).on("POST", ":setIamPolicy$", FakeResponse(412))
    with pytest.raises(DeployError, match="repeated etag conflicts"):
        deploy.grant_service_agent_roles(client(busy), config(), "123456789012", attempts=2)


# ============================================================================================ archive & engine
def test_source_archive_is_deterministic_and_complete() -> None:
    first, second = deploy.build_source_archive(), deploy.build_source_archive()
    assert first == second and first[4:8] == b"\x00\x00\x00\x00"  # gzip header MTIME is zero
    with tarfile.open(fileobj=io.BytesIO(first), mode="r:gz") as tar:
        members = tar.getmembers()
        assert [m.name for m in members] == ["adk_agent.py", "requirements.txt"]
        assert all((m.mtime, m.uid, m.gid, m.mode) == (0, 0, 0, 0o644) for m in members)
        package = resources.files("pm_agent.prd_rag")
        assert tar.extractfile("adk_agent.py").read() == package.joinpath("adk_agent.py").read_bytes()  # type: ignore[union-attr]
        requirements = tar.extractfile("requirements.txt").read().decode()  # type: ignore[union-attr]
    assert "google-adk[antigravity,gcp]==2.15.0" in requirements


def test_fingerprint_tracks_source_and_configuration() -> None:
    env = deploy.agent_env(config())
    base = deploy.source_fingerprint(b"archive", env)
    assert base == deploy.source_fingerprint(b"archive", dict(reversed(list(env.items()))))
    assert base != deploy.source_fingerprint(b"archive2", env)
    assert base != deploy.source_fingerprint(b"archive", {**env, "MODEL_ID": "other"})
    engine = {"spec": {"deploymentSpec": {"env": [{"name": "X", "value": "1"},
                                                  {"name": deploy.FINGERPRINT_ENV, "value": base}]}}}
    assert deploy.deployed_fingerprint(engine) == base and deploy.deployed_fingerprint({}) == ""


def engine_router(existing: list[dict[str, Any]], *, current_fp: str = "", create_response: Any = None) -> Router:
    router = Router().on("GET", r"/reasoningEngines$", FakeResponse(200, {"reasoningEngines": existing}))
    router.on("POST", r"/reasoningEngines$", FakeResponse(200, {"name": f"{ENGINE[:-3]}/operations/c1"}))
    router.on("PATCH", r"updateMask=spec$", FakeResponse(200, {"name": f"{ENGINE}/operations/u1"}))
    router.on("GET", "/operations/c1$", FakeResponse(200, {"done": True, "response": create_response
                                                         if create_response is not None else {"name": ENGINE}}))
    router.on("GET", "/operations/u1$", FakeResponse(200, {"done": True}))
    router.on("GET", f"{ENGINE}$", FakeResponse(200, {"name": ENGINE, "spec": {"deploymentSpec": {"env": [
        {"name": deploy.FINGERPRINT_ENV, "value": current_fp}]}}}))
    return router


def test_reasoning_engine_create_path_is_not_retried_and_carries_the_fingerprint() -> None:
    router = engine_router([])
    env = deploy.agent_env(config())
    assert deploy.deploy_reasoning_engine(client(router), config(), b"tarball", env) == (ENGINE, True)
    payload = next(body for method, url, body in router.calls if method == "POST")
    python_spec = payload["spec"]["sourceCodeSpec"]["pythonSpec"]
    assert python_spec == {"version": "3.12", "entrypointModule": "adk_agent", "entrypointObject": "app",
                           "requirementsFile": "requirements.txt"}
    names = [item["name"] for item in payload["spec"]["deploymentSpec"]["env"]]
    assert deploy.FINGERPRINT_ENV in names and "SANDBOX_ENGINE_NAME" not in names
    nameless = engine_router([], create_response={})
    with pytest.raises(DeployError, match="without a resource name"):
        deploy.deploy_reasoning_engine(client(nameless), config(), b"tarball", env)


def test_reasoning_engine_update_is_skipped_when_unchanged_unless_forced() -> None:
    env = deploy.agent_env(config())
    fingerprint = deploy.source_fingerprint(b"tarball", env)
    existing = [{"name": ENGINE, "displayName": "prd-hybrid-multimodal-adk-agent"}]
    same = engine_router(existing, current_fp=fingerprint)
    assert deploy.deploy_reasoning_engine(client(same), config(), b"tarball", env) == (ENGINE, False)
    assert same.urls("PATCH") == []
    forced = engine_router(existing, current_fp=fingerprint)
    assert deploy.deploy_reasoning_engine(client(forced), config(force_agent_update=True), b"tarball", env)[1]
    changed = engine_router(existing * 2, current_fp="stale")
    assert deploy.deploy_reasoning_engine(client(changed), config(), b"tarball", env) == (ENGINE, True)
    patch = next(body for method, url, body in changed.calls if method == "PATCH")
    assert {"name": "SANDBOX_ENGINE_NAME", "value": ENGINE} in patch["spec"]["deploymentSpec"]["env"]


# ============================================================================================ steps 7–9
class FakeSandboxManager:
    def __init__(self, settings: Any, result: dict[str, Any] | None = None) -> None:
        self.settings = settings
        self.result = result or {"status": "ok", "stdout": "Linux\n/workspace\n", "sandbox_name": f"{ENGINE}/sbx/1"}

    def execute(self, command: str, **kwargs: Any) -> dict[str, Any]:
        assert command == "uname -s && pwd" and kwargs["session_id"] == "default"
        return self.result


def test_sandbox_check_uses_the_agents_manager() -> None:
    assert deploy.ensure_sandbox(config(), ENGINE, FakeSandboxManager) == f"{ENGINE}/sbx/1"
    with pytest.raises(DeployError, match="sandbox check failed"):
        deploy.ensure_sandbox(config(), ENGINE, lambda settings: FakeSandboxManager(settings, {"status": "failed"}))


def test_gemini_enterprise_registration_updates_or_creates() -> None:
    agents = f"{DE}/projects/demo-project/locations/global/collections/default_collection/engines/prd-enterprise-app/" \
             "assistants/default_assistant/agents"
    existing = Router().on("GET", "/agents$", FakeResponse(200, {"agents": [
        {"name": "projects/p/agents/9", "displayName": deploy.GE_AGENT_DISPLAY_NAME}]}))
    existing.on("PATCH", "updateMask=", FakeResponse(200, {"name": "projects/p/agents/9"}))
    assert deploy.register_ge_agent(client(existing), config(), "123456789012", ENGINE) == "projects/p/agents/9"
    body = existing.calls[-1][2]
    assert body["adkAgentDefinition"]["provisionedReasoningEngine"]["reasoningEngine"] == \
        "projects/demo-project/locations/us-central1/reasoningEngines/42"
    assert body["dataStoreSpecs"]["specs"][0]["dataStore"].startswith("projects/123456789012/locations/global/")
    created = Router().on("GET", "/agents$", FakeResponse(200, {})).on("POST", "/agents$", FakeResponse(200, {"name": "a/1"}))
    assert deploy.register_ge_agent(client(created), config(), "1", ENGINE) == "a/1"
    assert created.urls("POST") == [agents]
    nameless = Router().on("GET", "/agents$", FakeResponse(200, {})).on("POST", "/agents$", FakeResponse(200, {}))
    with pytest.raises(DeployError, match="no resource name"):
        deploy.register_ge_agent(client(nameless), config(), "1", ENGINE)


def test_parse_stream_query_collects_text_and_problems() -> None:
    body = "\n".join([json.dumps({"content": {"parts": [{"text": "Approval code "}, {"function_call": {}}]}}),
                      "data: " + json.dumps({"content": {"parts": [{"text": "APR-7731"}]}}), "", "not json", "[1]",
                      json.dumps({"code": 500, "message": "tool failed"}), json.dumps({"content": "odd"})])
    answer, problems = deploy.parse_stream_query(body)
    assert answer == "Approval code APR-7731"
    assert problems == ["non-JSON line: not json", json.dumps({"code": 500, "message": "tool failed"})]


def test_smoke_test_retries_cold_starts_and_fails_on_empty_answers() -> None:
    url = f"{AIP}/{ENGINE}:streamQuery"
    ok_body = json.dumps({"content": {"parts": [{"text": "limit is $500"}]}})
    router = Router().on("POST", ":streamQuery$", FakeResponse(503), FakeResponse(200, text=ok_body))
    sleeps: list[float] = []
    assert deploy.smoke_test(router, config(), ENGINE, sleep=sleeps.append) == "limit is $500"
    assert router.urls("POST") == [url, url] and sleeps == [10.0]
    assert router.calls[0][2]["input"]["message"] == deploy.DEFAULT_SMOKE_QUERY
    empty = Router().on("POST", ":streamQuery$", FakeResponse(200, text=json.dumps({"error": {"message": "x"}})))
    with pytest.raises(DeployError, match="no answer"):
        deploy.smoke_test(empty, config(), ENGINE)
    denied = Router().on("POST", ":streamQuery$", FakeResponse(403, text="denied"))
    with pytest.raises(DeployError, match="HTTP 403"):
        deploy.smoke_test(denied, config(), ENGINE)


def test_web_app_url() -> None:
    router = Router().on("GET", "widgetConfigs/default_search_widget_config$", FakeResponse(200, {"configId": "cid-1"}))
    assert deploy.web_app_url(client(router), config(), "projects/p/agents/777") == \
        "https://vertexaisearch.cloud.google.com/home/cid/cid-1/r/agent/777"
    missing = Router().on("GET", "widgetConfigs", FakeResponse(404))
    assert deploy.web_app_url(client(missing), config(), "a/1") == ""


# ============================================================================================ end to end
def full_router(*, service_agent_exists: bool = False) -> Router:
    router = Router()
    router.on("POST", "services:batchEnable", FakeResponse(200, {"name": "operations/e1"}))
    router.on("GET", "serviceusage.*operations/e1$", FakeResponse(200, {"done": True}))
    router.on("GET", "cloudresourcemanager.*/projects/demo-project$", FakeResponse(200, {"projectNumber": "123456789012"}))
    router.on("GET", "/b/rag-bucket$", FakeResponse(200, {"name": "rag-bucket"}))
    router.on("POST", r"dataStores\?dataStoreId=", FakeResponse(409))
    router.on("POST", r"engines\?engineId=", FakeResponse(409))
    router.on("POST", ":getIamPolicy$", FakeResponse(200, {"bindings": []}))
    missing = FakeResponse(400, text="Service account does not exist")
    set_replies = [FakeResponse(200, {})] if service_agent_exists else [missing, FakeResponse(200, {})]
    router.on("POST", ":setIamPolicy$", *set_replies)
    for method, pattern, reply in engine_router([]).rules:
        router.on(method, pattern.pattern, *reply)
    router.on("GET", "/agents$", FakeResponse(200, {}))
    router.on("POST", "/agents$", FakeResponse(200, {"name": "projects/p/agents/777"}))
    router.on("POST", ":streamQuery$", FakeResponse(200, text=json.dumps({"content": {"parts": [{"text": "ok"}]}})))
    router.on("GET", "widgetConfigs", FakeResponse(200, {"configId": "cid-1"}))
    return router


def fake_ingest(cfg: rag_ingester.IngesterConfig, force_reprocess: bool) -> rag_ingester.ScanReport:
    del cfg, force_reprocess
    return rag_ingester.ScanReport(processed_sources=["inbox/a.pdf"], imported_uris=["gs://rag-bucket/inbox/a.pdf"])


def test_run_executes_all_steps_and_grants_after_first_engine(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=deploy.LOG.name)
    router = full_router()
    summary = deploy.run(config(), client(router), router, ingest=fake_ingest, sandbox_factory=FakeSandboxManager)
    assert summary.project_number == "123456789012" and summary.reasoning_engine == ENGINE
    assert summary.reasoning_engine_rebuilt and summary.sandbox == f"{ENGINE}/sbx/1"
    assert summary.ge_agent == "projects/p/agents/777" and summary.smoke_test_answer_chars == 2
    assert summary.web_app_url.endswith("/cid/cid-1/r/agent/777") and summary.ingestion["ok"] is True
    set_calls = [url for url in router.urls("POST") if url.endswith(":setIamPolicy")]
    assert len(set_calls) == 2 and "STEP 9" in caplog.text


def test_run_honours_skips_and_fails_if_the_service_agent_never_appears() -> None:
    router = full_router(service_agent_exists=True)
    summary = deploy.run(config(skip_ingest=True, skip_smoke_test=True), client(router), router,
                         ingest=fake_ingest, sandbox_factory=FakeSandboxManager)
    assert summary.ingestion == {"skipped": True} and summary.smoke_test_answer_chars == 0
    assert not any(url.endswith(":streamQuery") for url in router.urls("POST"))
    never = full_router()
    never.rules = [rule for rule in never.rules if rule[1].pattern != ":setIamPolicy$"]
    never.on("POST", ":setIamPolicy$", FakeResponse(400, text="Service account does not exist"))
    with pytest.raises(DeployError, match="still does not exist"):
        deploy.run(config(), client(never), never, ingest=fake_ingest, sandbox_factory=FakeSandboxManager)


# ============================================================================================ CLI
def test_cli_usage_errors() -> None:
    assert deploy.main([], environ={}) == deploy.EXIT_USAGE
    assert deploy.main(["--project-id", "demo-project", "--bucket", "Bad_Bucket"], environ={}) == 2
    assert deploy.main(["--project-id", "demo-project", "--bucket", "rag-bucket"],
                       environ={"GOOGLE_API_KEY": "k"}) == 2


def test_cli_success_and_failures(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    seen: dict[str, Any] = {}
    monkeypatch.setattr(deploy, "make_session", lambda project: SimpleNamespace(project=project))

    def fake_run(cfg: DeployConfig, rest: RestClient, session: Any) -> deploy.DeploySummary:
        seen.update(cfg=cfg, session=session)
        return deploy.DeploySummary(project_number="1", reasoning_engine=ENGINE)

    monkeypatch.setattr(deploy, "run", fake_run)
    env = {"GOOGLE_CLOUD_PROJECT": "demo-project", "RAG_BUCKET_NAME": "gs://rag-bucket/inbox"}
    argv = ["--skip-smoke-test", "--force-agent-update", "--model-location", "global", "--location", "eu"]
    assert deploy.main(argv, environ=env) == deploy.EXIT_OK
    assert json.loads(capsys.readouterr().out)["reasoning_engine"] == ENGINE
    cfg = seen["cfg"]
    assert (cfg.bucket, cfg.bucket_prefix, cfg.skip_smoke_test, cfg.force_agent_update, cfg.ge_location) == (
        "rag-bucket", "inbox", True, True, "eu") and seen["session"].project == "demo-project"

    def failing_run(*args: Any) -> None:
        raise DeployError("step 3 failed")

    monkeypatch.setattr(deploy, "run", failing_run)
    assert deploy.main([], environ=env) == deploy.EXIT_FAILED

    def broken_session(project: str) -> None:
        raise RuntimeError(f"no ADC for {project}")

    monkeypatch.setattr(deploy, "make_session", broken_session)
    assert deploy.main([], environ=env) == deploy.EXIT_FAILED
    assert capsys.readouterr().out == ""
