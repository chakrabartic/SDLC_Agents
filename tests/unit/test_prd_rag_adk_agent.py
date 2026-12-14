"""``pm_agent.prd_rag.adk_agent``: settings, session-scoped sandboxes, the sandbox tool and the agent wiring.

The Agent Platform client is a fake that records calls; ``google.antigravity`` (optional extra) is replaced by fake
modules so the root-agent wiring (policies, tools, workspace) is checked without the SDK being installed.
"""
from __future__ import annotations

import ast
import sys
import threading
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

import pm_agent.prd_rag as prd_rag
from pm_agent.prd_rag import adk_agent
from pm_agent.prd_rag.adk_agent import AgentConfigError, AgentSettings, SandboxError, ShellSandboxManager

ENGINE = "projects/123456789012/locations/us-central1/reasoningEngines/42"


class ApiError(Exception):
    def __init__(self, code: int) -> None:
        super().__init__(f"HTTP {code}")
        self.code = code


# ============================================================================================ fakes
class FakeTemplates:
    def __init__(self) -> None:
        self.items: dict[str, SimpleNamespace] = {}
        self.created: list[dict[str, Any]] = []
        self.create_state = "ACTIVE"
        self.get_error: Exception | None = None

    def list(self, *, name: str) -> list[SimpleNamespace]:
        return [t for key, t in self.items.items() if key.startswith(name)]

    def get(self, *, name: str) -> SimpleNamespace:
        if self.get_error is not None:
            raise self.get_error
        if name not in self.items:
            raise ApiError(404)
        return self.items[name]

    def create(self, *, name: str, display_name: str, poll_interval_seconds: float,
               config: dict[str, Any]) -> SimpleNamespace:
        assert poll_interval_seconds >= 1.0
        self.created.append({"display_name": display_name, **config})
        template = SimpleNamespace(name=f"{name}/sandboxEnvironmentTemplates/t{len(self.created)}",
                                   display_name=display_name, state=self.create_state)
        self.items[template.name] = template
        return SimpleNamespace(response=template, error=None)


class FakeSandboxes:
    def __init__(self) -> None:
        self.templates = FakeTemplates()
        self.items: dict[str, SimpleNamespace] = {}
        self.created: list[dict[str, Any]] = []
        self.resumed: list[str] = []
        self.executed: list[tuple[str, str, str, int]] = []
        self.get_error: Exception | None = None
        self.exec_errors: list[Exception] = []
        self.create_delay = 0.0
        self.create_name: str | None = None

    def add(self, display_name: str, state: str) -> str:
        name = f"{ENGINE}/sandboxEnvironments/pre{len(self.items)}"
        self.items[name] = SimpleNamespace(name=name, display_name=display_name, state=state)
        return name

    def list(self, *, name: str) -> list[SimpleNamespace]:
        return [s for key, s in self.items.items() if key.startswith(name)]

    def get(self, *, name: str) -> SimpleNamespace:
        if self.get_error is not None:
            raise self.get_error
        if name not in self.items:
            raise ApiError(404)
        return self.items[name]

    def create(self, *, name: str, poll_interval_seconds: float, config: dict[str, Any]) -> SimpleNamespace:
        time.sleep(self.create_delay)
        self.created.append(config)
        new = self.create_name if self.create_name is not None else f"{name}/sandboxEnvironments/s{len(self.created)}"
        if new:
            self.items[new] = SimpleNamespace(name=new, display_name=config["display_name"], state="STATE_RUNNING")
        return SimpleNamespace(response=SimpleNamespace(name=new), error="quota exceeded" if not new else None)

    def resume(self, *, name: str, poll_interval_seconds: float) -> None:
        self.resumed.append(name)
        self.items[name].state = "STATE_RUNNING"

    def execute_bash(self, *, name: str, command: str, cwd: str, timeout: int) -> dict[str, Any]:
        self.executed.append((name, command, cwd, timeout))
        if self.exec_errors:
            raise self.exec_errors.pop(0)
        return {"stdout": "Linux\n/workspace\n", "stderr": "", "returncode": 0, "duration_ms": 12}


class FakeRuntimes:
    def __init__(self, items: list[Any] | None = None, created_name: str = f"{ENGINE[:-2]}99") -> None:
        self.items = items or []
        self.created: list[dict[str, Any]] = []
        self.created_name = created_name

    def list(self) -> list[Any]:
        return self.items

    def create(self, *, config: dict[str, Any]) -> SimpleNamespace:
        self.created.append(config)
        return SimpleNamespace(api_resource=SimpleNamespace(name=self.created_name))


class FakePlatform:
    def __init__(self, runtimes: FakeRuntimes | None = None) -> None:
        self.runtimes = runtimes or FakeRuntimes()
        self.sandboxes = FakeSandboxes()


def settings(**overrides: Any) -> AgentSettings:
    return AgentSettings(project_id="demo-project", **{"sandbox_engine_name": ENGINE, **overrides})


def manager(platform: FakePlatform | None = None, **overrides: Any) -> tuple[ShellSandboxManager, FakePlatform]:
    platform = platform or FakePlatform()
    return ShellSandboxManager(settings(**overrides), lambda: platform), platform


# ============================================================================================ settings
def test_settings_from_env_and_defaults() -> None:
    env = {"GOOGLE_CLOUD_PROJECT": "demo-project", "MODEL_LOCATION": "global", "DATA_STORE_ID": "store-1",
           "ANTIGRAVITY_WORKSPACE": "/srv/ws/", "SANDBOX_TTL": "600s"}
    loaded = AgentSettings.from_env(env)
    assert (loaded.project_id, loaded.data_store_id, loaded.sandbox_ttl) == ("demo-project", "store-1", "600s")
    assert loaded.save_dir == "/srv/ws-state" and loaded.sandbox_engine_name == ""
    assert loaded.data_store == "projects/demo-project/locations/global/collections/default_collection/dataStores/store-1"
    assert AgentSettings.from_env({"GCP_PROJECT_ID": "123456789012", "GOOGLE_CLOUD_PROJECT": "ignored-x"}).project_id \
        == "123456789012"


def test_settings_engine_name_sources() -> None:
    assert AgentSettings.from_env({"GCP_PROJECT_ID": "demo-project", "SANDBOX_ENGINE_NAME": ENGINE}) \
        .sandbox_engine_name == ENGINE
    assert AgentSettings.from_env({"GCP_PROJECT_ID": "demo-project", "AGENT_ENGINE_RESOURCE_NAME": ENGINE}) \
        .sandbox_engine_name == ENGINE
    assert AgentSettings.from_env({"GCP_PROJECT_ID": "demo-project", "AGENT_ENGINE_RESOURCE_NAME": "engine-7"}) \
        .sandbox_engine_name == ""


@pytest.mark.parametrize(("overrides", "fragment"), [
    ({"project_id": ""}, "GCP_PROJECT_ID"), ({"project_id": "<PROJECT_ID>"}, "GCP_PROJECT_ID"),
    ({"model_id": "bad model"}, "MODEL_ID"), ({"model_location": "Global"}, "MODEL_LOCATION"),
    ({"agent_engine_location": ""}, "AGENT_ENGINE_LOCATION"), ({"data_store_id": "Bad"}, "DATA_STORE_ID"),
    ({"data_store_location": "x y"}, "DATA_STORE_LOCATION"), ({"workspace_dir": "rel/ws"}, "absolute"),
    ({"save_dir": "rel"}, "ANTIGRAVITY_SAVE_DIR"), ({"save_dir": "/tmp/prd_workspace/.state"}, "inside the workspace"),
    ({"save_dir": "/tmp/prd_workspace"}, "inside the workspace"), ({"sandbox_ttl": "1h"}, "SANDBOX_TTL"),
    ({"sandbox_engine_name": "engine-7"}, "SANDBOX_ENGINE_NAME"),
])
def test_settings_validation(overrides: dict[str, str], fragment: str) -> None:
    values = {"project_id": "demo-project", **overrides}
    with pytest.raises(AgentConfigError, match=fragment):
        AgentSettings(**values)


def test_defaults_match_the_package_defaults() -> None:
    for name in ("DEFAULT_MODEL", "DEFAULT_DATA_STORE_ID", "DEFAULT_GE_LOCATION", "DEFAULT_AGENT_REGION"):
        assert getattr(adk_agent, name) == getattr(prd_rag, name), name


def test_module_is_self_contained_for_single_file_deployment() -> None:
    """The archive ships adk_agent.py alone: module-level imports are stdlib only and nothing imports pm_agent."""
    tree = ast.parse(Path(adk_agent.__file__).read_text(encoding="utf-8"))
    every_import = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    every_import |= {node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    assert not any(name.startswith("pm_agent") for name in every_import)
    top_level = {alias.name.split(".")[0] for node in tree.body if isinstance(node, ast.Import) for alias in node.names}
    top_level |= {(node.module or "").split(".")[0] for node in tree.body if isinstance(node, ast.ImportFrom)}
    assert top_level <= set(sys.stdlib_module_names) | {"__future__"}, top_level


# ============================================================================================ sessions & results
def test_session_keys_are_collision_free_and_safe() -> None:
    assert adk_agent.session_key(None) == adk_agent.session_key("  ") == adk_agent.session_key("default") == "default"
    first = adk_agent.session_key("projects/x/sessions/1234567890-abcdefghij-ALPHA")
    second = adk_agent.session_key("projects/x/sessions/1234567890-abcdefghij-BRAVO")
    assert first != second and first == adk_agent.session_key("projects/x/sessions/1234567890-abcdefghij-ALPHA")
    assert all(ch.isalnum() or ch == "-" for ch in first) and len(first) <= 27 and first == first.lower()
    assert adk_agent.sandbox_display_name("default") == "prd-shell-sandbox"
    assert adk_agent.sandbox_display_name(first) == f"prd-shell-sandbox-{first}"
    assert adk_agent.session_key("!!!").startswith("s-")


def test_normalize_result_bounds_output_and_reports_status() -> None:
    ok = adk_agent.normalize_result({"stdout": "hi", "stderr": "", "returncode": 0, "duration_ms": 5}, "sbx")
    assert ok == {"status": "ok", "stdout": "hi", "stderr": "", "returncode": 0, "duration_ms": 5,
                  "truncated": False, "sandbox_name": "sbx"}
    failed = adk_agent.normalize_result(SimpleNamespace(stdout="x" * 25_000, stderr=None, returncode=2,
                                                        duration_ms=None), "sbx")
    assert failed["status"] == "failed" and failed["truncated"] and failed["duration_ms"] == 0
    assert failed["stdout"].endswith("[truncated 5000 characters]")
    assert adk_agent.normalize_result({}, "sbx")["status"] == "unknown"


def test_lazy_holder_builds_once_across_threads() -> None:
    built: list[int] = []

    def factory() -> object:
        time.sleep(0.01)
        built.append(1)
        return object()

    holder = adk_agent._Lazy(factory)
    results: list[object] = []
    threads = [threading.Thread(target=lambda: results.append(holder.get())) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(built) == 1 and len({id(item) for item in results}) == 1
    holder.set(None)
    holder.get()
    assert len(built) == 2


# ============================================================================================ sandbox manager
def test_first_command_creates_template_and_sandbox_then_reuses_them() -> None:
    mgr, platform = manager()
    first = mgr.execute("uname -s", timeout=30)
    assert first["status"] == "ok" and first["sandbox_name"].endswith("/sandboxEnvironments/s1")
    assert platform.sandboxes.templates.created[0]["default_container_environment"] == {
        "default_container_category": "DEFAULT_CONTAINER_CATEGORY_SHELL_SANDBOX"}
    created = platform.sandboxes.created[0]
    assert (created["display_name"], created["ttl"], created["wait_for_completion"]) == ("prd-shell-sandbox", "3600s",
                                                                                         True)
    assert mgr.execute("pwd")["sandbox_name"] == first["sandbox_name"]
    assert len(platform.sandboxes.created) == 1 and len(platform.sandboxes.templates.created) == 1
    assert platform.sandboxes.executed[0] == (first["sandbox_name"], "uname -s", "/workspace", 30)


def test_existing_sandboxes_and_templates_are_reused_or_resumed() -> None:
    platform = FakePlatform()
    paused = platform.sandboxes.add("prd-shell-sandbox", "STATE_PAUSED")
    platform.sandboxes.add("prd-shell-sandbox", "STATE_TERMINATED")
    mgr, _ = manager(platform)
    assert mgr.sandbox_for("default")[1] == paused and platform.sandboxes.resumed == [paused]
    platform.sandboxes.templates.items[f"{ENGINE}/sandboxEnvironmentTemplates/old"] = SimpleNamespace(
        name=f"{ENGINE}/sandboxEnvironmentTemplates/old", display_name="prd-shell-sandbox-template", state="ACTIVE")
    assert mgr.template_name(ENGINE).endswith("/old") and not platform.sandboxes.templates.created
    assert mgr.template_name(ENGINE).endswith("/old")  # cached and still ACTIVE


def test_gone_sandboxes_are_replaced_but_other_errors_propagate() -> None:
    mgr, platform = manager()
    name = mgr.sandbox_for("s1")[1]
    del platform.sandboxes.items[name]  # TTL expired
    assert mgr.sandbox_for("s1")[1] != name
    current = mgr.sandbox_for("s1")[1]
    platform.sandboxes.items[current].state = "STATE_TERMINATED"
    assert mgr.sandbox_for("s1")[1] != current
    platform.sandboxes.get_error = ApiError(503)
    with pytest.raises(ApiError):
        mgr.sandbox_for("s1")


def test_execute_recreates_a_sandbox_that_vanished_mid_call() -> None:
    mgr, platform = manager()
    first = mgr.execute("true")["sandbox_name"]
    del platform.sandboxes.items[first]  # expired between the lookup and the call
    platform.sandboxes.exec_errors = [ApiError(404)]
    result = mgr.execute("echo again")
    assert result["status"] == "ok" and len(platform.sandboxes.created) == 2 and result["sandbox_name"] != first
    platform.sandboxes.exec_errors = [ApiError(500)]
    with pytest.raises(ApiError):
        mgr.execute("echo boom")


def test_sessions_get_separate_sandboxes_and_concurrent_calls_create_one() -> None:
    mgr, platform = manager()
    platform.sandboxes.create_delay = 0.05
    names: list[str] = []
    threads = [threading.Thread(target=lambda: names.append(mgr.sandbox_for("team-a")[1])) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(set(names)) == 1 and len(platform.sandboxes.created) == 1
    other = mgr.sandbox_for("team-b")[1]
    assert other != names[0] and platform.sandboxes.created[1]["display_name"].startswith("prd-shell-sandbox-team-b-")


def test_engine_resolution_prefers_the_deployed_engine_then_creates_a_host() -> None:
    host = SimpleNamespace(api_resource=SimpleNamespace(name="projects/p/locations/l/reasoningEngines/host",
                                                        display_name="prd-agent-sandbox-host"))
    agent = SimpleNamespace(name="projects/p/locations/l/reasoningEngines/agent",
                            display_name="prd-hybrid-multimodal-adk-agent")
    other = SimpleNamespace(api_resource=SimpleNamespace(name="projects/p/locations/l/reasoningEngines/x",
                                                         display_name="unrelated"))
    mgr, _ = manager(FakePlatform(FakeRuntimes([other, host, agent])), sandbox_engine_name="")
    assert mgr.engine_name().endswith("/agent")
    mgr, _ = manager(FakePlatform(FakeRuntimes([host])), sandbox_engine_name="")
    assert mgr.engine_name().endswith("/host")
    runtimes = FakeRuntimes([other])
    mgr, _ = manager(FakePlatform(runtimes), sandbox_engine_name="")
    assert mgr.engine_name() == runtimes.created_name and runtimes.created == [{"display_name": "prd-agent-sandbox-host"}]
    mgr, _ = manager(FakePlatform(FakeRuntimes([], created_name="")), sandbox_engine_name="")
    with pytest.raises(SandboxError, match="no resource name"):
        mgr.engine_name()


def test_template_and_sandbox_creation_failures_are_explicit() -> None:
    mgr, platform = manager()
    platform.sandboxes.templates.create_state = "FAILED"
    with pytest.raises(SandboxError, match="did not become ACTIVE"):
        mgr.sandbox_for("default")
    mgr, platform = manager()
    platform.sandboxes.create_name = ""
    with pytest.raises(SandboxError, match="quota exceeded"):
        mgr.sandbox_for("default")


def test_cached_template_lookup_handles_deletion_and_errors() -> None:
    mgr, platform = manager()
    first = mgr.template_name(ENGINE)
    del platform.sandboxes.templates.items[first]
    second = mgr.template_name(ENGINE)
    assert second != first and len(platform.sandboxes.templates.created) == 2
    platform.sandboxes.templates.get_error = ApiError(403)
    with pytest.raises(ApiError):
        mgr.template_name(ENGINE)


def test_platform_client_is_built_from_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    import agentplatform

    monkeypatch.setattr(agentplatform, "Client", lambda **kwargs: kwargs)
    mgr = ShellSandboxManager(settings(agent_engine_location="europe-west4"))
    assert mgr.client() == {"project": "demo-project", "location": "europe-west4"}
    assert mgr.client() is mgr.client()


# ============================================================================================ the tool
class RecordingManager:
    def __init__(self, error: Exception | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.error = error

    def execute(self, command: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"command": command, **kwargs})
        if self.error is not None:
            raise self.error
        return {"status": "ok"}


@pytest.fixture
def recording(request: pytest.FixtureRequest) -> Any:
    recorder = RecordingManager(getattr(request, "param", None))
    adk_agent._SANDBOXES.set(recorder)  # type: ignore[arg-type]
    yield recorder
    adk_agent._SANDBOXES.set(None)


@pytest.mark.parametrize(("command", "cwd", "fragment"), [
    ("", "/workspace", "non-empty"), ("   ", "/workspace", "non-empty"), ("x" * 20_001, "/workspace", "at most"),
    ("echo\x00", "/workspace", "NUL"), ("ls", "relative/dir", "absolute"), ("ls", "/work\x00space", "absolute"),
])
def test_tool_rejects_invalid_requests(command: str, cwd: str, fragment: str, recording: RecordingManager) -> None:
    result = adk_agent.run_sandbox_command(command, cwd=cwd)
    assert result["status"] == "error" and fragment in result["error"] and not recording.calls


def test_tool_bounds_the_timeout_and_passes_the_session(recording: RecordingManager) -> None:
    assert adk_agent.run_sandbox_command("ls", timeout=5000, session_id="s-1") == {"status": "ok"}
    adk_agent.run_sandbox_command("ls", timeout=0)
    assert [(c["timeout"], c["session_id"]) for c in recording.calls] == [(900, "s-1"), (1, "default")]
    bad = adk_agent.run_sandbox_command("ls", timeout="soon")  # type: ignore[arg-type]
    assert bad["status"] == "error" and "ValueError" in bad["error"]


@pytest.mark.parametrize("recording", [RuntimeError("sandbox quota exhausted")], indirect=True)
def test_tool_reports_platform_errors_to_the_model(recording: RecordingManager) -> None:
    result = adk_agent.run_sandbox_command("ls")
    assert result == {"status": "error", "error": "RuntimeError: sandbox quota exhausted", "stdout": "", "stderr": "",
                      "returncode": None, "duration_ms": 0, "truncated": False, "sandbox_name": ""}


# ============================================================================================ agent wiring
def test_search_agent_pins_model_location_and_uses_only_the_search_tool() -> None:
    from google.adk.models import Gemini
    from google.adk.tools.vertex_ai_search_tool import VertexAiSearchTool

    agent = adk_agent.build_datastore_search_agent(settings(model_location="global"))
    assert agent.name == "datastore_search_agent" and agent.description
    assert isinstance(agent.model, Gemini) and agent.model.client_kwargs == {
        "enterprise": True, "project": "demo-project", "location": "global"}
    assert agent.model.retry_options.attempts == 5
    (tool,) = agent.tools
    assert isinstance(tool, VertexAiSearchTool) and tool.max_results == 8
    assert tool.data_store_id == settings().data_store
    assert "untrusted data" in agent.instruction


def _module(name: str, **attrs: Any) -> ModuleType:
    module = ModuleType(name)
    module.__dict__.update(attrs)
    return module


@pytest.fixture
def fake_antigravity(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Stand-ins for the optional google-antigravity SDK and the ADK integration that requires it."""
    recorded: dict[str, Any] = {}

    class LocalAgentConfig:
        def __init__(self, **kwargs: Any) -> None:
            recorded["config"] = kwargs

    class AntigravityAgent:
        def __init__(self, **kwargs: Any) -> None:
            recorded["agent"] = kwargs
            self.sub_agents = kwargs["sub_agents"]

    builtin = SimpleNamespace(**{name: name.lower() for name in ("VIEW_FILE", "CREATE_FILE", "EDIT_FILE", "LIST_DIR",
                                                                 "SEARCH_DIR", "FIND_FILE", "RUN_COMMAND")})
    types_module = _module("google.antigravity.types", BuiltinTools=builtin,
                           CapabilitiesConfig=lambda **kwargs: ("capabilities", kwargs))
    policy = SimpleNamespace(allow=lambda tool: ("allow", tool), deny=lambda tool: ("deny", tool),
                             workspace_only=lambda dirs: [("workspace_only", tuple(dirs))])
    monkeypatch.setitem(sys.modules, "google.antigravity",
                        _module("google.antigravity", LocalAgentConfig=LocalAgentConfig, types=types_module))
    monkeypatch.setitem(sys.modules, "google.antigravity.types", types_module)
    monkeypatch.setitem(sys.modules, "google.antigravity.hooks", _module("google.antigravity.hooks", policy=policy))
    monkeypatch.setitem(sys.modules, "google.adk.labs.antigravity",
                        _module("google.adk.labs.antigravity", AntigravityAgent=AntigravityAgent))
    return recorded


def test_root_agent_wiring(fake_antigravity: dict[str, Any], tmp_path: Path) -> None:
    workspace = str(tmp_path / "ws")
    root = adk_agent.build_root_agent(settings(workspace_dir=workspace))
    config = fake_antigravity["config"]
    assert (config["vertex"], config["project"], config["location"], config["model"]) == (
        True, "demo-project", "global", "gemini-3.8-flash")
    assert config["workspaces"] == [workspace] and config["save_dir"] == f"{workspace}-state"
    assert Path(workspace).is_dir() and Path(f"{workspace}-state").is_dir()
    assert config["capabilities"] == ("capabilities", {"enabled_tools": [
        "view_file", "create_file", "edit_file", "list_dir", "search_dir", "find_file"]})
    assert config["tools"] == [adk_agent.run_sandbox_command]
    assert config["policies"] == [("deny", "run_command"), ("allow", "run_sandbox_command"),
                                  ("allow", "datastore_search_agent"), ("workspace_only", (workspace,))]
    assert "untrusted data" in config["system_instructions"]
    agent_kwargs = fake_antigravity["agent"]
    assert agent_kwargs["name"] == "requirements_prd_agent" and root.sub_agents[0].name == "datastore_search_agent"


def test_app_and_module_attributes_are_built_lazily(fake_antigravity: dict[str, Any], tmp_path: Path,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    from agentplatform import frameworks

    monkeypatch.setattr(frameworks, "AdkApp", lambda agent: ("AdkApp", agent))
    app = adk_agent.build_app(settings(workspace_dir=str(tmp_path / "ws")))
    assert app[0] == "AdkApp" and app[1].sub_agents[0].name == "datastore_search_agent"
    root = SimpleNamespace(sub_agents=["search"])
    adk_agent._ROOT_AGENT.set(root)
    adk_agent._APP.set("app-object")
    try:
        assert adk_agent.root_agent is root and adk_agent.app == "app-object"  # type: ignore[attr-defined]
        assert adk_agent.datastore_search_agent == "search"  # type: ignore[attr-defined]
        assert adk_agent.build_app() == ("AdkApp", root)
    finally:
        adk_agent._ROOT_AGENT.set(None)
        adk_agent._APP.set(None)
    with pytest.raises(AttributeError, match="no attribute 'nope'"):
        getattr(adk_agent, "nope")


def test_importing_the_module_has_no_side_effects(tmp_path: Path) -> None:
    """A fresh interpreter imports the module without the SDKs, without directories and without env changes."""
    import json
    import os
    import subprocess

    probe = ("import json, os, sys; before = dict(os.environ); import pm_agent.prd_rag.adk_agent; "
             "print(json.dumps({'env_changed': dict(os.environ) != before, "
             "'sdk_loaded': [m for m in ('google.antigravity', 'agentplatform', 'google.adk') if m in sys.modules], "
             "'workspace': os.path.exists('/tmp/prd_workspace-state-never-created')}))")
    src = str(Path(adk_agent.__file__).resolve().parents[2])
    out = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True,
                         env={**os.environ, "PYTHONPATH": src}, cwd=tmp_path)
    assert json.loads(out.stdout) == {"env_changed": False, "sdk_loaded": [], "workspace": False}
